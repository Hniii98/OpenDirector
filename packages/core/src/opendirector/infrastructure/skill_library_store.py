"""Independent content-addressed storage for the global skill library.

Layout below the application state directory (never shared with the asset
library's blobs)::

    <state_dir>/skill-library/index.json
    <state_dir>/skill-library/blobs/<sha256>
    <state_dir>/skill-library/skill-library.lock

``index.json`` holds immutable version manifests and durable operationId
receipts in one atomic document so a successful write and its receipt commit
together. Blob reads verify the SHA-256 digest instead of trusting the path.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading

from filelock import FileLock
from pydantic import ValidationError

from opendirector.domain.creation.library_skills import (
    SkillEntry, SkillIndex, SkillMetadata, SkillMutationReceipt, SkillOperationRecord,
    SkillResource, SkillSummary, SkillVersionRecord,
)
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.directories import sync_directory
from opendirector.infrastructure.local_projects import child, staged_json

INDEX = 'index.json'
BLOBS = 'blobs'
LOCK = 'skill-library.lock'
_DIGEST = re.compile(r'^[0-9a-f]{64}$')


def _corrupt_index() -> ProjectError:
    return ProjectError('技能库索引损坏或格式版本不受支持，未覆盖原文件。', 409, code='skill_storage_corrupt')


def _exact_fields(raw, model, label: str) -> dict:
    if not isinstance(raw, dict) or set(raw) != set(model.model_fields):
        raise ValueError(f'Invalid skill index {label} fields')
    return raw


def _strict_int(value, minimum: int, label: str) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f'Invalid skill index {label}')
    return value


def _strict_str(value, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f'Invalid skill index {label}')
    return value


def _validate_raw_metadata(raw) -> None:
    _exact_fields(raw, SkillMetadata, 'metadata')
    _strict_str(raw['name'], 'metadata name')
    _strict_str(raw['description'], 'metadata description')
    if not isinstance(raw['requiredTools'], list) or any(not isinstance(item, str) for item in raw['requiredTools']):
        raise ValueError('Invalid skill index metadata requiredTools')
    if not isinstance(raw['extra'], dict):
        raise ValueError('Invalid skill index metadata extra')


def _validate_raw_resource(raw) -> None:
    _exact_fields(raw, SkillResource, 'resource')
    _strict_str(raw['path'], 'resource path')
    _strict_str(raw['digest'], 'resource digest')
    _strict_int(raw['size'], 0, 'resource size')


def _validate_raw_version(raw) -> None:
    _exact_fields(raw, SkillVersionRecord, 'version')
    _strict_int(raw['version'], 1, 'version number')
    _strict_str(raw['createdAt'], 'version createdAt')
    _strict_str(raw['documentFingerprint'], 'version documentFingerprint')
    _validate_raw_metadata(raw['metadata'])
    _strict_str(raw['document'], 'version document')
    if not isinstance(raw['resources'], list):
        raise ValueError('Invalid skill index version resources')
    for resource in raw['resources']:
        _validate_raw_resource(resource)


def _validate_raw_entry(raw) -> None:
    _exact_fields(raw, SkillEntry, 'entry')
    _strict_str(raw['id'], 'entry id')
    _strict_str(raw['name'], 'entry name')
    if raw['state'] not in {'active', 'deleted'}:
        raise ValueError('Invalid skill index entry state')
    _strict_str(raw['createdAt'], 'entry createdAt')
    _strict_str(raw['updatedAt'], 'entry updatedAt')
    if raw['deletedAt'] is not None and not isinstance(raw['deletedAt'], str):
        raise ValueError('Invalid skill index entry deletedAt')
    if not isinstance(raw['versions'], list) or not raw['versions']:
        raise ValueError('Invalid skill index entry versions')
    for version in raw['versions']:
        _validate_raw_version(version)


def _validate_raw_summary(raw) -> None:
    _exact_fields(raw, SkillSummary, 'summary')
    _strict_str(raw['id'], 'summary id')
    if raw['source'] not in {'builtin', 'user', 'project'}:
        raise ValueError('Invalid skill index summary source')
    if raw['layer'] not in {'builtin', 'user', 'project', 'workspace'}:
        raise ValueError('Invalid skill index summary layer')
    if raw['state'] not in {'active', 'deleted'}:
        raise ValueError('Invalid skill index summary state')
    _strict_str(raw['name'], 'summary name')
    _strict_str(raw['description'], 'summary description')
    _strict_int(raw['version'], 1, 'summary version')
    _strict_str(raw['documentFingerprint'], 'summary documentFingerprint')
    if type(raw['readOnly']) is not bool or type(raw['effective']) is not bool:
        raise ValueError('Invalid skill index summary flags')
    if (not isinstance(raw['shadowedSources'], list)
            or any(item not in {'builtin', 'user', 'project'} for item in raw['shadowedSources'])):
        raise ValueError('Invalid skill index summary shadowedSources')
    if (not isinstance(raw['shadowedLayers'], list)
            or any(item not in {'builtin', 'user', 'project', 'workspace'} for item in raw['shadowedLayers'])):
        raise ValueError('Invalid skill index summary shadowedLayers')


def _validate_raw_receipt(raw) -> None:
    _exact_fields(raw, SkillMutationReceipt, 'receipt')
    _strict_str(raw['operationId'], 'receipt operationId')
    if raw['action'] not in {'create', 'update', 'copy', 'delete'}:
        raise ValueError('Invalid skill index receipt action')
    _strict_str(raw['skillId'], 'receipt skillId')
    _strict_int(raw['version'], 1, 'receipt version')
    if raw['state'] not in {'active', 'deleted'}:
        raise ValueError('Invalid skill index receipt state')
    _validate_raw_summary(raw['item'])


def _validate_raw_operation(key, raw) -> None:
    _exact_fields(raw, SkillOperationRecord, 'operation')
    _strict_str(raw['operationId'], 'operation operationId')
    if raw['operationId'] != key:
        raise ValueError('Mismatched skill index operation key')
    if raw['action'] not in {'create', 'update', 'copy', 'delete'}:
        raise ValueError('Invalid skill index operation action')
    _strict_str(raw['requestFingerprint'], 'operation requestFingerprint')
    if not isinstance(raw['response'], dict):
        raise ValueError('Invalid skill index operation response')
    _validate_raw_receipt(raw['response'])
    _strict_str(raw['createdAt'], 'operation createdAt')


def _parse_index(raw) -> SkillIndex:
    _exact_fields(raw, SkillIndex, 'root')
    if type(raw['version']) is not int or raw['version'] != 1:
        raise ValueError('Unsupported skill index version')
    _strict_int(raw['revision'], 1, 'revision')
    if not isinstance(raw['entries'], dict) or not isinstance(raw['operations'], dict):
        raise ValueError('Invalid skill index collections')
    for key, entry in raw['entries'].items():
        _validate_raw_entry(entry)
        if not isinstance(key, str) or key != entry['id']:
            raise ValueError('Mismatched skill index entry key')
    for key, operation in raw['operations'].items():
        if not isinstance(key, str):
            raise ValueError('Invalid skill index operation key')
        _validate_raw_operation(key, operation)
    index = SkillIndex.model_validate(raw)
    for operation in index.operations.values():
        try:
            SkillMutationReceipt.model_validate(operation.response)
        except Exception:
            raise ValueError('Invalid stored skill operation response') from None
    return index


class SkillLibraryStore:
    """Reads and atomically commits the global skill-library index and blobs."""

    def __init__(self, state_dir: Path):
        self.root = Path(state_dir) / 'skill-library'
        self.blobs = self.root / BLOBS
        self.index_path = self.root / INDEX
        self._thread_lock = threading.RLock()
        self._tx_local = threading.local()
        self._cache_lock = threading.Lock()
        self._index_cache = None
        self.lock = FileLock(self.root / LOCK, timeout=30)

    def _ensure_dirs(self) -> None:
        for path in (self.root, self.blobs):
            if path.is_symlink():
                raise ProjectError('技能库存储目录不能是符号链接。', 409, code='skill_storage_corrupt')
            path.mkdir(parents=True, exist_ok=True)
            if not path.is_dir():
                raise ProjectError('技能库存储目录被占用。', 409, code='skill_storage_corrupt')

    def _checkpoint(self, stage: str) -> None:
        """Fault-injection boundary used by storage recovery tests."""


    def _signature(self):
        try:
            info = os.lstat(self.index_path)
        except FileNotFoundError:
            return None
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def read(self) -> SkillIndex:
        if not os.path.lexists(self.index_path):
            with self._cache_lock:
                self._index_cache = None
            return SkillIndex()
        signature = self._signature()
        if signature is not None:
            with self._cache_lock:
                cached = self._index_cache
            if cached is not None and cached[0] == signature:
                return cached[1]
        try:
            if self.index_path.is_symlink() or not self.index_path.is_file():
                raise ValueError('Invalid skill index file')
            raw = json.loads(self.index_path.read_text(encoding='utf-8'))
            index = _parse_index(raw)
        except (OSError, ValueError, TypeError, UnicodeDecodeError, ValidationError, RecursionError):
            with self._cache_lock:
                self._index_cache = None
            raise _corrupt_index() from None
        if signature is not None:
            with self._cache_lock:
                self._index_cache = (signature, index)
        return index

    def write(self, index: SkillIndex, *, transaction=None) -> None:
        self._ensure_dirs()
        payload = index.model_dump(mode='json', exclude_none=False)
        with staged_json(self.index_path, payload) as publish:
            self._checkpoint('index_before_replace')
            publish()
        if transaction is not None:
            transaction.published = True
        sync_directory(self.root)
        signature = self._signature()
        with self._cache_lock:
            self._index_cache = (signature, index) if signature is not None else None

    class _Transaction:
        def __init__(self, store: 'SkillLibraryStore'):
            self.store = store
            self.index: SkillIndex | None = None
            self.published = False
            self.dirty = False

        def commit(self, index: SkillIndex) -> None:
            self.index = index
            self.dirty = True

        def __enter__(self):
            self.store._thread_lock.acquire()
            try:
                self.store._ensure_dirs()
                self.store.lock.acquire()
            except BaseException:
                self.store._thread_lock.release()
                raise
            try:
                self.index = self.store.read()
                self.store._tx_local.new_blobs = []
            except BaseException:
                self.store.lock.release()
                self.store._thread_lock.release()
                raise
            return self

        def __exit__(self, kind, value, traceback):
            created = list(getattr(self.store._tx_local, 'new_blobs', []))
            try:
                if kind is None:
                    if self.dirty:
                        self.store.write(self.index, transaction=self)
                    elif created:
                        self._cleanup(created)
                elif not self.published:
                    self._cleanup(created)
            except BaseException:
                if kind is None and self.dirty and not self.published:
                    self._cleanup(created)
                raise
            finally:
                try:
                    del self.store._tx_local.new_blobs
                except AttributeError:
                    pass
                self.store.lock.release()
                self.store._thread_lock.release()
            return False

        def _cleanup(self, shas):
            for sha in shas:
                try:
                    path = self.store.blob_path(sha)
                except ProjectError:
                    continue
                if path.exists() and not path.is_symlink():
                    try:
                        path.unlink()
                    except OSError:
                        pass

    @contextmanager
    def transaction(self):
        with self._Transaction(self) as tx:
            yield tx


    def blob_path(self, sha: str) -> Path:
        if not isinstance(sha, str) or not _DIGEST.fullmatch(sha):
            raise ProjectError('技能内容标识无效。', 409, code='skill_blob_corrupt')
        try:
            return child(self.blobs, sha)
        except ProjectError:
            raise ProjectError('技能内容路径无效。', 409, code='skill_blob_corrupt') from None

    def has_blob(self, sha: str) -> bool:
        try:
            path = self.blob_path(sha)
        except ProjectError:
            return False
        return path.is_file() and not path.is_symlink()

    def put_blob(self, data: bytes) -> str:
        self._ensure_dirs()
        sha = hashlib.sha256(data).hexdigest()
        path = self.blob_path(sha)
        if path.exists():
            existing = self.read_blob(sha)
            if existing != data:
                raise ProjectError('技能内容校验失败，已保留原内容。', 409, code='skill_blob_corrupt')
            return sha
        fd, temporary = tempfile.mkstemp(prefix='.skill-library-', suffix='.tmp', dir=self.blobs)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            self._checkpoint('blob_before_replace')
            os.replace(temporary, path)
            created = getattr(self._tx_local, 'new_blobs', None)
            if created is not None:
                created.append(sha)
            sync_directory(self.blobs)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return sha

    def read_blob(self, sha: str) -> bytes:
        path = self.blob_path(sha)
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            raise ProjectError('技能内容已丢失，请重新导入技能。', 410, code='skill_blob_missing') from None
        except OSError as error:
            if path.is_symlink():
                raise ProjectError('技能内容校验失败，请重新导入。', 409, code='skill_blob_corrupt') from None
            raise error
        try:
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ProjectError('技能内容校验失败，请重新导入。', 409, code='skill_blob_corrupt')
                data = stream.read()
        except ProjectError:
            raise
        except OSError:
            raise
        if hashlib.sha256(data).hexdigest() != sha:
            raise ProjectError('技能内容校验失败，请重新导入。', 409, code='skill_blob_corrupt')
        return data
