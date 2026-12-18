"""Streaming ZIP64 portable .canvas archive export and bounded import service."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
from threading import Lock, Timer
from time import monotonic
import tempfile
from uuid import UUID, uuid4
import zipfile

from opendirector.domain.projects import ProjectError
from opendirector.media.filenames import extension_for_mime
from opendirector.ports.files import CHUNK_BYTES, copy_verified_asset, validate_zip_directory

CANVAS_ARCHIVE_MAGIC = 'opendirector-canvas'
CANVAS_ARCHIVE_VERSION = 3
CANVAS_DOCUMENT_ENTRY = 'canvas.json'
CANVAS_ASSET_DIRECTORY = 'assets'
TIMELINE_TEXT_CAPABILITY = 'timeline.text.v1'
MEDIA_FIELDS = frozenset({'src', 'sourceImageUri', 'output'})
_ASSET_URI_RE = re.compile(r'^opendirector-asset://([^/]+)/([^/]+)$')
_API_ASSET_RE = re.compile(
    r'^/api/creation/projects/([0-9a-f-]{8,64})/assets/([0-9a-f-]{8,64})/(?:content|browser-image)$',
    re.IGNORECASE,
)
_PRIVATE_MEDIA = re.compile(
    r"(?:opendirector-(?:import|asset)://|/api/creation/projects/|stream_token=|/linked-media/|blob:|file://)",
    re.IGNORECASE,
)
_WEB_URL = re.compile(
    r"""(?:\b(?:src|poster|href)\s*=\s*|\burl\(\s*)["']?([^"'\s)>]+)""",
    re.IGNORECASE,
)
_SRCSET = re.compile(r"""\bsrcset\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""", re.IGNORECASE)
_SCRIPT_URL = re.compile(r"""["'\x60]([^"'\x60\s]+)["'\x60]""")
_UNSAFE_FILE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
_MAX_JSON_ENTRY_BYTES = 64 * 1024 * 1024


def _safe_file_name(value: str, fallback: str) -> str:
    cleaned = _UNSAFE_FILE_NAME.sub('_', value or '')
    cleaned = re.sub(r'\s+', '_', cleaned)
    cleaned = re.sub(r'_+', '_', cleaned).strip('._')
    return cleaned[:80] or fallback


def _extension_for_mime(mime_type: str) -> str:
    ext = extension_for_mime(mime_type)
    return f'.{ext}' if ext else ''


def _unique_archive_path(title: str, mime_type: str, taken: set[str]) -> str:
    ext = _extension_for_mime(mime_type)
    stem = _safe_file_name(title, 'media')
    if ext and not stem.lower().endswith(ext):
        candidate = f'{stem}{ext}'
    else:
        candidate = stem
    if candidate not in taken:
        taken.add(candidate)
        return candidate
    dot = candidate.rfind('.')
    base = candidate[:dot] if dot > 0 else candidate
    suffix = candidate[dot:] if dot > 0 else ''
    index = 2
    while True:
        numbered = f'{base}-{index}{suffix}'
        if numbered not in taken:
            taken.add(numbered)
            return numbered
        index += 1


def _validate_archive_entry_path(raw: str) -> str:
    if not raw or '\x00' in raw or raw.startswith('/') or '\\' in raw or ':' in raw:
        raise ProjectError('归档条目路径无效。', 422, code='invalid_input')
    parts = raw.split('/')
    if not parts or any(part in {'', '.', '..'} for part in parts):
        raise ProjectError('归档条目路径包含非法目录跳转。', 422, code='invalid_input')
    return raw


def _has_timeline_text(document: dict) -> bool:
    for node in [*(document.get('nodes') or ()), *(document.get('hiddenNodes') or ())]:
        timeline = (node.get('data') or {}).get('timeline') if isinstance(node, dict) else None
        if not isinstance(timeline, dict):
            continue
        if (timeline.get('fonts') or []) or (timeline.get('overlays') or []):
            return True
    return False


def _text_resources(document: dict):
    items = []
    for node in [*(document.get('nodes') or ()), *(document.get('hiddenNodes') or ())]:
        if not isinstance(node, dict):
            continue
        node_id = node.get('id', '')
        timeline = (node.get('data') or {}).get('timeline')
        if not isinstance(timeline, dict):
            continue
        for view in timeline.get('fonts') or ():
            if isinstance(view, dict):
                items.append((view, f"font:{node_id}:{view.get('id', '')}"))
        for overlay in timeline.get('overlays') or ():
            if isinstance(overlay, dict) and isinstance(overlay.get('source'), dict):
                items.append((overlay['source'], f"source:{node_id}:{overlay.get('id', '')}"))
    return items


_IMPORT_IDLE_SECONDS = 30 * 60
_EXPORT_TTL_SECONDS = 5 * 60
_MAX_ARCHIVE_ENTRIES = 65535


@dataclass
class _PreparedExport:
    path: Path
    filename: str
    expires: float
    timer: Timer


@dataclass
class _PreparedImport:
    session: str
    directory: Path
    entries: dict[str, dict]
    expires: float
    project_id: UUID | None = None
    readers: int = 0
    timer: Timer | None = None


class PortableArchiveService:
    """Streaming ZIP64 .canvas export and bounded streaming import."""

    def __init__(self, projects, assets) -> None:
        self.projects = projects
        self.assets = assets
        self._lock = Lock()
        self._prepared_exports: dict[tuple[UUID, str], _PreparedExport] = {}
        self._prepared_imports: dict[UUID, _PreparedImport] = {}

    def _extract_asset_id(self, project_id: UUID, src: str) -> UUID | None:
        match = _ASSET_URI_RE.match(src)
        if match:
            if match.group(1) != str(project_id):
                return None
            try:
                return UUID(match.group(2))
            except ValueError:
                return None
        api_match = _API_ASSET_RE.match(src)
        if api_match:
            if api_match.group(1).lower() != str(project_id).lower():
                return None
            try:
                return UUID(api_match.group(2))
            except ValueError:
                return None
        return None

    def prepare_canvas_archive_export(
        self,
        project_id: UUID,
        *,
        document: dict,
        expected_revision: int | None = None,
        force_zip64: bool = False,
    ) -> dict:
        pid = UUID(str(project_id))
        # register_src checks storage for the actual archive dependencies.
        snapshot = self.projects.snapshot(pid)
        if expected_revision is not None and snapshot.project.revision != expected_revision:
            raise ProjectError('工程修订版本已变化，请刷新后重试。', 409, code='revision_conflict')

        assets_by_id = {asset.id: asset for asset in snapshot.assets}
        copy = deepcopy(document)
        paths_by_src: dict[str, str] = {}
        path_by_digest: dict[str, str] = {}
        taken: set[str] = set()
        manifest_assets: list[dict] = []
        asset_streams: list[tuple[str, UUID, str, int]] = []
        export_map: dict[str, str] = {}

        def register_src(src: str, title: str, mime_type: str, provenance: dict | None = None) -> str:
            if src in paths_by_src:
                return paths_by_src[src]
            aid = self._extract_asset_id(pid, src)
            if aid is None:
                raise ProjectError('画布包含未托管或临时媒体，无法由服务端直接流式归档。', 422, code='invalid_input')
            asset = assets_by_id.get(aid)
            if asset is None:
                raise ProjectError('素材不在当前工程中。', 404)
            if asset.effective_storage.kind != 'managed':
                raise ProjectError(
                    '导出便携归档前需先将原位链接媒体归并到工程中。',
                    409,
                    code='linked_asset_requires_consolidation',
                )
            digest_hex = asset.fingerprint.removeprefix('sha256:')
            rel_path = path_by_digest.get(digest_hex)
            if rel_path is None:
                resolved_mime = asset.metadata.mimeType or mime_type or 'application/octet-stream'
                rel_path = f'{CANVAS_ASSET_DIRECTORY}/{_unique_archive_path(title or asset.name, resolved_mime, taken)}'
                path_by_digest[digest_hex] = rel_path
                entry: dict = {
                    'path': rel_path,
                    'mimeType': resolved_mime,
                    'byteSize': asset.metadata.size,
                    'sha256': digest_hex,
                }
                if provenance:
                    entry['provenance'] = provenance
                elif asset.provenance:
                    entry['provenance'] = asset.provenance.model_dump(mode='json', exclude_none=True)
                manifest_assets.append(entry)
                asset_streams.append((rel_path, aid, asset.fingerprint, asset.metadata.size))
            # Deduplicate bytes only. Motion may use any of the source IDs.
            paths_by_src[src] = rel_path
            export_map[f'opendirector-asset://{pid}/{aid}'] = rel_path
            export_map[src] = rel_path
            export_map[f'/api/creation/projects/{pid}/assets/{aid}/content'] = rel_path
            export_map[f'/api/creation/projects/{pid}/assets/{aid}/browser-image'] = rel_path
            return rel_path

        def visit(value, title: str, mime_type: str, provenance: dict | None = None, *, text_evidence=False) -> None:
            if isinstance(value, list):
                for item in value:
                    visit(item, title, mime_type, provenance)
                return
            if not isinstance(value, dict):
                return
            if any(key in value for key in ('stagedImportId', 'stream_token', 'streamToken', 'streamUrl')):
                raise ProjectError(
                    '画布包含尚未完成注册的原位链接暂存素材，请等待注册完成或移除后再导出归档。',
                    422,
                    code='archive_unresolved_media',
                )
            own_title = value.get('title') if isinstance(value.get('title'), str) else title
            own_mime = value.get('mimeType') if isinstance(value.get('mimeType'), str) else mime_type
            own_prov = value.get('generationProvenance') if isinstance(value.get('generationProvenance'), dict) else provenance
            for key, entry in list(value.items()):
                if text_evidence and key == 'output':
                    continue
                if key in MEDIA_FIELDS and isinstance(entry, str):
                    if not entry.strip():
                        continue
                    if self._extract_asset_id(pid, entry) is not None:
                        value[key] = register_src(entry, own_title, own_mime, own_prov)
                    elif entry not in paths_by_src.values():
                        raise ProjectError(
                            '画布包含未解析、暂存、本地路径或跨工程媒体引用，无法导出便携归档。',
                            422, code='archive_unresolved_media',
                        )
                elif isinstance(entry, (dict, list)):
                    visit(entry, own_title, own_mime, own_prov,
                          text_evidence=key == 'generationEvidence' and value.get('kind') == 'text')

        for view, _ in _text_resources(copy):
            src = view.get('src')
            if not isinstance(src, str) or not src:
                raise ProjectError('时间线文本资源缺少源文件。', 422, code='invalid_input')
            view['src'] = register_src(src, str(view.get('title') or 'font'), str(view.get('mimeType') or 'application/octet-stream'))

        visit(copy, str(copy.get('title') or snapshot.project.name), '')

        # Motion embeds media in HTML/CSS/JS, outside structured resource fields.
        # Never scan the serialized canvas: prompts and text output are literal.
        for node in [*(copy.get('nodes') or ()), *(copy.get('hiddenNodes') or ())]:
            web = ((node.get('data') or {}).get('motion') or {}).get('web') if isinstance(node, dict) else None
            if not isinstance(web, dict):
                continue
            for field in ('html', 'css', 'script'):
                val = web.get(field)
                if not isinstance(val, str):
                    continue
                for old_u, new_u in export_map.items():
                    val = val.replace(old_u, new_u)
                positions = _SCRIPT_URL if field == 'script' else _WEB_URL
                if (any(_PRIVATE_MEDIA.search(match[1]) for match in positions.finditer(val))
                        or (field == 'html' and any(_PRIVATE_MEDIA.search(m[1]) for m in _SRCSET.finditer(val)))):
                    raise ProjectError('画布包含未解析、暂存或跨工程媒体引用，无法导出便携归档。',
                                       422, code='archive_unresolved_media')
                web[field] = val

        canvas_json = json.dumps(copy, ensure_ascii=False, indent=2) + '\n'
        written_paths = {item[0] for item in asset_streams}
        manifest_paths = {item['path'] for item in manifest_assets}
        if written_paths != manifest_paths:
            raise ProjectError('归档媒体清单与流条目不一致。', 409, code='archive_integrity_error')

        has_text = _has_timeline_text(copy)
        manifest = {
            'magic': CANVAS_ARCHIVE_MAGIC,
            'formatVersion': CANVAS_ARCHIVE_VERSION if has_text else 2,
            **({'requiredCapabilities': [TIMELINE_TEXT_CAPABILITY]} if has_text else {}),
            'name': str(copy.get('title') or snapshot.project.name),
            'exportedAt': datetime.now(timezone.utc).isoformat(),
            'document': CANVAS_DOCUMENT_ENTRY,
            'assets': manifest_assets,
        }
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        canvas_bytes = canvas_json.encode('utf-8')

        required_export_bytes = sum(item[3] for item in asset_streams) + len(manifest_bytes) + len(canvas_bytes)
        tmp_free = shutil.disk_usage(Path(tempfile.gettempdir())).free
        if required_export_bytes > 0 and tmp_free < required_export_bytes + (64 * 1024 * 1024):
            raise ProjectError('临时目录可用磁盘空间不足，无法生成归档文件。', 507, code='storage_unavailable')

        fd, tmp_name = tempfile.mkstemp(prefix='od-canvas-export-', suffix='.canvas')
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            with zipfile.ZipFile(tmp_path, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
                zf.writestr('manifest.json', manifest_bytes, compress_type=zipfile.ZIP_DEFLATED)
                zf.writestr(CANVAS_DOCUMENT_ENTRY, canvas_bytes, compress_type=zipfile.ZIP_DEFLATED)
                read_media = self.assets.snapshot_media_reader(snapshot)
                for rel_path, aid, expected_fp, expected_size in asset_streams:
                    stream, _asset = read_media(aid)
                    info = zipfile.ZipInfo(rel_path)
                    info.compress_type = zipfile.ZIP_STORED
                    info.flag_bits |= 0x0800
                    # zipfile chooses its header before the first write, using
                    # its own ZIP64_LIMIT (lower than the ZIP32 field maximum).
                    info.file_size = expected_size
                    with stream, zf.open(info, 'w', force_zip64=force_zip64) as dest:
                        copy_verified_asset(
                            stream,
                            dest,
                            size=expected_size,
                            fingerprint=expected_fp,
                            mismatch_code='archive_integrity_error',
                            mismatch_message='归档媒体校验失败。',
                        )
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

        export_id = str(uuid4())
        filename = f"{_safe_file_name(str(copy.get('title') or snapshot.project.name), 'canvas')}.canvas"
        key = (pid, export_id)
        timer = Timer(_EXPORT_TTL_SECONDS, self._expire_export, args=(key,))
        timer.daemon = True
        size = tmp_path.stat().st_size
        with self._lock:
            self._prepared_exports[key] = _PreparedExport(
                tmp_path, filename, monotonic() + _EXPORT_TTL_SECONDS, timer,
            )
            timer.start()
        return {
            'exportId': export_id,
            'filename': filename,
            'size': size,
            'assetCount': len(manifest_assets),
            'projectRevision': snapshot.project.revision,
        }

    def _expire_export(self, key: tuple[UUID, str]) -> None:
        with self._lock:
            entry = self._prepared_exports.pop(key, None)
        if entry:
            entry.path.unlink(missing_ok=True)

    def take_prepared_export(self, project_id: UUID, export_id: str) -> tuple[Path, str]:
        pid = UUID(str(project_id))
        with self._lock:
            entry = self._prepared_exports.pop((pid, export_id), None)
        if entry:
            entry.timer.cancel()
            if entry.expires > monotonic() and entry.path.is_file():
                return entry.path, entry.filename
            entry.path.unlink(missing_ok=True)
        raise ProjectError('归档导出句柄不存在或已过期。', 404, code='missing_object')

    def prepare_import(self, archive_path: Path, *, session: str) -> dict:
        """Verify the package without acquiring a project lease or publishing anything."""
        if not archive_path.is_file():
            raise ProjectError('归档文件不存在。', 404, code='missing_object')
        stage_dir = Path(tempfile.mkdtemp(prefix='od-canvas-stage-'))
        try:
            validate_zip_directory(archive_path, max_entries=_MAX_ARCHIVE_ENTRIES, allow_zip64=True)
            with zipfile.ZipFile(archive_path, 'r') as zf:
                infolist = zf.infolist()
                for info in infolist:
                    mode = info.external_attr >> 16
                    if (info.flag_bits & 1) or (not info.is_dir() and stat.S_IFMT(mode) not in {0, stat.S_IFREG}):
                        raise ProjectError('归档包含加密或非法文件条目。', 422, code='invalid_input')
                names = {
                    _validate_archive_entry_path(info.orig_filename.removesuffix('/'))
                    for info in infolist
                }
                if len(names) != len(infolist) or len(names) > _MAX_ARCHIVE_ENTRIES:
                    raise ProjectError('归档条目重复或数量过多。', 422, code='invalid_input')
                names = {info.filename for info in zf.infolist() if not info.is_dir()}
                if 'manifest.json' not in names:
                    raise ProjectError('归档缺少 manifest.json。', 422, code='invalid_input')
                manifest_info = zf.getinfo('manifest.json')
                if manifest_info.file_size > _MAX_JSON_ENTRY_BYTES:
                    raise ProjectError('归档清单过大。', 413, code='invalid_input')
                try:
                    manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ProjectError('归档清单 JSON 无效。', 422, code='invalid_input') from exc

                if not isinstance(manifest, dict) or manifest.get('magic') != CANVAS_ARCHIVE_MAGIC:
                    raise ProjectError('归档格式标识无效。', 422, code='invalid_input')
                version = manifest.get('formatVersion')
                if type(version) is not int or version < 1 or version > CANVAS_ARCHIVE_VERSION:
                    raise ProjectError('不支持的归档版本。', 422, code='invalid_input')
                capabilities = manifest.get('requiredCapabilities', [])
                if not isinstance(capabilities, list) or any(c != TIMELINE_TEXT_CAPABILITY for c in capabilities):
                    raise ProjectError('归档包含当前版本不支持的能力声明。', 422, code='invalid_input')
                if version == 3 and TIMELINE_TEXT_CAPABILITY not in capabilities:
                    raise ProjectError('归档缺少时间线文本能力声明。', 422, code='invalid_input')

                doc_entry = _validate_archive_entry_path(str(manifest.get('document') or CANVAS_DOCUMENT_ENTRY))
                if doc_entry not in names:
                    raise ProjectError('归档缺少画布文档。', 422, code='invalid_input')
                doc_info = zf.getinfo(doc_entry)
                if doc_info.file_size > _MAX_JSON_ENTRY_BYTES:
                    raise ProjectError('画布文档过大。', 413, code='invalid_input')
                try:
                    document = json.loads(zf.read(doc_entry).decode('utf-8'))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ProjectError('画布文档 JSON 无效。', 422, code='invalid_input') from exc
                if not isinstance(document, dict):
                    raise ProjectError('画布文档格式无效。', 422, code='invalid_input')

                raw_assets = manifest.get('assets', [])
                if not isinstance(raw_assets, list):
                    raise ProjectError('归档素材清单格式无效。', 422, code='invalid_input')

                total_bytes = 0
                seen_paths: set[str] = set()
                entries_to_import: list[dict] = []
                for item in raw_assets:
                    if (not isinstance(item, dict) or not isinstance(item.get('path'), str)
                            or not isinstance(item.get('mimeType'), str)):
                        raise ProjectError('归档素材条目格式无效。', 422, code='invalid_input')
                    rel = _validate_archive_entry_path(item['path'])
                    if not rel.startswith('assets/') or rel == doc_entry or rel in seen_paths:
                        raise ProjectError(f'归档包含重复媒体条目：{rel}', 422, code='invalid_input')
                    seen_paths.add(rel)
                    if rel not in names:
                        raise ProjectError(f'归档缺少媒体条目：{rel}', 422, code='invalid_input')
                    zinfo = zf.getinfo(rel)
                    expected_size = item.get('byteSize')
                    if expected_size is not None:
                        if type(expected_size) is not int or expected_size < 0 or expected_size != zinfo.file_size:
                            raise ProjectError(f'归档媒体大小不一致：{rel}', 422, code='archive_integrity_error')
                    sha_expected = item.get('sha256')
                    if sha_expected is not None:
                        if not isinstance(sha_expected, str) or not re.fullmatch(r'[0-9a-f]{64}', sha_expected, re.IGNORECASE):
                            raise ProjectError(f'归档媒体校验和格式无效：{rel}', 422, code='archive_integrity_error')
                    total_bytes += zinfo.file_size
                    entries_to_import.append({
                        'path': rel,
                        'byteSize': zinfo.file_size,
                        'sha256': sha_expected.lower() if isinstance(sha_expected, str) else None,
                    })

                # The uploaded ZIP already occupies space. Allow for extraction, upload
                # staging and the project commit, including when temp and project share a disk.
                repository = self.projects.local.repository
                shared = stage_dir.stat().st_dev == repository.stat().st_dev
                reserve = 64 * 1024 * 1024
                if (shutil.disk_usage(stage_dir).free < total_bytes + reserve or
                        shutil.disk_usage(repository).free < total_bytes * (3 if shared else 2) + reserve):
                    raise ProjectError('可用磁盘空间不足，无法导入此归档。', 507, code='storage_unavailable')

                staged_entries: dict[str, dict] = {}
                for idx, entry in enumerate(entries_to_import):
                    rel = entry['path']
                    name = Path(rel).name
                    staged_file = stage_dir / f'{idx:06d}'
                    if entry['sha256']:
                        expected_fp = 'sha256:' + entry['sha256']
                        with zf.open(rel, 'r') as src, staged_file.open('wb') as dst:
                            try:
                                copy_verified_asset(
                                    src,
                                    dst,
                                    size=entry['byteSize'],
                                    fingerprint=expected_fp,
                                    mismatch_code='archive_integrity_error',
                                    mismatch_message=f'归档媒体校验失败：{rel}',
                                )
                            except ProjectError as err:
                                raise ProjectError(str(err), 422, code='archive_integrity_error') from err
                        fingerprint = expected_fp
                    else:
                        hasher = hashlib.sha256()
                        read_bytes = 0
                        with zf.open(rel, 'r') as src, staged_file.open('wb') as dst:
                            while chunk := src.read(CHUNK_BYTES):
                                read_bytes += len(chunk)
                                if read_bytes > entry['byteSize']:
                                    raise ProjectError(f'归档媒体大小超出声明：{rel}', 422, code='archive_integrity_error')
                                dst.write(chunk)
                                hasher.update(chunk)
                        if read_bytes != entry['byteSize']:
                            raise ProjectError(f'归档媒体读取不完整：{rel}', 422, code='archive_integrity_error')
                        fingerprint = 'sha256:' + hasher.hexdigest()
                    kind, metadata = self.assets.uploads.inspect_staged_file(staged_file, name)
                    raw_assets[idx]['kind'] = kind
                    raw_assets[idx]['mimeType'] = metadata.mimeType
                    staged_entries[rel] = {
                        'path': staged_file, 'kind': kind, 'size': entry['byteSize'],
                        'fingerprint': fingerprint,
                    }

            preparation_id = uuid4()
            prepared = _PreparedImport(session, stage_dir, staged_entries, monotonic() + _IMPORT_IDLE_SECONDS)
            with self._lock:
                self._schedule_expiry(preparation_id, prepared, _IMPORT_IDLE_SECONDS)
                self._prepared_imports[preparation_id] = prepared
            return {'preparationId': str(preparation_id), 'manifest': manifest, 'document': document}
        except BaseException as exc:
            shutil.rmtree(stage_dir, ignore_errors=True)
            if isinstance(exc, (zipfile.BadZipFile, UnicodeDecodeError, NotImplementedError, RuntimeError, EOFError)):
                raise ProjectError('无法读取归档文件。', 422, code='archive_integrity_error') from exc
            raise

    def _schedule_expiry(self, key: UUID, prepared: _PreparedImport, delay: float) -> None:
        # One idle timer per package, never a timer per media read.
        prepared.timer = Timer(delay, self.release_import, args=(key,))
        prepared.timer.daemon = True
        prepared.timer.start()

    def release_import(self, key: UUID, *, session: str | None = None) -> None:
        with self._lock:
            prepared = self._prepared_imports.get(key)
            if prepared is None or (session is not None and prepared.session != session):
                return
            if session is None:
                remaining = prepared.expires - monotonic()
                if prepared.readers or remaining > 0:
                    self._schedule_expiry(key, prepared, _IMPORT_IDLE_SECONDS if prepared.readers else remaining)
                    return
            self._prepared_imports.pop(key)
            if prepared.timer:
                prepared.timer.cancel()
            if prepared.readers:
                return  # Last reader cleans up after closing the file on Windows.
        shutil.rmtree(prepared.directory, ignore_errors=True)

    def stage_entry(self, project_id: UUID, handle: UUID, session: str, key: UUID, entry: str, kind: str):
        """Resolve only verified manifest entries, then use the normal session-scoped upload."""
        with self._lock:
            prepared = self._prepared_imports.get(key)
            if (prepared is None or prepared.session != session or
                    (not prepared.readers and prepared.expires <= monotonic()) or
                    prepared.project_id not in (None, project_id) or entry not in prepared.entries):
                raise ProjectError('归档条目不存在或已过期。', 404, code='missing_object')
            source = prepared.entries[entry]
            if source['kind'] != kind:
                raise ProjectError('归档媒体类型不一致。', 422, code='archive_integrity_error')
            prepared.readers += 1
        try:
            writer = self.assets.uploads.begin(project_id, handle, session, Path(entry).name, expected_kind=kind)
            try:
                with self._lock:
                    if prepared.project_id not in (None, project_id):
                        raise ProjectError('归档条目不可用。', 404, code='missing_object')
                    prepared.project_id = project_id
                with source['path'].open('rb') as stream:
                    copy_verified_asset(stream, writer, size=source['size'], fingerprint=source['fingerprint'],
                                        mismatch_code='archive_integrity_error', mismatch_message='归档媒体校验失败。')
                return writer.finish()
            finally:
                writer.abort()
        finally:
            with self._lock:
                prepared.readers -= 1
                prepared.expires = monotonic() + _IMPORT_IDLE_SECONDS
                released = not prepared.readers and key not in self._prepared_imports
            if released:
                shutil.rmtree(prepared.directory, ignore_errors=True)
