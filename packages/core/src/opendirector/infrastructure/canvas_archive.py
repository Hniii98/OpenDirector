"""Desktop transport for the existing .canvas format. Only media is staged on disk."""
from base64 import b64decode
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory, NamedTemporaryFile
from threading import Condition, Event, Lock
from uuid import UUID, uuid4
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_STORED, ZIP_DEFLATED
import zlib

from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.directories import sync_directory
from opendirector.infrastructure.linked_bindings import _absolute, open_original
from opendirector.ports.files import CHUNK_BYTES, copy_verified_asset


CONTROL_LIMIT = 64 * 1024**2


def invalid():
    return ProjectError('画布归档损坏或格式不受支持。', 422, code='canvas_archive_invalid')


def cancelled():
    return ProjectError('归档操作已取消。', 409, code='canvas_archive_cancelled')


def no_space():
    return ProjectError('磁盘空间不足。', 507, code='canvas_archive_space')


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


def chunks(source, *cancels):
    while True:
        if any(c.is_set() for c in cancels if c is not None):
            raise cancelled()
        chunk = source.read(CHUNK_BYTES)
        if not chunk:
            return
        yield chunk


def read_control(archive, name):
    with archive.open(name) as stream:
        data = stream.read(CONTROL_LIMIT + 1)
    if len(data) > CONTROL_LIMIT:
        raise invalid()
    return data


@contextmanager
def archive_errors():
    try:
        yield
    except OSError as error:
        if error.errno == errno.ENOSPC:
            raise no_space() from None
        raise
    except (BadZipFile, ValueError, KeyError, TypeError, EOFError, zlib.error, NotImplementedError, OverflowError):
        raise invalid() from None


@dataclass
class StagedArchive:
    directory: TemporaryDirectory
    media: dict
    lock: Lock
    target: UUID | None = None
    cancel: Event = field(default_factory=Event)


class CanvasArchives:
    def __init__(self, assets):
        self.projects = assets.projects
        self.assets = assets
        self.lock = Lock()
        self.idle = Condition(self.lock)
        self.staged = {}
        self.inflight = {}
        self.closed = False

    @contextmanager
    def _track(self, session, cancel=None, *, op_cancel=None):
        token = object()
        event = op_cancel or Event()
        with self.lock:
            if self.closed or event.is_set() or (cancel and cancel.is_set()):
                raise cancelled()
            self.inflight[token] = (session, event)
        try:
            yield token, event
        finally:
            with self.lock:
                self.inflight.pop(token, None)
                self.idle.notify_all()

    def active_count(self):
        with self.lock:
            return len(self.inflight)

    def export(self, pid, destination, manifest, canvas, sources, *, cancel=None):
        with self._track(None, cancel) as (_, op_cancel):
            target = _absolute(destination)
            if target.suffix.lower() != '.canvas':
                raise invalid()
            items = entries(manifest)
            if set(items) != set(sources):
                raise invalid()
            snapshot = self.projects.snapshot(pid)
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
                manifest_bytes = json.dumps(manifest, ensure_ascii=False).encode('utf-8')
                if not isinstance(canvas, str):
                    raise invalid()
                canvas_bytes = canvas.encode('utf-8')
                if max(len(manifest_bytes), len(canvas_bytes)) > CONTROL_LIMIT or not isinstance(json.loads(canvas), dict):
                    raise invalid()
            with archive_errors():
                with NamedTemporaryFile(dir=target.parent, prefix='.canvas-', delete=False) as temporary:
                    path = Path(temporary.name)
            try:
                with archive_errors():
                    with ZipFile(path, 'w', allowZip64=True) as archive:
                        archive.writestr('manifest.json', manifest_bytes, ZIP_DEFLATED)
                        archive.writestr('canvas.json', canvas_bytes, ZIP_DEFLATED)
                        for name, plan in planned.items():
                            item = items[name]
                            entry = ZipInfo(name)
                            entry.file_size = item['byteSize']
                            with archive.open(entry, 'w') as output:
                                for index, source in enumerate(plan):
                                    stream = (io.BytesIO(source) if isinstance(source, bytes) else
                                              self.assets.open_media(pid, source, snapshot=snapshot, purpose='copy')[0])
                                    with stream, (open(os.devnull, 'wb') if index else nullcontext(output)) as sink:
                                        copy_verified_asset(chunks(stream, cancel, op_cancel), sink, size=item['byteSize'],
                                                            fingerprint='sha256:' + item['sha256'])
                    if op_cancel.is_set() or (cancel and cancel.is_set()):
                        raise cancelled()
                    os.replace(path, target)
                    sync_directory(target.parent)
            finally:
                path.unlink(missing_ok=True)

    def unpack(self, session, path, *, cancel=None):
        with self._track(session, cancel) as (token, op_cancel):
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
                        elif entry.file_size > CONTROL_LIMIT:
                            raise invalid()
                        names.add(name)
                    manifest = json.loads(read_control(archive, 'manifest.json'))
                    declarations = entries(manifest)
                    if not declarations.keys() <= names:
                        raise invalid()
                    canvas = read_control(archive, 'canvas.json').decode('utf-8')
                    media = {}
                    remaining = shutil.disk_usage(directory.name).free
                    for entry in archive.infolist():
                        name = entry.filename
                        if not name.startswith('assets/'):
                            continue
                        remaining -= entry.file_size
                        if remaining < 0:
                            raise no_space()
                        media_token = uuid4()
                        size, digest = 0, hashlib.sha256()
                        with archive.open(entry) as source, (Path(directory.name) / str(media_token)).open('xb') as output:
                            for data in chunks(source, cancel, op_cancel):
                                size += len(data)
                                digest.update(data)
                                output.write(data)
                        item = declarations.get(name, {})
                        sha = digest.hexdigest()
                        if (size != entry.file_size or item.get('byteSize', size) != size or item.get('sha256', sha) != sha):
                            raise invalid()
                        media[name] = dict(token=str(media_token), byteSize=size, sha256=sha)
                operation = uuid4()
                with self.lock:
                    if self.closed or op_cancel.is_set() or (cancel and cancel.is_set()) or token not in self.inflight:
                        raise cancelled()
                    self.staged[session, operation] = StagedArchive(
                        directory, {UUID(v['token']): v for v in media.values()}, Lock())
                return dict(operationId=operation, manifest=manifest, canvas=canvas, media=media)
            except BaseException:
                directory.cleanup()
                raise

    def stage(self, pid, session, operation, token, handle, name, kind):
        with self.lock:
            if self.closed:
                raise cancelled()
            task = self.staged.get((session, operation))
            if not task or token not in task.media or task.target not in (None, pid):
                raise invalid()
            if task.cancel.is_set():
                raise cancelled()
            self.projects.verify_session(pid, session)
            task.target = pid
        with self._track(session, task.cancel, op_cancel=task.cancel):
            with task.lock:
                if task.cancel.is_set():
                    raise cancelled()
                meta = task.media[token]
                writer = self.assets.uploads.begin(pid, handle, session, name, expected_kind=kind)
                try:
                    with open_original(Path(task.directory.name) / str(token)) as stream:
                        copy_verified_asset(chunks(stream, task.cancel), writer, size=meta['byteSize'],
                                            fingerprint='sha256:' + meta['sha256'])
                    return writer.finish()
                except OSError as error:
                    if error.errno == errno.ENOSPC:
                        raise no_space() from None
                    raise
                finally:
                    writer.abort()

    def release(self, session=None, operation=None):
        with self.lock:
            if operation is None:
                for inflight_session, op_cancel in self.inflight.values():
                    if session is None or inflight_session == session:
                        op_cancel.set()
            tasks = [self.staged.pop(key) for key in list(self.staged)
                     if (session is None or key[0] == session) and (operation is None or key[1] == operation)]
            for task in tasks:
                task.cancel.set()
        for task in tasks:
            with task.lock:
                task.directory.cleanup()

    def close(self):
        with self.lock:
            self.closed = True
            for _, op_cancel in self.inflight.values():
                op_cancel.set()
            tasks = [self.staged.pop(key) for key in list(self.staged)]
            for task in tasks:
                task.cancel.set()
        for task in tasks:
            with task.lock:
                task.directory.cleanup()
        with self.lock:
            while self.inflight:
                self.idle.wait()
