"""Global skill library: layered discovery, immutable user versions and export.

User-document import limits apply only to portable single-text/ZIP documents.
Built-in and project layers remain read-only full resource trees; copy/export
verifies portability and returns a controlled error instead of silently
dropping files that user documents cannot represent.
"""
from __future__ import annotations

import base64
import binascii
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import unicodedata
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
import zipfile

import yaml
from pydantic import ValidationError
from yaml import events as yaml_events

from opendirector.domain.creation.library_skills import (
    SKILL_ALLOWED_EXTENSIONS,
    SKILL_MAX_DOCUMENT_BYTES,
    SKILL_MAX_INPUT_BYTES,
    SKILL_MAX_NORMALIZED_BYTES,
    SKILL_MAX_RESOURCES,
    SKILL_MAX_ZIP_ENTRIES,
    SkillContentEncoding,
    SkillDetail,
    SkillEntry,
    SkillIndex,
    SkillInputFormat,
    SkillList,
    SkillMetadata,
    SkillMutationReceipt,
    SkillOperationRecord,
    SkillPreviewResult,
    SkillResource,
    SkillResourceContent,
    SkillSummary,
    SkillVersionRecord,
)
from opendirector import installation
from opendirector.domain.projects import ProjectError
from opendirector.ports.gateway import gateway

_SUPPORTED_EXTENSIONS = set(SKILL_ALLOWED_EXTENSIONS)
_INVALID_NAME_CHARS = set('/\\<>:"|?*')
_YAML_ALLOWED_EVENTS = (
    yaml_events.ScalarEvent, yaml_events.SequenceStartEvent, yaml_events.MappingStartEvent,
)
_SKILL_NAMESPACE = NAMESPACE_URL
_MAX_YAML_NODES = 2048
_MAX_YAML_DEPTH = 16
_MAX_YAML_FIELDS = 128
_MAX_YAML_ITEMS = 256
_DIRECTORY_IGNORE = {'__pycache__', 'node_modules'}
_ZIP_MAGIC = (b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08')
READONLY_CACHE_LIMIT = 256
READONLY_SNAPSHOT_ATTEMPTS = 3


class _InvalidDocument(ValueError):
    pass


class _ReadOnlySnapshotChanged(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _time_from_ns(value: int) -> str:
    return datetime.fromtimestamp(value / 1_000_000_000, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _format_error(message: str = '技能文档格式无效。') -> ProjectError:
    return ProjectError(message, 422, code='skill_format_invalid')


def _too_large() -> ProjectError:
    return ProjectError('技能文档超过大小、文件数量或资源数量上限。', 413, code='skill_too_large')


def _source_stale() -> ProjectError:
    return ProjectError('只读技能源文件在读取过程中持续变化，请稍后重试。', 409, code='skill_source_stale')


def _name_key(name: str) -> str:
    return unicodedata.normalize('NFC', name.strip()).casefold()


def _normalize_name(value) -> str:
    if not isinstance(value, str):
        raise _InvalidDocument('name must be text')
    name = unicodedata.normalize('NFC', value.strip())
    if not name or len(name) > 128 or name in {'.', '..'} or name.endswith('.'):
        raise _InvalidDocument('name is invalid')
    if any(ch in _INVALID_NAME_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise _InvalidDocument('name contains invalid characters')
    return name


def _normalize_text(data: bytes) -> str:
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise _InvalidDocument('text is not UTF-8') from None
    return text.replace('\r\n', '\n').replace('\r', '\n')


def _normalize_text_bytes(data: bytes) -> tuple[bytes, str | None]:
    try:
        text = _normalize_text(data)
    except _InvalidDocument:
        return data, None
    return text.encode('utf-8'), text


def _digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _document_fingerprint(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.encode('utf-8') + b'\0' + hashlib.sha256(files[path]).digest())
    return 'sha256:' + digest.hexdigest()


def _signature_token(signature: tuple) -> str:
    payload = json.dumps(signature, separators=(',', ':')).encode('utf-8')
    return _digest_bytes(payload)


def _request_digest(payload: dict) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return _digest_bytes(encoded)


def _operation_error() -> ProjectError:
    return ProjectError('该 operationId 已用于不同的技能请求。', 409, code='skill_operation_conflict')


def _check_json_value(value, depth=0):
    if depth > _MAX_YAML_DEPTH:
        raise _InvalidDocument('YAML depth limit exceeded')
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _InvalidDocument('YAML float must be finite')
        return
    if isinstance(value, list):
        if len(value) > _MAX_YAML_ITEMS:
            raise _InvalidDocument('YAML sequence limit exceeded')
        for item in value:
            _check_json_value(item, depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > _MAX_YAML_FIELDS:
            raise _InvalidDocument('YAML mapping limit exceeded')
        for key, item in value.items():
            if not isinstance(key, str) or key == '<<' or '\x00' in key:
                raise _InvalidDocument('YAML mapping key is invalid')
            _check_json_value(item, depth + 1)
        return
    raise _InvalidDocument('unsupported YAML value')


class _RestrictedLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate/non-string keys and merge keys."""

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):
            raise _InvalidDocument('mapping expected')
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key == '<<' or key in mapping:
                raise _InvalidDocument('duplicate or non-string YAML key')
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


class _NoAliasDumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


def _load_yaml_metadata(text: str) -> dict:
    try:
        depth = 0
        nodes = 0
        documents = 0
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, yaml_events.AliasEvent):
                raise _InvalidDocument('YAML aliases are not allowed')
            if getattr(event, 'anchor', None) is not None:
                raise _InvalidDocument('YAML anchors are not allowed')
            if getattr(event, 'tag', None) is not None:
                raise _InvalidDocument('YAML tags are not allowed')
            if isinstance(event, yaml_events.DocumentStartEvent):
                documents += 1
                if documents > 1:
                    raise _InvalidDocument('multiple YAML documents are not allowed')
            if isinstance(event, yaml_events.SequenceStartEvent):
                depth += 1
                if depth > _MAX_YAML_DEPTH:
                    raise _InvalidDocument('YAML depth limit exceeded')
            elif isinstance(event, yaml_events.MappingStartEvent):
                depth += 1
                if depth > _MAX_YAML_DEPTH:
                    raise _InvalidDocument('YAML depth limit exceeded')
            elif isinstance(event, (yaml_events.SequenceEndEvent, yaml_events.MappingEndEvent)):
                depth = max(0, depth - 1)
            if isinstance(event, _YAML_ALLOWED_EVENTS):
                nodes += 1
                if nodes > _MAX_YAML_NODES:
                    raise _InvalidDocument('YAML node limit exceeded')
        loaded = yaml.load(text, Loader=_RestrictedLoader)
    except ProjectError:
        raise
    except Exception:
        raise _InvalidDocument('invalid YAML metadata') from None
    if not isinstance(loaded, dict):
        raise _InvalidDocument('YAML metadata must be an object')
    _check_json_value(loaded)
    return loaded


def _split_document(text: str, *, require_body: bool) -> tuple[str, str, str]:
    """Return (frontmatter, body, normalized full text)."""
    if not text.startswith('---'):
        raise _InvalidDocument('missing frontmatter')
    first_end = text.find('\n')
    if first_end < 0 or text[:first_end].strip() != '---':
        raise _InvalidDocument('missing frontmatter start')
    remainder = text[first_end + 1:]
    closing = re.search(r'(?m)^---[ \t]*(?:\n|$)', remainder)
    if closing is None:
        raise _InvalidDocument('missing frontmatter end')
    frontmatter = remainder[:closing.start()]
    body = remainder[closing.end():]
    if require_body and not body.strip():
        raise _InvalidDocument('missing skill body')
    return frontmatter, body, text


def _parse_metadata(text: str, *, require_body: bool) -> tuple[SkillMetadata, str, str]:
    frontmatter, body, normalized = _split_document(text, require_body=require_body)
    data = _load_yaml_metadata(frontmatter)
    if 'name' not in data or 'description' not in data:
        raise _InvalidDocument('missing name or description')
    try:
        name = _normalize_name(data['name'])
    except _InvalidDocument:
        raise
    description = data['description']
    if not isinstance(description, str) or not description.strip() or len(description) > 20000:
        raise _InvalidDocument('description is invalid')
    description = description.strip()
    if 'requiredTools' in data and 'required_tools' in data:
        raise _InvalidDocument('duplicate requiredTools field')
    tools = data.get('requiredTools', data.get('required_tools'))
    if tools is None:
        required_tools: tuple[str, ...] = ()
    else:
        if not isinstance(tools, list) or len(tools) > 128:
            raise _InvalidDocument('requiredTools must be a list')
        if any(not isinstance(item, str) or not item.strip() for item in tools):
            raise _InvalidDocument('requiredTools entries must be strings')
        required_tools = tuple(tools)
    extra = {key: value for key, value in data.items()
             if key not in {'name', 'description', 'requiredTools', 'required_tools'}}
    metadata = SkillMetadata(name=name, description=description, requiredTools=required_tools, extra=extra)
    return metadata, body, normalized


@dataclass(frozen=True)
class _Resource:
    path: str
    data: bytes
    digest: str
    size: int
    content: str
    valid_text: bool = True


@dataclass(frozen=True)
class _ParsedSkill:
    metadata: SkillMetadata
    document: str
    document_bytes: bytes
    body: str
    resources: tuple[_Resource, ...]
    fingerprint: str
    raw_digest: str


@dataclass(frozen=True)
class _ReadOnlyMeta:
    id: UUID
    source: str
    layer: str
    project_id: str | None
    metadata: SkillMetadata
    name_key: str
    created_at: str
    root: Path
    files: tuple[tuple[str, Path], ...]
    signature: tuple[tuple[str, int, int, int, int], ...]
    document_digest: bytes
    view_token: str


@dataclass
class _ReadOnlyCacheEntry:
    signature: tuple
    meta: _ReadOnlyMeta | None
    fingerprint: str | None = None


@dataclass(frozen=True)
class _ReadOnlyItem:
    id: UUID
    source: str
    layer: str
    project_id: str | None
    metadata: SkillMetadata
    document: str
    document_bytes: bytes
    resources: tuple[_Resource, ...]
    fingerprint: str
    created_at: str


@dataclass(frozen=True)
class _Candidate:
    id: UUID
    source: str
    layer: str
    name: str
    name_key: str
    description: str
    version: int
    fingerprint: str | None
    read_only: bool
    state: str = 'active'
    view_token: str = ''
    readonly: _ReadOnlyMeta | None = None


@dataclass(frozen=True)
class _SkillContent:
    id: UUID
    source: str
    layer: str
    state: str
    metadata: SkillMetadata
    version: int
    created_at: str
    document: str
    document_bytes: bytes
    resources: tuple[_Resource, ...]
    fingerprint: str
    project_id: str | None
    read_only: bool
    versions: tuple[int, ...]


def _validate_relative_path(path: str) -> list[str]:
    if not isinstance(path, str) or not path or '\x00' in path or '\\' in path:
        raise _InvalidDocument('invalid ZIP path')
    if path.startswith('/') or re.match(r'^[A-Za-z]:', path):
        raise _InvalidDocument('absolute ZIP path')
    parts = path.split('/')
    if any(part in {'', '.', '..'} or part.startswith('.') or ':' in part
           or any(ord(ch) < 32 or ord(ch) == 127 for ch in part) or part in _DIRECTORY_IGNORE
           for part in parts):
        raise _InvalidDocument('unsafe ZIP path')
    return parts


def _validate_resource_path(path: str) -> str:
    parts = _validate_relative_path(path)
    if len(path) > 512:
        raise _InvalidDocument('resource path exceeds the contract length limit')
    if unicodedata.normalize('NFC', path) != path:
        raise _InvalidDocument('resource path is not NFC normalized')
    if path != 'SKILL.md' and Path(path).suffix.lower() not in _SUPPORTED_EXTENSIONS:
        raise _InvalidDocument('unsupported resource extension')
    return '/'.join(parts)


def _parse_text_document(data: bytes) -> _ParsedSkill:
    raw_digest = _digest_bytes(data)
    try:
        text = _normalize_text(data)
    except _InvalidDocument:
        raise _format_error() from None
    document_bytes = text.encode('utf-8')
    if len(document_bytes) > SKILL_MAX_DOCUMENT_BYTES:
        raise _too_large()
    try:
        metadata, body, normalized = _parse_metadata(text, require_body=True)
    except _InvalidDocument:
        raise _format_error() from None
    files = {'SKILL.md': document_bytes}
    return _ParsedSkill(
        metadata=metadata, document=normalized, document_bytes=document_bytes, body=body,
        resources=(), fingerprint=_document_fingerprint(files), raw_digest=raw_digest,
    )


def _parse_zip_document(data: bytes) -> _ParsedSkill:
    raw_digest = _digest_bytes(data)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (ProjectError, _InvalidDocument):
        raise
    except Exception:
        raise _format_error() from None
    try:
        with archive:
            return _parse_open_zip(archive, raw_digest)
    except ProjectError:
        raise
    except _InvalidDocument:
        raise _format_error() from None
    except Exception:
        raise _format_error() from None


def _parse_open_zip(archive: zipfile.ZipFile, raw_digest: str) -> _ParsedSkill:
    infos = archive.infolist()
    if len(infos) > SKILL_MAX_ZIP_ENTRIES:
        raise _too_large()
    seen: set[str] = set()
    entries: list[tuple[zipfile.ZipInfo, str]] = []
    for info in infos:
        name = info.filename
        is_directory = name.endswith('/') or info.is_dir()
        check_name = name[:-1] if name.endswith('/') else name
        if not check_name:
            raise _format_error()
        _validate_relative_path(check_name)
        key = unicodedata.normalize('NFC', check_name).casefold()
        if key in seen:
            raise _format_error()
        seen.add(key)
        mode = (info.external_attr >> 16) & 0o170000
        if mode == stat.S_IFLNK or stat.S_ISLNK(mode):
            raise _format_error()
        if info.flag_bits & 0x1:
            raise _format_error()
        if is_directory or mode == stat.S_IFDIR:
            continue
        if mode not in (0, stat.S_IFREG):
            raise _format_error()
        entries.append((info, check_name))
    if not entries:
        raise _format_error()
    skill_entries = [(info, name) for info, name in entries
                     if name.rsplit('/', 1)[-1] == 'SKILL.md']
    if len(skill_entries) != 1:
        raise _format_error()
    _, skill_path = skill_entries[0]
    prefix = skill_path[:-len('SKILL.md')]
    files: dict[str, bytes] = {}
    raw_files: dict[str, bytes] = {}
    for info, full_name in entries:
        if prefix:
            if not full_name.startswith(prefix):
                raise _format_error()
            relative = full_name[len(prefix):]
        else:
            relative = full_name
        relative = _validate_resource_path(relative)
        if relative in files:
            raise _format_error()
        if info.file_size > SKILL_MAX_DOCUMENT_BYTES:
            raise _too_large()
        remaining = SKILL_MAX_DOCUMENT_BYTES + 1
        try:
            with archive.open(info) as stream:
                raw = stream.read(remaining)
        except (ProjectError, _InvalidDocument):
            raise
        except Exception:
            raise _format_error() from None
        if len(raw) > SKILL_MAX_DOCUMENT_BYTES:
            raise _too_large()
        raw_files[relative] = raw
    resources: list[_Resource] = []
    total = 0
    for relative, raw in sorted(raw_files.items()):
        try:
            text = _normalize_text(raw)
        except _InvalidDocument:
            raise _format_error() from None
        normalized = text.encode('utf-8')
        if len(normalized) > SKILL_MAX_DOCUMENT_BYTES:
            raise _too_large()
        total += len(normalized)
        if total > SKILL_MAX_NORMALIZED_BYTES:
            raise _too_large()
        files[relative] = normalized
        if relative != 'SKILL.md':
            resources.append(_Resource(
                relative, normalized, _digest_bytes(normalized), len(normalized), text,
            ))
    if len(resources) > SKILL_MAX_RESOURCES:
        raise _too_large()
    if 'SKILL.md' not in raw_files:
        raise _format_error()
    try:
        metadata, body, document = _parse_metadata(_normalize_text(raw_files['SKILL.md']), require_body=True)
    except _InvalidDocument:
        raise _format_error() from None
    document_bytes = _normalize_text(raw_files['SKILL.md']).encode('utf-8')
    if len(document_bytes) > SKILL_MAX_DOCUMENT_BYTES:
        raise _too_large()
    files['SKILL.md'] = document_bytes
    return _ParsedSkill(
        metadata=metadata, document=document, document_bytes=document_bytes, body=body,
        resources=tuple(resources), fingerprint=_document_fingerprint(files), raw_digest=raw_digest,
    )


def _parse_user_document(data: bytes, format: SkillInputFormat = 'auto') -> _ParsedSkill:
    if not isinstance(data, (bytes, bytearray)):
        raise _format_error()
    payload = bytes(data)
    if len(payload) > SKILL_MAX_INPUT_BYTES:
        raise _too_large()
    try:
        if format == 'auto':
            format = 'zip' if payload.startswith(_ZIP_MAGIC) else 'text'
        if format == 'zip':
            return _parse_zip_document(payload)
        if format == 'text':
            return _parse_text_document(payload)
    except ProjectError:
        raise
    except _InvalidDocument:
        raise _format_error() from None
    raise _format_error()


def _stat_values(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _same_stat(current: os.stat_result, stored: os.stat_result) -> bool:
    return (current.st_dev == stored.st_dev and current.st_ino == stored.st_ino
            and current.st_mode == stored.st_mode and current.st_nlink == stored.st_nlink
            and current.st_size == stored.st_size
            and current.st_mtime_ns == stored.st_mtime_ns
            and current.st_ctime_ns == stored.st_ctime_ns)


def _collect_readonly_root(root: Path):
    root_text = str(root)
    try:
        root_info = os.lstat(root_text)
    except OSError:
        return None
    if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
        return None
    file_entries: list[tuple[str, str, os.stat_result]] = []
    dir_entries: list[tuple[str, str, os.stat_result]] = [('', root_text, root_info)]
    stack: list[tuple[str, str]] = [(root_text, '')]
    while stack:
        folder, prefix = stack.pop()
        try:
            with os.scandir(folder) as scan:
                entries = list(scan)
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if (name.startswith('.') or name in _DIRECTORY_IGNORE or '\\' in name or ':' in name
                    or '\x00' in name):
                continue
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISDIR(info.st_mode):
                        continue
                    relative = prefix + name
                    dir_entries.append((relative, entry.path, info))
                    stack.append((entry.path, relative + '/'))
                elif entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        continue
                    file_entries.append((prefix + name, entry.path, info))
            except OSError:
                continue
    file_entries.sort(key=lambda item: item[0])
    dir_entries.sort(key=lambda item: (item[0].count('/'), item[0]))
    return file_entries, dir_entries


def _build_readonly_snapshots(root: Path, file_entries, dir_entries):
    dir_abs = {rel: abs_path for rel, abs_path, _ in dir_entries}
    skill_dirs: dict[str, str] = {}
    for rel, abs_path, info in file_entries:
        if rel == 'SKILL.md':
            parent = ''
        elif rel.endswith('/SKILL.md'):
            parent = rel[:-len('/SKILL.md')]
        else:
            continue
        abs_dir = dir_abs.get(parent)
        if abs_dir is not None:
            skill_dirs[parent] = abs_dir
    owner_by_dir: dict[str, str | None] = {}
    for rel_dir, abs_dir, info in dir_entries:
        if rel_dir in skill_dirs:
            owner_by_dir[rel_dir] = rel_dir
        elif rel_dir == '':
            owner_by_dir[rel_dir] = None
        else:
            parent = rel_dir.rsplit('/', 1)[0] if '/' in rel_dir else ''
            owner_by_dir[rel_dir] = owner_by_dir.get(parent)
    group_files: dict[str, list[tuple[str, str, os.stat_result]]] = {
        owner: [] for owner in skill_dirs
    }
    group_dirs: dict[str, list[tuple[str, tuple]]] = {owner: [] for owner in skill_dirs}
    for rel_dir, abs_dir, info in dir_entries:
        owner = owner_by_dir.get(rel_dir)
        if owner is None:
            continue
        if rel_dir == owner:
            relative = '.'
        elif owner == '':
            relative = rel_dir
        else:
            relative = rel_dir[len(owner) + 1:]
        group_dirs[owner].append((relative, _stat_values(info)))
    for rel, abs_path, info in file_entries:
        parent = rel.rsplit('/', 1)[0] if '/' in rel else ''
        owner = owner_by_dir.get(parent)
        if owner is None:
            continue
        relative = rel if owner == '' else rel[len(owner) + 1:]
        group_files[owner].append((relative, abs_path, info))
    skills = []
    for owner in sorted(skill_dirs, key=str):
        files = sorted(group_files[owner], key=lambda item: item[0])
        files_sig = tuple((rel, _stat_values(info)) for rel, _, info in files)
        dirs_sig = tuple(sorted(group_dirs[owner], key=lambda item: item[0]))
        skills.append((skill_dirs[owner], files, (files_sig, dirs_sig)))
    return skills


def _verify_root_snapshot(file_entries, dir_entries) -> bool:
    try:
        for _, abs_path, info in file_entries:
            current = os.lstat(abs_path)
            if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
                return False
            if not _same_stat(current, info):
                return False
        for _, abs_path, info in dir_entries:
            current = os.lstat(abs_path)
            if not stat.S_ISDIR(current.st_mode) or stat.S_ISLNK(current.st_mode):
                return False
            if not _same_stat(current, info):
                return False
        return True
    except OSError:
        return False


def _verify_readonly_snapshot(skill_root: Path, files, signature) -> bool:
    files_sig, dirs_sig = signature
    try:
        current_files = []
        for rel, path in files:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return False
            current_files.append((rel, _stat_values(info)))
        if tuple(current_files) != files_sig:
            return False
        current_dirs = []
        for rel_dir, _ in dirs_sig:
            folder = skill_root if rel_dir == '.' else skill_root / rel_dir
            info = os.lstat(folder)
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                return False
            current_dirs.append((rel_dir, _stat_values(info)))
        return tuple(current_dirs) == dirs_sig
    except OSError:
        return False


def _build_zip(document_bytes: bytes, resources: tuple[_Resource, ...]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for path, data in [('SKILL.md', document_bytes), *((item.path, item.data) for item in resources)]:
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return buffer.getvalue()


def _render_document(metadata: SkillMetadata, body: str) -> str:
    fields: dict = {
        'name': metadata.name,
        'description': metadata.description,
    }
    if metadata.requiredTools:
        fields['requiredTools'] = list(metadata.requiredTools)
    fields.update(metadata.extra)
    dumped = yaml.dump(fields, Dumper=_NoAliasDumper, allow_unicode=True,
                       sort_keys=False, default_flow_style=False)
    return '---\n' + dumped + '---\n' + body


class SkillLibrary:
    """Application service for the global skill library."""

    def __init__(self, projects):
        self.projects = projects
        self.store = gateway().skill_library(projects.library_state_dir)
        self._readonly_cache: OrderedDict[
            tuple[str, str, str, str | None], _ReadOnlyCacheEntry
        ] = OrderedDict()
        self._cache_lock = threading.RLock()


    def list(self, *, source: str = 'all', project_id=None, search: str = '',
             limit: int = 50, cursor: str | None = None) -> SkillList:
        if source not in {'all', 'builtin', 'user', 'project'}:
            raise ProjectError('技能来源参数无效。', 422, code='invalid_input')
        if not isinstance(limit, int) or limit < 1 or limit > 200:
            raise ProjectError('列表数量必须在 1–200 之间。', 422, code='invalid_input')
        for _ in range(READONLY_SNAPSHOT_ATTEMPTS):
            try:
                return self._list_snapshot(source, project_id, search, limit, cursor)
            except _ReadOnlySnapshotChanged:
                continue
        raise _source_stale()

    def _list_snapshot(self, source: str, project_id, search: str,
                       limit: int, cursor: str | None) -> SkillList:
        index = self.store.read()
        candidates = self._candidates(index, source, project_id)
        effective: dict[str, tuple[_Candidate, list[str], list[str]]] = {}
        for layer_order, candidate in candidates:
            key = candidate.name_key
            if key not in effective:
                effective[key] = (candidate, [], [])
            elif candidate.id != effective[key][0].id:
                _, sources, layers = effective[key]
                if candidate.source not in sources:
                    sources.append(candidate.source)
                if candidate.layer not in layers:
                    layers.append(candidate.layer)
        needle = (search or '').strip().casefold()
        rows = []
        for candidate, shadow_sources, shadow_layers in effective.values():
            if needle and needle not in candidate.name.casefold() and needle not in candidate.description.casefold():
                continue
            rows.append((candidate, tuple(shadow_sources), tuple(shadow_layers)))
        rows.sort(key=lambda row: (row[0].name_key, str(row[0].id)))
        view = _digest_bytes(json.dumps(
            [[str(row[0].id), row[0].version, row[0].view_token, row[0].name_key,
              row[0].source, row[0].layer, row[1], row[2]] for row in rows]
            + [source, str(project_id) if project_id else None, needle],
            ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        offset = 0
        if cursor:
            offset = self._read_cursor(cursor, view)
        page = rows[offset:offset + limit]
        next_cursor = None
        if offset + limit < len(rows):
            next_cursor = self._encode_cursor(offset + limit, view)
        items = []
        for candidate, shadow_sources, shadow_layers in page:
            summary = self._candidate_summary(candidate, shadow_sources, shadow_layers)
            if summary is not None:
                items.append(summary)
        return SkillList(items=tuple(items), nextCursor=next_cursor)

    def preview(self, data: bytes, *, format: SkillInputFormat = 'auto', project_id=None,
                skill_id=None) -> SkillPreviewResult:
        parsed = _parse_user_document(data, format)
        for _ in range(READONLY_SNAPSHOT_ATTEMPTS):
            try:
                return self._preview_snapshot(parsed, project_id, skill_id)
            except _ReadOnlySnapshotChanged:
                continue
        raise _source_stale()

    def _preview_snapshot(self, parsed: _ParsedSkill, project_id, skill_id) -> SkillPreviewResult:
        index = self.store.read()
        candidates = self._candidates(index, 'all', project_id)
        name_key = _name_key(parsed.metadata.name)
        matches: list[SkillSummary] = []
        effective_seen = False
        for _, candidate in candidates:
            if candidate.name_key != name_key:
                continue
            summary = self._candidate_summary(candidate, (), (), effective=not effective_seen)
            if summary is None:
                continue
            effective_seen = True
            matches.append(summary)
        target = None
        if skill_id is not None:
            key = UUID(str(skill_id))
            entry = index.entries.get(key)
            if entry is not None and entry.state == 'active':
                candidate = self._entry_candidate(entry)
                target = self._candidate_summary(candidate, (), ())
        return SkillPreviewResult(
            metadata=parsed.metadata,
            document=parsed.document,
            documentFingerprint=parsed.fingerprint,
            resources=tuple(SkillResource(path=item.path, digest=item.digest, size=item.size)
                            for item in parsed.resources),
            matches=tuple(matches),
            target=target,
        )

    def get(self, skill_id, version: int | None = None, *, project_id=None) -> SkillDetail:
        key = UUID(str(skill_id))
        index = self.store.read()
        content = self._resolve_content(index, key, version, project_id, allow_deleted=True)
        if any(not item.path or len(item.path) > 512 for item in content.resources):
            raise ProjectError('技能资源路径超出接口长度上限，无法完整返回。', 422, code='skill_export_unsupported')
        shadow_sources, shadow_layers = self._shadow_info(
            _name_key(content.metadata.name), content.layer, content.project_id, index,
        )
        return SkillDetail(
            id=content.id,
            source=content.source,
            layer=content.layer,
            state=content.state,
            name=content.metadata.name,
            description=content.metadata.description,
            version=content.version,
            createdAt=content.created_at,
            documentFingerprint=content.fingerprint,
            metadata=content.metadata,
            document=content.document,
            resources=tuple(SkillResourceContent(
                path=item.path, digest=item.digest, size=item.size, content=item.content,
            ) for item in content.resources),
            readOnly=content.read_only,
            shadowedSources=shadow_sources,
            shadowedLayers=shadow_layers,
            versions=content.versions,
        )

    def export(self, skill_id, version: int | None = None, *, project_id=None) -> tuple[str, bytes]:
        key = UUID(str(skill_id))
        index = self.store.read()
        content = self._resolve_content(index, key, version, project_id, allow_deleted=True)
        if content.read_only:
            self._ensure_portable(content.metadata, content.document_bytes, content.resources)
        else:
            self._ensure_user_content(content.document_bytes, content.resources)
        payload = _build_zip(content.document_bytes, content.resources)
        if len(payload) > SKILL_MAX_INPUT_BYTES:
            raise _too_large()
        return f'{content.metadata.name}.zip', payload


    def import_skill(self, data: bytes, *, operation_id: str, skill_id=None,
                     expected_version: int | None = None,
                     format: SkillInputFormat = 'auto') -> SkillMutationReceipt:
        self._validate_operation_id(operation_id)
        parsed = _parse_user_document(data, format)
        target_id = UUID(str(skill_id)) if skill_id is not None else None
        if target_id is not None and expected_version is None:
            raise ProjectError('更新技能必须提供匹配的当前版本。', 409, code='skill_version_conflict')
        if target_id is None and expected_version is not None:
            raise ProjectError('缺少要更新的技能标识。', 422, code='invalid_input')
        action = 'update' if target_id is not None else 'create'
        fingerprint = _request_digest({
            'action': action,
            'skillId': str(target_id) if target_id else None,
            'expectedVersion': expected_version,
            'rawDigest': parsed.raw_digest,
        })
        with self.store.transaction() as tx:
            index = tx.index
            replayed = self._replay(index, operation_id, fingerprint)
            if replayed is not None:
                return replayed
            stamp = _now()
            if target_id is not None:
                entry = index.entries.get(target_id)
                if entry is None:
                    self._raise_missing_or_readonly(index, target_id)
                if entry.state != 'active':
                    raise ProjectError('找不到该用户技能。', 404, code='skill_not_found')
                if _name_key(parsed.metadata.name) != _name_key(entry.name):
                    raise ProjectError('更新技能不能改变名称，请作为新技能导入。', 409, code='skill_name_changed')
                latest = entry.versions[-1]
                if expected_version != latest.version:
                    raise ProjectError('技能版本已变化，请重新读取后再更新。', 409, code='skill_version_conflict')
                version_number = latest.version + 1
                version = self._store_parsed(parsed, version_number, stamp)
                updated = entry.model_copy(update={
                    'name': parsed.metadata.name,
                    'updatedAt': stamp,
                    'versions': entry.versions + (version,),
                })
                entries = {**index.entries, target_id: updated}
                candidate = self._entry_candidate(updated)
                summary = self._summary(candidate, (), ())
                receipt = SkillMutationReceipt(
                    operationId=operation_id, action='update', skillId=target_id,
                    version=version_number, state='active', item=summary,
                )
                tx.commit(self._commit_index(index, entries, operation_id, action, fingerprint, receipt, stamp))
                return receipt
            name_key = _name_key(parsed.metadata.name)
            for entry in index.entries.values():
                if entry.state == 'active' and _name_key(entry.name) == name_key:
                    raise ProjectError('已存在同名技能，请选择其他名称或显式更新。', 409, code='skill_name_conflict')
            if self._builtin_has_name(name_key):
                raise ProjectError('内置技能已使用该名称。', 409, code='skill_builtin_name_conflict')
            entry_id = uuid4()
            version = self._store_parsed(parsed, 1, stamp)
            entry = SkillEntry(
                id=entry_id, name=parsed.metadata.name, state='active',
                createdAt=stamp, updatedAt=stamp, deletedAt=None, versions=(version,),
            )
            summary = self._summary(self._entry_candidate(entry), (), ())
            receipt = SkillMutationReceipt(
                operationId=operation_id, action='create', skillId=entry_id,
                version=1, state='active', item=summary,
            )
            tx.commit(self._commit_index(
                index, {**index.entries, entry_id: entry}, operation_id, action, fingerprint, receipt, stamp,
            ))
            return receipt

    def copy(self, skill_id, name: str, *, operation_id: str) -> SkillMutationReceipt:
        self._validate_operation_id(operation_id)
        try:
            new_name = _normalize_name(name)
        except _InvalidDocument:
            raise ProjectError('技能名称无效。', 422, code='skill_format_invalid') from None
        key = UUID(str(skill_id))
        fingerprint = _request_digest({'action': 'copy', 'skillId': str(key), 'name': new_name})
        with self.store.transaction() as tx:
            index = tx.index
            replayed = self._replay(index, operation_id, fingerprint)
            if replayed is not None:
                return replayed
            source = self._resolve_content(index, key, None, None, allow_deleted=False)
            if source.state != 'active':
                raise ProjectError('找不到该技能。', 404, code='skill_not_found')
            parsed = self._copy_parsed(source, new_name)
            name_key = _name_key(new_name)
            for entry in index.entries.values():
                if entry.state == 'active' and _name_key(entry.name) == name_key:
                    raise ProjectError('已存在同名技能，请选择其他名称。', 409, code='skill_name_conflict')
            if self._builtin_has_name(name_key):
                raise ProjectError('内置技能已使用该名称。', 409, code='skill_builtin_name_conflict')
            stamp = _now()
            entry_id = uuid4()
            version = self._store_parsed(parsed, 1, stamp)
            entry = SkillEntry(
                id=entry_id, name=new_name, state='active', createdAt=stamp,
                updatedAt=stamp, deletedAt=None, versions=(version,),
            )
            summary = self._summary(self._entry_candidate(entry), (), ())
            receipt = SkillMutationReceipt(
                operationId=operation_id, action='copy', skillId=entry_id,
                version=1, state='active', item=summary,
            )
            tx.commit(self._commit_index(
                index, {**index.entries, entry_id: entry}, operation_id, 'copy', fingerprint, receipt, stamp,
            ))
            return receipt

    def delete(self, skill_id, *, expected_version: int, operation_id: str) -> SkillMutationReceipt:
        self._validate_operation_id(operation_id)
        key = UUID(str(skill_id))
        fingerprint = _request_digest({
            'action': 'delete', 'skillId': str(key), 'expectedVersion': expected_version,
        })
        with self.store.transaction() as tx:
            index = tx.index
            replayed = self._replay(index, operation_id, fingerprint)
            if replayed is not None:
                return replayed
            entry = index.entries.get(key)
            if entry is None:
                self._raise_missing_or_readonly(index, key)
            if entry.state != 'active':
                raise ProjectError('找不到该用户技能。', 404, code='skill_not_found')
            latest = entry.versions[-1]
            if expected_version != latest.version:
                raise ProjectError('技能版本已变化，请重新读取后再删除。', 409, code='skill_version_conflict')
            stamp = _now()
            deleted = entry.model_copy(update={
                'state': 'deleted', 'deletedAt': stamp, 'updatedAt': stamp,
            })
            summary = self._summary(self._entry_candidate(deleted), (), ())
            receipt = SkillMutationReceipt(
                operationId=operation_id, action='delete', skillId=key,
                version=latest.version, state='deleted', item=summary,
            )
            tx.commit(self._commit_index(
                index, {**index.entries, key: deleted}, operation_id, 'delete', fingerprint, receipt, stamp,
            ))
            return receipt


    @staticmethod
    def _validate_operation_id(value: str) -> None:
        if not isinstance(value, str) or not value.strip() or len(value) > 200:
            raise ProjectError('operationId 无效。', 422, code='invalid_input')

    @staticmethod
    def _replay(index: SkillIndex, operation_id: str, fingerprint: str) -> SkillMutationReceipt | None:
        existing = index.operations.get(operation_id)
        if existing is None:
            return None
        if existing.requestFingerprint != fingerprint:
            raise _operation_error()
        try:
            return SkillMutationReceipt.model_validate(existing.response)
        except (ValidationError, TypeError, ValueError, RecursionError):
            raise ProjectError('技能库索引损坏或格式版本不受支持，未覆盖原文件。', 409,
                               code='skill_storage_corrupt') from None

    @staticmethod
    def _commit_index(index: SkillIndex, entries: dict, operation_id: str, action: str,
                      fingerprint: str, receipt: SkillMutationReceipt, stamp: str) -> SkillIndex:
        operation = SkillOperationRecord(
            operationId=operation_id, action=action, requestFingerprint=fingerprint,
            response=receipt.model_dump(mode='json'), createdAt=stamp,
        )
        return index.model_copy(update={
            'revision': index.revision + 1,
            'entries': entries,
            'operations': {**index.operations, operation_id: operation},
        })

    def _store_parsed(self, parsed: _ParsedSkill, version: int, stamp: str) -> SkillVersionRecord:
        document_digest = self.store.put_blob(parsed.document_bytes)
        resources = tuple(
            SkillResource(
                path=item.path,
                digest=self.store.put_blob(item.data),
                size=item.size,
            )
            for item in parsed.resources
        )
        return SkillVersionRecord(
            version=version,
            createdAt=stamp,
            documentFingerprint=parsed.fingerprint,
            metadata=parsed.metadata,
            document=document_digest,
            resources=resources,
        )


    def _scan_readonly(self, root: Path, source: str, layer: str,
                       project_id: str | None) -> list[_ReadOnlyMeta]:
        for _ in range(READONLY_SNAPSHOT_ATTEMPTS):
            try:
                if not root.is_dir() or root.is_symlink():
                    return []
            except OSError:
                return []
            collected = _collect_readonly_root(root)
            if collected is None:
                return []
            file_entries, dir_entries = collected
            skills = _build_readonly_snapshots(root, file_entries, dir_entries)
            items: list[_ReadOnlyMeta] = []
            try:
                for skill_root, files, signature in skills:
                    meta = self._readonly_meta(skill_root, source, layer, project_id,
                                               files=files, signature=signature)
                    if meta is not None:
                        items.append(meta)
            except _ReadOnlySnapshotChanged:
                continue
            if not _verify_root_snapshot(file_entries, dir_entries):
                continue
            return items
        raise _source_stale()

    @staticmethod
    def _readonly_cache_key(skill_root: Path, source: str, layer: str,
                            project_id: str | None) -> tuple[str, str, str, str | None]:
        return (str(skill_root), source, layer, project_id)

    def _remember_readonly(self, cache_key, signature, meta: _ReadOnlyMeta | None,
                           fingerprint: str | None = None) -> None:
        with self._cache_lock:
            existing = self._readonly_cache.get(cache_key)
            if existing is not None and existing.signature == signature:
                if meta is not None:
                    existing.meta = meta
                if fingerprint is not None:
                    existing.fingerprint = fingerprint
                self._readonly_cache.move_to_end(cache_key)
                return
            self._readonly_cache[cache_key] = _ReadOnlyCacheEntry(signature, meta, fingerprint)
            self._readonly_cache.move_to_end(cache_key)
            while len(self._readonly_cache) > READONLY_CACHE_LIMIT:
                self._readonly_cache.popitem(last=False)

    def _readonly_meta(self, skill_root, source: str, layer: str, project_id: str | None,
                       *, files, signature) -> _ReadOnlyMeta | None:
        cache_key = self._readonly_cache_key(skill_root, source, layer, project_id)
        with self._cache_lock:
            cached = self._readonly_cache.get(cache_key)
            if cached is not None and cached.signature == signature:
                self._readonly_cache.move_to_end(cache_key)
                return cached.meta
        sorted_files = sorted(files, key=lambda item: item[0])
        skill_entry = next(((rel, abs_path, info) for rel, abs_path, info in sorted_files
                            if rel == 'SKILL.md'), None)
        if skill_entry is None:
            raise _ReadOnlySnapshotChanged()
        _, skill_path_text, skill_info = skill_entry
        skill_root_path = Path(skill_root)
        file_refs = tuple((rel, Path(abs_path)) for rel, abs_path, _ in sorted_files)
        meta = None
        try:
            document = _normalize_text(Path(skill_path_text).read_bytes())
            document_bytes = document.encode('utf-8')
            metadata, _, _ = _parse_metadata(document, require_body=False)
            name_key = _name_key(metadata.name)
            identity = uuid5(_SKILL_NAMESPACE,
                             f'opendirector-skill:{layer}:{project_id or ""}:{name_key}')
            meta = _ReadOnlyMeta(
                id=identity,
                source=source,
                layer=layer,
                project_id=project_id,
                metadata=metadata,
                name_key=name_key,
                created_at=_time_from_ns(skill_info.st_mtime_ns),
                root=skill_root_path,
                files=file_refs,
                signature=signature,
                document_digest=hashlib.sha256(document_bytes).digest(),
                view_token=_signature_token(signature),
            )
        except (OSError, _InvalidDocument, ValueError):
            meta = None
        try:
            current = os.lstat(skill_path_text)
        except OSError:
            raise _ReadOnlySnapshotChanged() from None
        if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                or not _same_stat(current, skill_info)):
            raise _ReadOnlySnapshotChanged()
        self._remember_readonly(cache_key, signature, meta)
        return meta

    def _materialize_readonly(self, meta: _ReadOnlyMeta) -> _ReadOnlyItem:
        files = meta.files
        if not _verify_readonly_snapshot(meta.root, files, meta.signature):
            raise _ReadOnlySnapshotChanged()
        try:
            raw_files: dict[str, bytes] = {}
            for rel, path in files:
                raw_files[rel] = path.read_bytes()
            document = _normalize_text(raw_files['SKILL.md'])
            document_bytes = document.encode('utf-8')
            metadata, _, normalized = _parse_metadata(document, require_body=False)
            name_key = _name_key(metadata.name)
            identity = uuid5(_SKILL_NAMESPACE,
                             f'opendirector-skill:{meta.layer}:{meta.project_id or ""}:{name_key}')
            if identity != meta.id or name_key != meta.name_key or metadata != meta.metadata:
                raise _ReadOnlySnapshotChanged()
            files_digest: dict[str, bytes] = {'SKILL.md': document_bytes}
            resources: list[_Resource] = []
            for rel in sorted(raw_files):
                if rel == 'SKILL.md':
                    continue
                normalized_bytes, text = _normalize_text_bytes(raw_files[rel])
                files_digest[rel] = normalized_bytes
                valid = text is not None
                content = text if valid else normalized_bytes.decode('utf-8', errors='replace')
                resources.append(_Resource(
                    rel, normalized_bytes, _digest_bytes(normalized_bytes),
                    len(normalized_bytes), content, valid_text=valid,
                ))
            fingerprint = _document_fingerprint(files_digest)
        except _ReadOnlySnapshotChanged:
            raise
        except (OSError, KeyError, _InvalidDocument, ValueError):
            raise _ReadOnlySnapshotChanged() from None
        if not _verify_readonly_snapshot(meta.root, files, meta.signature):
            raise _ReadOnlySnapshotChanged()
        cache_key = self._readonly_cache_key(meta.root, meta.source, meta.layer, meta.project_id)
        self._remember_readonly(cache_key, meta.signature, meta, fingerprint)
        return _ReadOnlyItem(
            id=identity, source=meta.source, layer=meta.layer, project_id=meta.project_id,
            metadata=metadata, document=normalized, document_bytes=document_bytes,
            resources=tuple(resources), fingerprint=fingerprint, created_at=meta.created_at,
        )

    def _readonly_fingerprint(self, meta: _ReadOnlyMeta) -> str:
        cache_key = self._readonly_cache_key(meta.root, meta.source, meta.layer, meta.project_id)
        with self._cache_lock:
            cached = self._readonly_cache.get(cache_key)
            if (cached is not None and cached.signature == meta.signature
                    and cached.fingerprint is not None):
                self._readonly_cache.move_to_end(cache_key)
                return cached.fingerprint
        try:
            digest = hashlib.sha256()
            for rel, path in meta.files:
                if rel == 'SKILL.md':
                    content_digest = meta.document_digest
                else:
                    normalized_bytes, _ = _normalize_text_bytes(path.read_bytes())
                    content_digest = hashlib.sha256(normalized_bytes).digest()
                digest.update(rel.encode('utf-8') + b'\0' + content_digest)
            fingerprint = 'sha256:' + digest.hexdigest()
        except OSError:
            raise _ReadOnlySnapshotChanged() from None
        if not _verify_readonly_snapshot(meta.root, meta.files, meta.signature):
            raise _ReadOnlySnapshotChanged()
        self._remember_readonly(cache_key, meta.signature, meta, fingerprint)
        return fingerprint

    def _candidate_from_meta(self, meta: _ReadOnlyMeta) -> _Candidate:
        return _Candidate(
            id=meta.id,
            source=meta.source,
            layer=meta.layer,
            name=meta.metadata.name,
            name_key=meta.name_key,
            description=meta.metadata.description,
            version=1,
            fingerprint=None,
            read_only=True,
            view_token=meta.view_token,
            readonly=meta,
        )

    def _workspace_root(self) -> Path:
        return Path(self.projects.library_state_dir) / 'skills'

    def _project_directory(self, project_id) -> Path:
        wanted = str(project_id)
        for key, path in self._project_rows():
            if key == wanted:
                return path
        raise ProjectError('找不到该项目，无法读取工程技能层。', 404, code='skill_project_not_found')

    def _project_layer_roots(self, project_id) -> list[tuple[Path, str, str, str | None]]:
        roots: list[tuple[Path, str, str, str | None]] = []
        try:
            directory = self._project_directory(project_id)
        except ProjectError as error:
            if error.code != 'skill_project_not_found':
                raise
        else:
            roots.append((directory / '.opendirector' / 'skills', 'project', 'project', str(project_id)))
        roots.append((self._workspace_root(), 'project', 'workspace', None))
        return roots

    def _all_project_layer_roots(self) -> list[tuple[Path, str, str, str | None]]:
        roots = [(self._workspace_root(), 'project', 'workspace', None)]
        for key, path in self._project_rows():
            roots.append((path / '.opendirector' / 'skills', 'project', 'project', key))
        return roots

    def _readonly_by_id(self, skill_id: UUID, project_id=None) -> _ReadOnlyItem | None:
        if skill_id.version != 5:
            return None
        for _ in range(READONLY_SNAPSHOT_ATTEMPTS):
            try:
                return self._readonly_by_id_snapshot(skill_id, project_id)
            except _ReadOnlySnapshotChanged:
                continue
        raise _source_stale()

    def _readonly_by_id_snapshot(self, skill_id: UUID, project_id=None) -> _ReadOnlyItem | None:
        roots = [(self._builtin_root(), 'builtin', 'builtin', None)]
        if project_id is not None:
            roots.extend(self._project_layer_roots(project_id))
        else:
            roots.extend(self._all_project_layer_roots())
        seen_paths = set()
        for root, source, layer, pid in roots:
            key = (str(root), source, layer, pid)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            for meta in self._scan_readonly(root, source, layer, pid):
                if meta.id == skill_id:
                    return self._materialize_readonly(meta)
        return None

    def _builtin_root(self) -> Path:
        return Path(installation.builtin_skills())

    def _project_rows(self) -> list[tuple[str, Path]]:
        rows: dict[str, Path] = {}
        try:
            catalog = self.projects.list_projects(navigation=True)
        except ProjectError:
            catalog = {}
        for row in catalog.get('projects', ()):
            if row.get('id') and row.get('path'):
                rows[str(row['id'])] = Path(row['path'])
        root = getattr(self.projects, 'root', None)
        if root is None:
            root = Path(self.projects.library_state_dir).parent / 'projects'
        root = Path(root)
        if root.is_dir() and not root.is_symlink():
            try:
                entries = sorted(root.iterdir(), key=lambda item: item.name)
            except OSError:
                entries = []
            for entry in entries:
                if (entry.name.startswith('.') or entry.is_symlink() or not entry.is_dir()
                        or str(entry) in {str(path) for path in rows.values()}):
                    continue
                manifest = entry / 'project.json'
                if manifest.is_symlink() or not manifest.is_file():
                    continue
                try:
                    data = gateway().read_json(manifest)
                except (ProjectError, OSError, ValueError, TypeError):
                    continue
                if isinstance(data, dict) and data.get('id'):
                    rows.setdefault(str(data['id']), entry)
        return sorted(((key, path) for key, path in rows.items()), key=lambda item: item[0])

    def _builtin_has_name(self, name_key: str) -> bool:
        return any(meta.name_key == name_key
                   for meta in self._scan_readonly(
                       self._builtin_root(), 'builtin', 'builtin', None))

    def _candidates(self, index: SkillIndex, source: str, project_id) -> list[tuple[int, _Candidate]]:
        layers: list[tuple[Path, str, str, str | None]] = []
        if source == 'project':
            if project_id is None:
                raise ProjectError('读取工程技能层需要 projectId。', 422, code='skill_project_required')
            layers = self._project_layer_roots(project_id)
        elif source == 'builtin':
            layers = [(self._builtin_root(), 'builtin', 'builtin', None)]
        elif source == 'user':
            layers = []
        else:
            if project_id is not None:
                layers.extend(self._project_layer_roots(project_id))
            layers.append((self._builtin_root(), 'builtin', 'builtin', None))
        candidates: list[tuple[int, _Candidate]] = []
        order = 0
        if source in {'all', 'user'}:
            for entry in index.entries.values():
                if entry.state == 'active':
                    candidates.append((order, self._entry_candidate(entry)))
                    order += 1
        for root, item_source, layer, pid in layers:
            for meta in self._scan_readonly(root, item_source, layer, pid):
                candidates.append((order, self._candidate_from_meta(meta)))
                order += 1
        priority = {'project': 0, 'workspace': 1, 'user': 2, 'builtin': 3}
        candidates.sort(key=lambda pair: (priority.get(pair[1].layer, 9), pair[0], pair[1].name_key, str(pair[1].id)))
        if source == 'user':
            candidates = [(0, candidate) for _, candidate in candidates]
        return candidates

    @staticmethod
    def _entry_candidate(entry: SkillEntry) -> _Candidate:
        latest = entry.versions[-1]
        return _Candidate(
            id=entry.id,
            source='user',
            layer='user',
            name=latest.metadata.name,
            name_key=_name_key(latest.metadata.name),
            description=latest.metadata.description,
            version=latest.version,
            fingerprint=latest.documentFingerprint,
            read_only=False,
            state=entry.state,
            view_token=latest.documentFingerprint,
        )

    def _candidate_summary(self, candidate: _Candidate, shadow_sources: tuple[str, ...],
                           shadow_layers: tuple[str, ...], *, effective: bool = True) -> SkillSummary | None:
        if candidate.read_only and candidate.readonly is not None:
            fingerprint = self._readonly_fingerprint(candidate.readonly)
        else:
            fingerprint = candidate.fingerprint
        if fingerprint is None:
            return None
        return self._summary(candidate, shadow_sources, shadow_layers,
                             effective=effective, fingerprint=fingerprint)

    @staticmethod
    def _summary(candidate: _Candidate, shadow_sources: tuple[str, ...],
                 shadow_layers: tuple[str, ...], *, effective: bool = True,
                 fingerprint: str | None = None) -> SkillSummary:
        return SkillSummary(
            id=candidate.id,
            source=candidate.source,
            layer=candidate.layer,
            state=candidate.state,
            name=candidate.name,
            description=candidate.description,
            version=candidate.version,
            documentFingerprint=fingerprint if fingerprint is not None else candidate.fingerprint,
            readOnly=candidate.read_only,
            effective=effective,
            shadowedSources=shadow_sources,
            shadowedLayers=shadow_layers,
        )


    def _raise_missing_or_readonly(self, index: SkillIndex, skill_id: UUID):
        if skill_id.version == 5:
            item = self._readonly_by_id(skill_id)
            if item is not None:
                raise ProjectError('内置或工程技能为只读，不能更新或删除。', 409, code='skill_read_only')
        raise ProjectError('找不到该技能。', 404, code='skill_not_found')

    def _resolve_content(self, index: SkillIndex, skill_id: UUID, version: int | None,
                         project_id, *, allow_deleted: bool) -> _SkillContent:
        entry = index.entries.get(skill_id)
        if entry is not None:
            if entry.state == 'deleted' and version is None:
                if not allow_deleted:
                    raise ProjectError('找不到该用户技能。', 404, code='skill_not_found')
                raise ProjectError('找不到该技能。', 404, code='skill_not_found')
            if version is None:
                selected = entry.versions[-1]
            else:
                selected = next((item for item in entry.versions if item.version == version), None)
                if selected is None:
                    raise ProjectError('找不到该技能版本。', 404, code='skill_version_not_found')
            try:
                document_bytes = self.store.read_blob(selected.document)
                document = document_bytes.decode('utf-8')
            except UnicodeDecodeError:
                raise ProjectError('技能内容校验失败，请重新导入。', 409, code='skill_blob_corrupt') from None
            resources = []
            for resource in selected.resources:
                data = self.store.read_blob(resource.digest)
                try:
                    text = data.decode('utf-8')
                except UnicodeDecodeError:
                    raise ProjectError('技能内容校验失败，请重新导入。', 409, code='skill_blob_corrupt') from None
                resources.append(_Resource(resource.path, data, resource.digest, resource.size, text))
            return _SkillContent(
                id=entry.id, source='user', layer='user', state=entry.state,
                metadata=selected.metadata, version=selected.version,
                created_at=selected.createdAt, document=document,
                document_bytes=document_bytes, resources=tuple(resources),
                fingerprint=selected.documentFingerprint, project_id=None,
                read_only=False, versions=tuple(item.version for item in entry.versions),
            )
        item = self._readonly_by_id(skill_id, project_id)
        if item is None:
            raise ProjectError('找不到该技能。', 404, code='skill_not_found')
        if version is not None and version != 1:
            raise ProjectError('找不到该技能版本。', 404, code='skill_version_not_found')
        return _SkillContent(
            id=item.id, source=item.source, layer=item.layer, state='active',
            metadata=item.metadata, version=1, created_at=item.created_at,
            document=item.document, document_bytes=item.document_bytes,
            resources=item.resources, fingerprint=item.fingerprint,
            project_id=item.project_id, read_only=True, versions=(1,),
        )

    def _shadow_info(self, name_key: str, layer: str, project_id, index: SkillIndex):
        if layer == 'builtin':
            lower_layers: list[str] = []
        elif layer == 'user':
            lower_layers = ['builtin']
        elif layer == 'workspace':
            lower_layers = ['user', 'builtin']
        else:
            lower_layers = ['workspace', 'user', 'builtin']
        sources: list[str] = []
        layers: list[str] = []
        for lower in lower_layers:
            matches: list[tuple[str, str]] = []
            if lower == 'user':
                for entry in index.entries.values():
                    if entry.state == 'active' and _name_key(entry.name) == name_key:
                        matches.append(('user', 'user'))
            elif lower == 'builtin':
                for meta in self._scan_readonly(
                        self._builtin_root(), 'builtin', 'builtin', None):
                    if meta.name_key == name_key:
                        matches.append((meta.source, meta.layer))
            elif lower == 'workspace':
                for meta in self._scan_readonly(
                        self._workspace_root(), 'project', 'workspace', None):
                    if meta.name_key == name_key:
                        matches.append((meta.source, meta.layer))
            for source_name, layer_name in matches:
                if source_name not in sources:
                    sources.append(source_name)
                if layer_name not in layers:
                    layers.append(layer_name)
        return tuple(sources), tuple(layers)


    @staticmethod
    def _ensure_user_content(document_bytes: bytes, resources: tuple[_Resource, ...]) -> None:
        if len(document_bytes) > SKILL_MAX_DOCUMENT_BYTES:
            raise _too_large()
        if len(resources) > SKILL_MAX_RESOURCES:
            raise ProjectError('技能资源数量超过用户文档上限。', 422, code='skill_export_unsupported')
        total = len(document_bytes)
        seen: set[str] = set()
        for item in resources:
            try:
                _validate_resource_path(item.path)
            except _InvalidDocument:
                raise ProjectError('技能资源路径不符合用户文档格式。', 422, code='skill_export_unsupported') from None
            if item.path == 'SKILL.md' or not item.valid_text:
                raise ProjectError('技能资源无法表示为用户文本资源。', 422, code='skill_export_unsupported')
            if item.size > SKILL_MAX_DOCUMENT_BYTES:
                raise ProjectError('技能资源超过用户文档单文件上限。', 422, code='skill_export_unsupported')
            key = unicodedata.normalize('NFC', item.path).casefold()
            if key in seen:
                raise ProjectError('技能包含冲突的资源路径。', 422, code='skill_export_unsupported')
            seen.add(key)
            total += len(item.data)
        if total > SKILL_MAX_NORMALIZED_BYTES:
            raise ProjectError('规范化技能文档超过用户文档总量上限。', 422, code='skill_export_unsupported')

    def _ensure_portable(self, metadata: SkillMetadata, document_bytes: bytes,
                         resources: tuple[_Resource, ...]) -> None:
        self._ensure_user_content(document_bytes, resources)
        try:
            text = document_bytes.decode('utf-8')
            _, body, _ = _split_document(text, require_body=True)
            rendered = _render_document(metadata, body)
        except (_InvalidDocument, UnicodeDecodeError):
            raise ProjectError('技能文档无法导出为用户技能。', 422, code='skill_export_unsupported') from None
        if len(rendered.encode('utf-8')) > SKILL_MAX_DOCUMENT_BYTES:
            raise _too_large()

    def _copy_parsed(self, source: _SkillContent, new_name: str) -> _ParsedSkill:
        self._ensure_portable(source.metadata, source.document_bytes, source.resources)
        try:
            _, body, _ = _split_document(source.document, require_body=True)
        except _InvalidDocument:
            raise ProjectError('技能文档无法复制为用户技能。', 422, code='skill_export_unsupported') from None
        metadata = source.metadata.model_copy(update={'name': new_name})
        rendered = _render_document(metadata, body)
        document_bytes = rendered.encode('utf-8')
        self._ensure_user_content(document_bytes, source.resources)
        files = {'SKILL.md': document_bytes, **{item.path: item.data for item in source.resources}}
        fingerprint = _document_fingerprint(files)
        return _ParsedSkill(
            metadata=metadata, document=rendered, document_bytes=document_bytes,
            body=body, resources=source.resources, fingerprint=fingerprint,
            raw_digest=_digest_bytes(document_bytes),
        )

    @staticmethod
    def _encode_cursor(offset: int, view: str) -> str:
        payload = json.dumps({'o': offset, 'f': view}, separators=(',', ':')).encode('utf-8')
        return base64.urlsafe_b64encode(payload).decode('ascii').rstrip('=')

    @staticmethod
    def _read_cursor(cursor: str, view: str) -> int:
        try:
            raw = base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4))
            data = json.loads(raw.decode('utf-8'))
            if not isinstance(data, dict) or data.get('f') != view or not isinstance(data.get('o'), int) or data['o'] < 0:
                raise ValueError
            return data['o']
        except (ValueError, TypeError, UnicodeDecodeError, binascii.Error, json.JSONDecodeError):
            raise ProjectError('技能列表游标已过期，请重新加载列表。', 409, code='skill_cursor_stale') from None


def decode_skill_content(content: str, encoding: SkillContentEncoding) -> bytes:
    """Decode a preview/import JSON payload before document parsing."""
    if encoding == 'utf8':
        try:
            return content.encode('utf-8')
        except UnicodeEncodeError:
            raise _format_error() from None
    if encoding == 'base64':
        try:
            return base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError):
            raise _format_error() from None
    raise _format_error()
