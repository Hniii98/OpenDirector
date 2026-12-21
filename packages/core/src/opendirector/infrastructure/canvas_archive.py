"""Desktop transport for the existing .canvas format. Only media is staged on disk."""
from base64 import b64decode
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory, NamedTemporaryFile
from threading import Lock
from uuid import UUID, uuid4
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_STORED, ZIP_DEFLATED
import zlib

from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.directories import sync_directory
from opendirector.infrastructure.linked_bindings import open_original
from opendirector.ports.files import CHUNK_BYTES, copy_verified_asset


def invalid():
    return ProjectError('画布归档损坏或格式不受支持。', 422, code='canvas_archive_invalid')


def asset_path(value):
    if (not isinstance(value, str) or not value.startswith('assets/') or value.count('/') != 1
            or value[7:] in ('', '.', '..') or any(c in value for c in ('\\', ':', '\0'))):
        raise invalid()
    return value


def entries(manifest):
    if not isinstance(manifest, dict) or manifest.get('magic') != 'opendirector-canvas':
        raise invalid()
    if manifest.get('document', 'canvas.json') != 'canvas.json':
        raise invalid()
    assets = manifest.get('assets', [])
    if not isinstance(assets, list):
        raise invalid()
    result = {}
    for item in assets:
        if not isinstance(item, dict) or not isinstance(item.get('mimeType'), str):
            raise invalid()
        name = asset_path(item.get('path'))
        if name in result:
            raise invalid()
        result[name] = item
    return result


def chunks(source, cancel):
    while True:
        if cancel and cancel.is_set():
            raise ProjectError('归档操作已取消。', 409, code='canvas_archive_cancelled')
        chunk = source.read(CHUNK_BYTES)
        if not chunk:
            return
        yield chunk


@contextmanager
def archive_errors():
    try:
        yield
    except (BadZipFile, ValueError, KeyError, TypeError, EOFError, zlib.error, NotImplementedError, OverflowError):
        raise invalid() from None


@dataclass
class StagedArchive:
    directory: TemporaryDirectory
    media: dict
    lock: Lock
    target: UUID | None = None


class CanvasArchives:
    def __init__(self, assets):
        self.projects = assets.projects
        self.assets = assets
        self.lock = Lock()
        self.staged = {}

    def export(self, pid, destination, manifest, canvas, sources, *, cancel=None):
        target = Path(destination)
        if not target.is_absolute() or target.suffix.lower() != '.canvas':
            raise invalid()
        items = entries(manifest)
        if set(items) != set(sources):
            raise invalid()
        snapshot = self.projects.snapshot(pid)
        # Check every logical source before opening an output, including duplicates.
        planned = {}
        with archive_errors():
            for name, item in items.items():
                size, digest = item['byteSize'], item['sha256']
                if type(size) is not int or size < 0 or not isinstance(digest, str):
                    raise invalid()
                sources_for_entry = sources[name]
                if not isinstance(sources_for_entry, list) or not sources_for_entry:
                    raise invalid()
                plan = []
                for value in sources_for_entry:
                    if not isinstance(value, dict):
                        raise invalid()
                    if set(value) == {'assetId'}:
                        aid = UUID(str(value['assetId']))
                        stream, asset = self.assets.open_media(pid, aid, snapshot=snapshot, purpose='copy')
                        stream.close()
                        if (asset.metadata.size, asset.fingerprint) != (size, 'sha256:' + digest):
                            raise invalid()
                        plan.append(aid)
                    elif set(value) == {'inline'}:
                        plan.append(b64decode(value['inline'], validate=True))
                    else:
                        raise invalid()
                planned[name] = plan
        with archive_errors():
            if not isinstance(canvas, str) or not isinstance(json.loads(canvas), dict):
                raise invalid()
        with NamedTemporaryFile(dir=target.parent, prefix='.canvas-', delete=False) as temporary:
            path = Path(temporary.name)
        try:
            with ZipFile(path, 'w', allowZip64=True) as archive:
                archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False), ZIP_DEFLATED)
                archive.writestr('canvas.json', canvas, ZIP_DEFLATED)
                for name, plan in planned.items():
                    item = items[name]
                    entry = ZipInfo(name)
                    entry.file_size = item['byteSize']  # zipfile selects ZIP64 before streaming.
                    with archive.open(entry, 'w') as output:
                        for index, source in enumerate(plan):
                            stream = (io.BytesIO(source) if isinstance(source, bytes) else
                                      self.assets.open_media(pid, source, snapshot=snapshot, purpose='copy')[0])
                            # A duplicate must still match the project. Do not emit it twice.
                            with stream, (open(os.devnull, 'wb') if index else nullcontext(output)) as sink:
                                copy_verified_asset(chunks(stream, cancel), sink, size=item['byteSize'],
                                                    fingerprint='sha256:' + item['sha256'])
            if cancel and cancel.is_set():
                raise ProjectError('归档操作已取消。', 409, code='canvas_archive_cancelled')
            os.replace(path, target)
            sync_directory(target.parent)
        finally:
            path.unlink(missing_ok=True)

    def unpack(self, session, path, *, cancel=None):
        directory = TemporaryDirectory(prefix='canvas-import-', dir=self.projects.state_dir)
        try:
            with archive_errors(), open_original(path) as file, ZipFile(file, 'r') as archive:
                names = set()
                for entry in archive.infolist():
                    name = entry.filename
                    if (name != entry.orig_filename or name in names or entry.flag_bits & 1
                            or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                            or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)):
                        raise invalid()
                    if name not in ('manifest.json', 'canvas.json'):
                        asset_path(name)
                    # Control documents are JSON, never a container for large media.
                    elif entry.file_size > 64 * 1024**2:
                        raise invalid()
                    names.add(name)
                manifest = json.loads(archive.read('manifest.json'))
                declarations = entries(manifest)
                if not declarations.keys() <= names:
                    raise invalid()
                canvas = archive.read('canvas.json').decode('utf-8')
                media = {}
                remaining = shutil.disk_usage(directory.name).free
                for entry in archive.infolist():
                    name = entry.filename
                    if not name.startswith('assets/'):
                        continue
                    remaining -= entry.file_size
                    if remaining < 0:
                        raise ProjectError('磁盘空间不足。', 507, code='canvas_archive_space')
                    token = uuid4()
                    size, digest = 0, hashlib.sha256()
                    with archive.open(entry) as source, (Path(directory.name) / str(token)).open('xb') as output:
                        for data in chunks(source, cancel):
                            size += len(data)
                            digest.update(data)
                            output.write(data)
                    item = declarations.get(name, {})
                    sha = digest.hexdigest()
                    if (size != entry.file_size or item.get('byteSize', size) != size or item.get('sha256', sha) != sha):
                        raise invalid()
                    media[name] = dict(token=str(token), byteSize=size, sha256=sha)
            operation = uuid4()
            with self.lock:
                self.staged[session, operation] = StagedArchive(directory, {UUID(v['token']): v for v in media.values()}, Lock())
            return dict(operationId=operation, manifest=manifest, canvas=canvas, media=media)
        except BaseException:
            directory.cleanup()
            raise

    def stage(self, pid, session, operation, token, handle, name, kind):
        with self.lock:
            task = self.staged.get((session, operation))
            if not task or token not in task.media or task.target not in (None, pid):
                raise invalid()
            self.projects.verify_session(pid, session)
            task.target = pid
        with task.lock:
            meta = task.media[token]
            writer = self.assets.uploads.begin(pid, handle, session, name, expected_kind=kind)
            try:
                with open_original(Path(task.directory.name) / str(token)) as stream:
                    copy_verified_asset(chunks(stream, None), writer, size=meta['byteSize'],
                                        fingerprint='sha256:' + meta['sha256'])
                return writer.finish()
            finally:
                writer.abort()

    def release(self, session=None, operation=None):
        with self.lock:
            tasks = [self.staged.pop(key) for key in list(self.staged)
                     if (session is None or key[0] == session) and (operation is None or key[1] == operation)]
        for task in tasks:
            with task.lock:
                task.directory.cleanup()
