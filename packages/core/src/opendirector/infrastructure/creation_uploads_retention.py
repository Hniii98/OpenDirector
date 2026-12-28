"""Retention cleanup for Creation upload staging handles and lock files."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import stat
import time
from uuid import UUID

from filelock import FileLock, Timeout

from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.app_settings import creation_upload_retention_seconds
from opendirector.infrastructure.creation_files import upload_directory
from opendirector.infrastructure.creation_records import CommitIntent
from opendirector.infrastructure.directories import directory, sync_directory
from opendirector.infrastructure.local_projects import child, read_json
from opendirector.workspace_directories import is_reparse_or_link

LOCK_PREFIX = 'creation-upload-'
logger = logging.getLogger(__name__)


def _canonical_uuid(value):
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError):
        return None
    return parsed if str(parsed) == value else None


def _parse_lock_name(name):
    if not name.startswith(LOCK_PREFIX) or not name.endswith('.lock'):
        return None
    middle = name[len(LOCK_PREFIX):-len('.lock')]
    if len(middle) != 73 or middle[36] != '-':
        return None
    project_id = _canonical_uuid(middle[:36])
    handle = _canonical_uuid(middle[37:])
    if project_id is None or handle is None:
        return None
    return project_id, handle


def _lock_path(state_dir, project_id, handle):
    return child(directory(state_dir), f'{LOCK_PREFIX}{project_id}-{handle}.lock')


def _status(path):
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return None
    return info


def _mtime(path):
    info = _status(path)
    return None if info is None else info.st_mtime


def _identity(info):
    if info.st_ino:
        return info.st_dev, info.st_ino
    return info.st_dev, info.st_ctime_ns


def _pending_upload_handles(state_dir):
    protected = set()
    protected_projects = set()
    intents = state_dir / 'creation-commits'
    try:
        info = os.lstat(intents)
    except FileNotFoundError:
        return protected, protected_projects
    except OSError:
        return None
    if is_reparse_or_link(intents) or not stat.S_ISDIR(info.st_mode):
        return None
    try:
        with os.scandir(intents) as entries:
            journals = list(entries)
    except OSError:
        return None
    for entry in journals:
        if not entry.name.endswith('.json'):
            continue
        project_id = _canonical_uuid(entry.name[:-5])
        if project_id is None:
            continue
        path = Path(entry.path)
        if is_reparse_or_link(path) or not path.is_file():
            protected_projects.add(project_id)
            continue
        try:
            raw = read_json(path)
            intent = CommitIntent.model_validate(raw)
            if str(intent.record.command.projectId) != str(project_id):
                raise ValueError('Journal filename differs from its project')
        except (OSError, ValueError, TypeError, KeyError, ProjectError):
            protected_projects.add(project_id)
            continue
        stack = [raw]
        while stack:
            current = stack.pop()
            if isinstance(current, dict):
                for key, value in current.items():
                    if key == 'uploadHandle' and isinstance(value, str):
                        handle = _canonical_uuid(value)
                        if handle is not None:
                            protected.add((project_id, handle))
                    elif isinstance(value, (dict, list)):
                        stack.append(value)
            elif isinstance(current, list):
                stack.extend(item for item in current if isinstance(item, (dict, list)))
    return protected, protected_projects


def _folder_mtime(folder):
    latest = _mtime(folder)
    if latest is None:
        return None
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode):
                    continue
                if stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode):
                    latest = max(latest, info.st_mtime)
    except OSError:
        return None
    return latest


def _remove_path(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if is_reparse_or_link(path):
        try:
            path.unlink()
        except OSError:
            path.rmdir()
        return
    if stat.S_ISDIR(info.st_mode):
        with os.scandir(path) as entries:
            for entry in entries:
                _remove_path(Path(entry.path))
        path.rmdir()
    else:
        path.unlink()


def _acquire_lock(path):
    lock = FileLock(path, timeout=0, thread_local=False, preserve_lock_file=True)
    try:
        lock.acquire()
    except (Timeout, OSError):
        return None
    return lock


def _release_lock(lock):
    try:
        lock.release()
    except (OSError, RuntimeError):
        logger.warning('Creation upload lock release failed', exc_info=True)


def _unlink_lock(path):
    try:
        path.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return not os.path.lexists(path)


def _restore_lock_mtime(path, info):
    try:
        os.utime(path, (info.st_atime, info.st_mtime), follow_symlinks=False)
    except (OSError, NotImplementedError):
        pass


def _cleanup_handle(state_dir, project_id, handle, *, cutoff=None, force=False):
    try:
        lock_path = _lock_path(state_dir, project_id, handle)
        folder = upload_directory(state_dir, project_id, handle)
    except ProjectError:
        return False, False
    if is_reparse_or_link(folder):
        return False, False
    lock_stat = _status(lock_path)
    existed = lock_stat is not None
    if existed and not stat.S_ISREG(lock_stat.st_mode):
        return False, False
    if os.path.lexists(lock_path) and is_reparse_or_link(lock_path):
        return False, False
    lock = _acquire_lock(lock_path)
    if lock is None:
        return False, False
    released = False
    removed_folder = False
    removed_lock = False
    restore_mtime = False
    try:
        current_lock = _status(lock_path)
        if existed and (
                current_lock is None or not stat.S_ISREG(current_lock.st_mode)
                or _identity(current_lock) != _identity(lock_stat)):
            return False, False
        lock_modified = lock_stat.st_mtime if existed else (
            current_lock.st_mtime if current_lock is not None else None
        )
        restore_mtime = existed
        if is_reparse_or_link(folder):
            return False, False
        folder_exists = folder.is_dir()
        should_remove_folder = False
        if folder_exists:
            if force:
                should_remove_folder = True
            else:
                modified = _folder_mtime(folder)
                should_remove_folder = modified is not None and cutoff is not None and modified <= cutoff
        if should_remove_folder:
            _remove_path(folder)
            sync_directory(folder.parent)
            removed_folder = True
            folder_exists = False
        should_remove_lock = not folder_exists and (
            force or removed_folder
            or (existed and lock_modified is not None and cutoff is not None and lock_modified <= cutoff)
        )
        if should_remove_lock:
            if os.name == 'nt':
                _release_lock(lock)
                released = True
                removed_lock = _unlink_lock(lock_path)
            else:
                removed_lock = _unlink_lock(lock_path)
        if removed_lock:
            restore_mtime = False
    except (OSError, ProjectError):
        logger.warning('Creation upload staging cleanup failed for %s', project_id, exc_info=True)
    finally:
        if restore_mtime:
            _restore_lock_mtime(lock_path, lock_stat)
        if not released:
            _release_lock(lock)
    return removed_folder, removed_lock


def _prune_empty_project_dir(root, project_id):
    project_path = root / str(project_id)
    if is_reparse_or_link(project_path) or not project_path.is_dir():
        return
    try:
        next(project_path.iterdir())
    except StopIteration:
        try:
            project_path.rmdir()
        except OSError:
            pass
    except OSError:
        pass


def sweep_expired_uploads(state_dir, *, now=None):
    state_dir = Path(state_dir)
    removed_handles = removed_locks = 0
    try:
        directory(state_dir)
    except ProjectError:
        return {'handles': 0, 'locks': 0}
    cutoff = (time.time() if now is None else now) - creation_upload_retention_seconds()
    pending = _pending_upload_handles(state_dir)
    if pending is None:
        return {'handles': 0, 'locks': 0}
    protected, protected_projects = pending
    root = state_dir / 'creation-uploads'
    if not is_reparse_or_link(root) and root.is_dir():
        try:
            with os.scandir(root) as entries:
                projects = list(entries)
        except OSError:
            projects = []
        for project_entry in projects:
            project_id = _canonical_uuid(project_entry.name)
            project_path = Path(project_entry.path)
            if project_id is None or project_id in protected_projects or is_reparse_or_link(project_path) or not project_path.is_dir():
                continue
            try:
                with os.scandir(project_path) as entries:
                    handles = list(entries)
            except OSError:
                handles = []
            for handle_entry in handles:
                handle = _canonical_uuid(handle_entry.name)
                folder = Path(handle_entry.path)
                if handle is None or (project_id, handle) in protected or is_reparse_or_link(folder) or not folder.is_dir():
                    continue
                modified = _folder_mtime(folder)
                if modified is None or modified > cutoff:
                    continue
                removed_folder, removed_lock = _cleanup_handle(
                    state_dir, project_id, handle, cutoff=cutoff,
                )
                removed_handles += int(removed_folder)
                removed_locks += int(removed_lock)
            _prune_empty_project_dir(root, project_id)
    try:
        with os.scandir(state_dir) as entries:
            lock_entries = list(entries)
    except OSError:
        lock_entries = []
    for entry in lock_entries:
        parsed = _parse_lock_name(entry.name)
        if parsed is None:
            continue
        project_id, handle = parsed
        if project_id in protected_projects or (project_id, handle) in protected:
            continue
        lock_path = Path(entry.path)
        if is_reparse_or_link(lock_path) or not lock_path.is_file():
            continue
        try:
            folder = upload_directory(state_dir, project_id, handle)
        except ProjectError:
            continue
        if os.path.lexists(folder):
            continue
        modified = _mtime(lock_path)
        if modified is None or modified > cutoff:
            continue
        removed_folder, removed_lock = _cleanup_handle(
            state_dir, project_id, handle, cutoff=cutoff,
        )
        removed_locks += int(removed_lock)
        _prune_empty_project_dir(root, project_id)
    return {'handles': removed_handles, 'locks': removed_locks}


def cleanup_project_uploads(state_dir, project_id):
    state_dir = Path(state_dir)
    try:
        project_id = UUID(str(project_id))
        directory(state_dir)
    except (ProjectError, ValueError, TypeError):
        return {'handles': 0, 'locks': 0}
    root = state_dir / 'creation-uploads'
    handles = set()
    project_path = root / str(project_id)
    if not is_reparse_or_link(root) and root.is_dir() and not is_reparse_or_link(project_path) and project_path.is_dir():
        try:
            with os.scandir(project_path) as entries:
                for entry in entries:
                    handle = _canonical_uuid(entry.name)
                    folder = Path(entry.path)
                    if handle is not None and not is_reparse_or_link(folder) and folder.is_dir():
                        handles.add(handle)
        except OSError:
            pass
    try:
        with os.scandir(state_dir) as entries:
            for entry in entries:
                parsed = _parse_lock_name(entry.name)
                if parsed is None or parsed[0] != project_id:
                    continue
                lock_path = Path(entry.path)
                if not is_reparse_or_link(lock_path) and lock_path.is_file():
                    handles.add(parsed[1])
    except OSError:
        pass
    removed_handles = removed_locks = 0
    for handle in sorted(handles, key=str):
        removed_folder, removed_lock = _cleanup_handle(
            state_dir, project_id, handle, force=True,
        )
        removed_handles += int(removed_folder)
        removed_locks += int(removed_lock)
    if not is_reparse_or_link(project_path) and project_path.is_dir():
        try:
            project_path.rmdir()
        except OSError:
            pass
    return {'handles': removed_handles, 'locks': removed_locks}
