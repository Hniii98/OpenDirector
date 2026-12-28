"""Small durable orchestration journal; project facts remain in CreationProjects."""
import os
import shutil
import time
from uuid import UUID

from filelock import FileLock, Timeout
from opendirector.domain.projects import ProjectError
from opendirector.domain.timeline_errors import timeline_error, timeline_error_message
from opendirector.domain.creation.timeline_packages import TimelinePackageImportReceipt
from opendirector.infrastructure.app_settings import AppSettings
from opendirector.infrastructure.creation_projects import directory, durable_json
from opendirector.infrastructure.local_projects import child, read_json
from opendirector.workspace_directories import is_reparse_or_link


TERMINAL_STATUSES = {'applied', 'rejected'}
ARTIFACT_NAMES = ('package.zip', 'package.partial')
ACTIVITY_NAMES = ('record.json', *ARTIFACT_NAMES)
ADMISSION_LOCK_NAME = 'admission.lock'
OPERATION_LOCK_NAME = 'operation.lock'


class _OperationLock:
    def __init__(self, imports, project_id, operation_id):
        self._imports = imports
        self._project_id = project_id
        self._operation_id = operation_id
        self._operation_lock = None

    def acquire(self):
        admission = self._imports._scope_lock(self._project_id)
        admission.acquire()
        try:
            folder = self._imports._folder_unlocked(self._project_id, self._operation_id)
            lock = FileLock(child(folder, OPERATION_LOCK_NAME), timeout=0, thread_local=False)
            lock.acquire()
            self._operation_lock = lock
        finally:
            admission.release()
        return self

    def release(self):
        lock = self._operation_lock
        if lock is not None:
            self._operation_lock = None
            lock.release()

    def locked(self):
        return self._operation_lock is not None and self._operation_lock.locked()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc_info):
        self.release()


class TimelinePackageImports:
    def __init__(self, projects):
        self.projects = projects

    def root(self):
        return child(directory(self.projects.state_dir), 'timeline-package-imports')

    def _scope_dir(self, project_id, *, create):
        root = self.root()
        if is_reparse_or_link(root):
            raise ProjectError('工程存储目录不能是符号链接。', 409, code='storage_unavailable')
        name = str(UUID(str(project_id)))
        if create:
            root = directory(root)
            root.mkdir(mode=0o700, exist_ok=True)
            scope = directory(child(root, name))
            scope.mkdir(mode=0o700, exist_ok=True)
            return scope
        return root / name

    def _scope_lock(self, project_id):
        scope = self._scope_dir(project_id, create=True)
        return FileLock(child(scope, ADMISSION_LOCK_NAME), timeout=15, thread_local=False)

    def _folder_unlocked(self, project_id, operation_id):
        scope = self._scope_dir(project_id, create=True)
        folder = directory(child(scope, str(UUID(str(operation_id)))))
        folder.mkdir(mode=0o700, exist_ok=True)
        return folder

    def folder(self, project_id, operation_id):
        with self._scope_lock(project_id):
            return self._folder_unlocked(project_id, operation_id)

    def lock(self, project_id, operation_id):
        return _OperationLock(self, project_id, operation_id)

    def read(self, project_id, operation_id):
        self.projects.snapshot(project_id)
        scope = self._scope_dir(project_id, create=False)
        if is_reparse_or_link(scope) or not scope.is_dir():
            return None
        folder = scope / str(UUID(str(operation_id)))
        if is_reparse_or_link(folder) or not folder.is_dir():
            return None
        path = child(folder, 'record.json')
        try:
            return read_json(path)
        except FileNotFoundError:
            return None

    def write(self, project_id, request, receipt):
        durable_json(child(self.folder(project_id, request.operationId), 'record.json'),
                     dict(request=request.model_dump(mode='json'), receipt=receipt.model_dump(mode='json')))

    def receipt(self, project_id, operation_id):
        record = self.read(project_id, operation_id)
        if record is None:
            raise timeline_error('timeline_import_missing', 404)
        return TimelinePackageImportReceipt.model_validate(record['receipt'])

    def sweep(self, project_id=None, *, ttl_days=None, now=None):
        """Reclaim expired or terminal leftover timeline-package staging files.

        Active locks are never broken. A terminal record is kept for receipt
        replay until its retention window expires; only leftover archive bytes
        are reclaimed earlier.
        """
        ttl_days = AppSettings(self.projects.local.repository).timeline_package_import_ttl_days() if ttl_days is None else ttl_days
        if type(ttl_days) is not int or ttl_days < 1:
            raise ValueError('Timeline package import TTL must be a positive integer number of days')
        now = time.time() if now is None else float(now)
        cutoff = now - ttl_days * 86400
        summary = {'removedOperations': 0, 'removedArtifacts': 0, 'removedBytes': 0, 'skippedLocked': 0}
        root = self.root()
        if is_reparse_or_link(root) or not root.is_dir():
            return summary
        if project_id is None:
            scopes = []
            try:
                entries = list(root.iterdir())
            except OSError:
                return summary
            for entry in entries:
                if is_reparse_or_link(entry) or not entry.is_dir() or not _uuid(entry.name):
                    continue
                scopes.append(entry)
        else:
            try:
                name = str(UUID(str(project_id)))
            except (ValueError, AttributeError):
                return summary
            scopes = [root / name]
        for scope in scopes:
            if is_reparse_or_link(scope) or not scope.is_dir():
                continue
            try:
                admission = FileLock(child(scope, ADMISSION_LOCK_NAME), timeout=15, thread_local=False)
                admission.acquire()
            except Timeout:
                summary['skippedLocked'] += 1
                continue
            except (OSError, ProjectError):
                continue
            try:
                self._sweep_scope(scope, cutoff, summary)
            finally:
                admission.release()
        return summary

    def _sweep_scope(self, scope, cutoff, summary):
        try:
            entries = list(scope.iterdir())
        except OSError:
            return
        for entry in entries:
            if is_reparse_or_link(entry) or not entry.is_dir() or not _uuid(entry.name):
                continue
            self._sweep_operation(entry, cutoff, summary)

    def _sweep_operation(self, folder, cutoff, summary):
        if is_reparse_or_link(folder) or not folder.is_dir():
            return
        lock_path = folder / OPERATION_LOCK_NAME
        if is_reparse_or_link(lock_path) or lock_path.is_dir():
            return
        operation_lock = None
        if lock_path.exists():
            operation_lock = FileLock(str(lock_path), timeout=0, thread_local=False)
            try:
                operation_lock.acquire()
            except Timeout:
                summary['skippedLocked'] += 1
                return
            except OSError:
                return
        try:
            if is_reparse_or_link(folder) or not folder.is_dir():
                return
            status = self._status(folder)
            expired = self._latest_activity(folder) < cutoff
            if expired:
                freed, failed = _remove_contents(folder)
                if failed:
                    return
                if operation_lock is not None:
                    operation_lock.release()
                    operation_lock = None
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    return
                try:
                    folder.rmdir()
                except OSError:
                    return
                summary['removedOperations'] += 1
                summary['removedBytes'] += freed
            elif status in TERMINAL_STATUSES:
                self._remove_artifacts(folder, summary)
        finally:
            if operation_lock is not None:
                operation_lock.release()

    @staticmethod
    def _status(folder):
        path = folder / 'record.json'
        if is_reparse_or_link(path) or not path.is_file():
            return None
        try:
            record = read_json(path)
        except (OSError, ValueError, ProjectError):
            return None
        receipt = record.get('receipt') if isinstance(record, dict) else None
        status = receipt.get('status') if isinstance(receipt, dict) else None
        return status if status in {'registered', *TERMINAL_STATUSES} else None

    @staticmethod
    def _latest_activity(folder):
        stamps = []
        for name in ACTIVITY_NAMES:
            path = folder / name
            if is_reparse_or_link(path):
                continue
            try:
                stamps.append(path.lstat().st_mtime)
            except OSError:
                pass
        return max(stamps) if stamps else 0.0

    @staticmethod
    def _remove_artifacts(folder, summary):
        for name in ARTIFACT_NAMES:
            path = folder / name
            if is_reparse_or_link(path):
                continue
            try:
                size = path.lstat().st_size
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                continue
            summary['removedArtifacts'] += 1
            summary['removedBytes'] += size


def _uuid(value):
    try:
        UUID(str(value))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _remove_contents(folder):
    freed = 0
    failed = False
    try:
        entries = list(folder.iterdir())
    except OSError:
        return 0, True
    for entry in entries:
        if entry.name == OPERATION_LOCK_NAME:
            continue
        try:
            if is_reparse_or_link(entry) or not entry.is_dir():
                size = entry.lstat().st_size
                entry.unlink()
                freed += size
            else:
                freed += _tree_size(entry)
                shutil.rmtree(entry)
        except OSError:
            failed = True
    return freed, failed


def _tree_size(path):
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total
