"""Content-addressed storage for the global library.

Layout (under the repository state dir, never inside any project):

    projects/.opendirector/library/index.json
    projects/.opendirector/library/blobs/<sha256>

Blobs are keyed by content hash, so the same bytes stored twice occupy one
file (invariant L6). Deleting a library item only flips its state to 'trashed';
bytes are removed only when no item references them any more (invariant L5).
"""
import hashlib
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from filelock import FileLock, Timeout

from opendirector.domain.creation.base import Fingerprint
from opendirector.domain.creation.library import (
    LibraryIndex, LibraryItem, LibraryMediaKind, LibraryMediaMetadata,
    LibraryOrigin, LibrarySubjectSnapshot,
)
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.local_projects import child, read_json, write_json

INDEX = 'index.json'
BLOBS = 'blobs'
LOCK = 'library.lock'
MAX_ITEMS = 100000
STAGING_PREFIX = '.library-stage-'
STAGING_SUFFIX = '.tmp'
LEGACY_STAGING_PREFIX = '.library-'
MAINTENANCE_RETRY_BASE_SECONDS = 1.0
MAINTENANCE_RETRY_MAX_SECONDS = 60.0

logger = logging.getLogger(__name__)

MEDIA_BY_MIME_PREFIX = (('image/', 'image'), ('video/', 'video'), ('audio/', 'audio'))


def media_kind(mime: str, name: str = '') -> LibraryMediaKind:
    lowered = (mime or '').lower()
    for prefix, kind in MEDIA_BY_MIME_PREFIX:
        if lowered.startswith(prefix):
            return kind
    return 'file'


def fingerprint(data: bytes) -> str:
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _unlink_lock_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _release_staging_lock(lock: FileLock, path: Path, *, retire: bool = True) -> None:
    if not retire:
        lock.release()
        return
    if os.name == 'nt':
        lock.release()
        _unlink_lock_file(path)
        return
    try:
        _unlink_lock_file(path)
    finally:
        lock.release()


class LibraryStore:
    """Reads and writes the global library index and its blobs."""

    def __init__(self, state_dir: Path, *, maintain: bool = True):
        self.root = Path(state_dir) / 'library'
        self.blobs = self.root / BLOBS
        self.index_path = self.root / INDEX
        self.root.mkdir(parents=True, exist_ok=True)
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.lock = FileLock(self.root / LOCK, timeout=15, preserve_lock_file=True)
        self._maintenance_guard = threading.RLock()
        self._maintenance_failures = 0
        self._maintenance_next_attempt = 0.0
        self.maintenance_pending = True
        if maintain:
            self.maintain()

    # -- index -------------------------------------------------------------

    def read(self) -> LibraryIndex:
        self.ensure_maintained()
        if self.maintenance_pending:
            try:
                self.lock.acquire(timeout=0)
            except Timeout as error:
                raise self._index_error('库索引暂时不可用，请稍后重试。', 'storage_busy') from error
            try:
                return self._read_valid_index(require_blobs=False)
            finally:
                self.lock.release()
        with self.lock:
            return self._read_valid_index(require_blobs=False)

    def write(self, index: LibraryIndex) -> None:
        write_json(self.index_path, index.model_dump(mode='json'))

    class _Transaction:
        def __init__(self, store):
            self.store = store
            self.index = None

        def __enter__(self):
            self.store.lock.acquire()
            try:
                self.index = self.store.read()
            except BaseException:
                self.store.lock.release()
                raise
            return self

        def __exit__(self, kind, value, traceback):
            try:
                if kind is None:
                    self.store.write(self.index)
            finally:
                self.store.lock.release()
            return False

        def commit_partial(self):
            """Persist the in-memory index before physical cleanup runs."""
            self.store.write(self.index)

    def transaction(self):
        return self._Transaction(self)

    # -- blobs -------------------------------------------------------------

    def blob_path(self, sha: str) -> Path:
        return child(self.blobs, sha)

    def has_blob(self, sha: str) -> bool:
        return self.blob_path(sha).exists()

    def put_blob(self, data: bytes) -> str:
        self.read()
        writer = self.open_blob_writer()
        try:
            writer.write(data)
            return writer.commit()
        finally:
            writer.abort()

    def open_blob_writer(self) -> 'BlobWriter':
        """Stage bytes on disk so a stream never has to fit in memory."""
        return BlobWriter(self)

    def read_blob(self, sha: str) -> bytes:
        with self.open_blob(sha) as stream:
            return stream.read()

    def open_blob(self, sha: str):
        path = self.blob_path(sha)
        if not path.exists():
            raise ProjectError('库素材已丢失，请重新导入。', 410)
        return path.open('rb')

    def drop_blob(self, sha: str) -> None:
        with self.lock:
            self._read_valid_index(require_blobs=False)
            self.blob_path(sha).unlink(missing_ok=True)

    @staticmethod
    def _staging_lock_path(path: Path) -> Path:
        return path.with_name(path.name + '.lock')

    @staticmethod
    def _is_managed_blob(name: str) -> bool:
        return len(name) == 64 and all(char in '0123456789abcdef' for char in name)

    @staticmethod
    def _is_new_staging(name: str) -> bool:
        return name.startswith(STAGING_PREFIX) and name.endswith(STAGING_SUFFIX)

    @classmethod
    def _is_legacy_staging(cls, name: str) -> bool:
        return (name.startswith(LEGACY_STAGING_PREFIX)
                and not name.startswith(STAGING_PREFIX)
                and name.endswith(STAGING_SUFFIX))

    @staticmethod
    def _is_staging_lock(name: str) -> bool:
        return (name.startswith(LEGACY_STAGING_PREFIX)
                and name.endswith(STAGING_SUFFIX + '.lock'))

    def _managed_names_present(self) -> bool:
        for path in self.blobs.iterdir():
            if (self._is_managed_blob(path.name)
                    or self._is_new_staging(path.name)
                    or self._is_legacy_staging(path.name)
                    or self._is_staging_lock(path.name)):
                return True
        return False

    def _index_error(self, message: str, code: str) -> ProjectError:
        self.maintenance_pending = True
        return ProjectError(message, 409, code=code)

    def _parse_index(self) -> LibraryIndex:
        try:
            raw = read_json(self.index_path)
        except ProjectError as error:
            self.maintenance_pending = True
            raise error
        except (OSError, ValueError) as error:
            raise self._index_error('库索引格式无效。', 'library_index_invalid') from error
        if not isinstance(raw, dict):
            raise self._index_error('库索引格式无效。', 'library_index_invalid')
        if any(key not in raw for key in ('version', 'revision', 'items')):
            raise self._index_error('库索引缺少必要字段。', 'library_index_invalid')
        if type(raw['version']) is not int or raw['version'] != 1:
            raise self._index_error('库索引版本无效。', 'library_index_invalid')
        if type(raw['revision']) is not int or raw['revision'] < 1:
            raise self._index_error('库索引修订号无效。', 'library_index_invalid')
        if not isinstance(raw['items'], dict):
            raise self._index_error('库索引条目无效。', 'library_index_invalid')
        try:
            return LibraryIndex.model_validate(raw)
        except ValueError as error:
            raise self._index_error('库索引格式无效。', 'library_index_invalid') from error

    def _read_valid_index(self, *, require_blobs: bool) -> LibraryIndex:
        if self.index_path.is_symlink():
            raise self._index_error('库索引不能是符号链接。', 'library_index_invalid')
        if not self.index_path.exists():
            if self._managed_names_present():
                raise self._index_error('库索引缺失，无法确认素材引用。', 'library_index_missing')
            index = LibraryIndex()
            self.write(index)
            return index
        if not self.index_path.is_file():
            raise self._index_error('库索引必须是常规文件。', 'library_index_invalid')
        index = self._parse_index()
        if require_blobs:
            for sha in index.referenced():
                blob = self.blob_path(sha)
                if not blob.is_file() or blob.is_symlink():
                    raise self._index_error('库索引引用的素材副本缺失。', 'library_index_invalid')
        return index

    def _maintenance_delay(self) -> float:
        exponent = min(self._maintenance_failures - 1, 16)
        return min(MAINTENANCE_RETRY_MAX_SECONDS,
                   MAINTENANCE_RETRY_BASE_SECONDS * (2 ** exponent))

    def _record_maintenance_failure(self) -> None:
        self.maintenance_pending = True
        self._maintenance_failures += 1
        self._maintenance_next_attempt = time.monotonic() + self._maintenance_delay()
        logger.exception('library.maintenance.failed')

    def _attempt_maintenance(self, *, lock_timeout: float | None) -> list[str] | None:
        self.maintenance_pending = True
        try:
            if lock_timeout is None:
                self.lock.acquire()
            else:
                self.lock.acquire(timeout=lock_timeout)
        except Exception:
            self._record_maintenance_failure()
            return None
        try:
            index = self._read_valid_index(require_blobs=True)
            removed = self._collect_locked(index)
        except Exception:
            self._record_maintenance_failure()
            return None
        finally:
            self.lock.release()
        self.maintenance_pending = False
        self._maintenance_failures = 0
        self._maintenance_next_attempt = 0.0
        return removed

    def _run_maintenance(self, *, lock_timeout: float | None) -> list[str] | None:
        previous_failures = self._maintenance_failures
        try:
            return self._attempt_maintenance(lock_timeout=lock_timeout)
        except Exception:
            if self._maintenance_failures == previous_failures:
                self._record_maintenance_failure()
            return None

    def maintain(self) -> list[str] | None:
        with self._maintenance_guard:
            return self._run_maintenance(lock_timeout=None)

    def ensure_maintained(self) -> bool:
        if not self.maintenance_pending:
            return True
        if not self._maintenance_guard.acquire(blocking=False):
            return False
        try:
            if not self.maintenance_pending:
                return True
            if time.monotonic() < self._maintenance_next_attempt:
                return False
            self._run_maintenance(lock_timeout=0.0)
            return not self.maintenance_pending
        finally:
            self._maintenance_guard.release()

    def collect(self, index: LibraryIndex) -> list[str]:
        """Remove blob files that no item (active or trashed) still references.

        Must be called with a persisted index so a crash cannot orphan bytes.
        """
        with self.lock:
            persisted = self._read_valid_index(require_blobs=True)
            if index != persisted:
                raise ProjectError('库索引与回收参数不一致。', 409, code='library_index_invalid')
            return self._collect_locked(persisted)

    def _collect_locked(self, persisted: LibraryIndex) -> list[str]:
        removed = []
        keep = persisted.referenced()
        entries = list(self.blobs.iterdir())
        for path in entries:
            if not path.is_file() or path.is_symlink() or not self._is_managed_blob(path.name):
                continue
            if path.name not in keep:
                path.unlink(missing_ok=True)
                removed.append(path.name)
        for path in entries:
            if not path.is_file() or path.is_symlink() or not self._is_new_staging(path.name):
                continue
            lock_path = self._staging_lock_path(path)
            staging_lock = FileLock(lock_path, preserve_lock_file=True)
            try:
                staging_lock.acquire(timeout=0)
            except Timeout:
                continue
            deleted = False
            try:
                path.unlink(missing_ok=True)
                deleted = True
                removed.append(path.name)
            finally:
                _release_staging_lock(staging_lock, lock_path, retire=deleted)
        for path in entries:
            if not path.is_file() or path.is_symlink() or not self._is_staging_lock(path.name):
                continue
            temporary = path.with_name(path.name[:-len('.lock')])
            if temporary.exists():
                continue
            staging_lock = FileLock(path, preserve_lock_file=True)
            try:
                staging_lock.acquire(timeout=0)
            except Timeout:
                continue
            _release_staging_lock(staging_lock, path)
        return removed

    # -- item construction -------------------------------------------------

    def new_asset(self, blob: str, name: str, mime: str, origin: LibraryOrigin,
                  metadata: LibraryMediaMetadata | None = None) -> LibraryItem:
        kind = media_kind(mime, name)
        facts = metadata or LibraryMediaMetadata(mimeType=mime or 'application/octet-stream', size=0)
        return LibraryItem(
            id=uuid4(), kind='asset', name=name, createdAt=now(), blob=blob,
            mediaKind=kind, metadata=facts, origin=origin,
        )

    def new_subject(self, name: str, subject: LibrarySubjectSnapshot, origin: LibraryOrigin,
                    preview: str | None = None) -> LibraryItem:
        return LibraryItem(
            id=uuid4(), kind='subject', name=name, createdAt=now(),
            subject=subject, preview=preview, origin=origin,
        )

class BlobWriter:
    """Hash and fsync one staged blob without holding its bytes in memory."""

    def __init__(self, store: LibraryStore):
        self.store = store
        self.digest = hashlib.sha256()
        self.size = 0
        self.closed = False
        self.path = None
        self.lock_path = None
        self._staging_lock = None
        while True:
            token = uuid4().hex
            path = store.blobs / f'{STAGING_PREFIX}{token}{STAGING_SUFFIX}'
            lock_path = store._staging_lock_path(path)
            staging_lock = FileLock(lock_path, timeout=0, thread_local=False, preserve_lock_file=True)
            try:
                staging_lock.acquire()
            except Timeout:
                continue
            try:
                fd = os.open(
                    path,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0),
                    0o600,
                )
            except FileExistsError:
                _release_staging_lock(staging_lock, lock_path, retire=not path.exists())
                continue
            except BaseException:
                _release_staging_lock(staging_lock, lock_path, retire=not path.exists())
                raise
            self.path = path
            self.lock_path = lock_path
            self._staging_lock = staging_lock
            self.stream = os.fdopen(fd, 'wb')
            break

    def write(self, data: bytes) -> None:
        if not data:
            return
        self.digest.update(data)
        self.size += len(data)
        self.stream.write(data)

    def _release_staging(self, *, retire: bool = True) -> None:
        staging_lock, lock_path = self._staging_lock, self.lock_path
        if staging_lock is None:
            return
        self._staging_lock = None
        if lock_path is not None:
            _release_staging_lock(staging_lock, lock_path, retire=retire)

    def commit(self) -> str:
        self.stream.flush()
        os.fsync(self.stream.fileno())
        self.stream.close()
        self.closed = True
        sha = self.digest.hexdigest()
        path = self.store.blob_path(sha)
        try:
            if path.exists():
                self.path.unlink(missing_ok=True)
            else:
                os.replace(self.path, path)
        finally:
            self._release_staging(retire=not self.path.exists())
        return sha

    def abort(self) -> None:
        removed = False
        try:
            if not self.closed:
                try:
                    self.stream.close()
                finally:
                    self.closed = True
        finally:
            try:
                if self.path is not None:
                    self.path.unlink(missing_ok=True)
                removed = True
            finally:
                self._release_staging(retire=removed)
