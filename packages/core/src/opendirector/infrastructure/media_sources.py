"""Read-only media access for local disks and mounted shares."""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
from datetime import datetime, timezone
import errno
import ntpath
import os
from pathlib import Path
import stat as stat_module

from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.execution_files import ExecutionFileInputError, open_confined_readonly
from opendirector.ports.media_sources import SourceRoot, SourceStat

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_UNIVERSAL_NAME_INFO_LEVEL = 1
_WIN_ACCESS_ERRORS = {5, 1314}


def _is_access_denied(error: OSError) -> bool:
    if isinstance(error, PermissionError):
        return True
    if getattr(error, 'errno', None) in {errno.EACCES, errno.EPERM}:
        return True
    if os.name == 'nt' and getattr(error, 'winerror', None) in _WIN_ACCESS_ERRORS:
        return True
    return False


if os.name == 'nt':
    from opendirector.infrastructure.windows_execution_files import (
        extended_path as _extended_windows_path,
        file_identity_from_fd as windows_file_identity,
        kernel as _kernel32,
        validate_component as _validate_windows_component,
    )

    class _UniversalNameInfo(c.Structure):
        _fields_ = [('lpUniversalName', w.LPWSTR)]

    _kernel32.GetVolumePathNameW.argtypes = [w.LPCWSTR, w.LPWSTR, w.DWORD]
    _kernel32.GetVolumePathNameW.restype = w.BOOL
    _kernel32.GetVolumeNameForVolumeMountPointW.argtypes = [w.LPCWSTR, w.LPWSTR, w.DWORD]
    _kernel32.GetVolumeNameForVolumeMountPointW.restype = w.BOOL

    _mpr = c.WinDLL('mpr', use_last_error=True)
    _mpr.WNetGetUniversalNameW.argtypes = [w.LPCWSTR, w.DWORD, c.c_void_p, c.POINTER(w.DWORD)]
    _mpr.WNetGetUniversalNameW.restype = w.DWORD
else:
    def windows_file_identity(fd: int) -> tuple[int, int, int] | None:
        return None


def _long_windows_path(path: Path) -> str:
    value = os.path.abspath(path)
    return _extended_windows_path(value) if os.name == 'nt' else value


def _translate_open_error(error: BaseException) -> ProjectError:
    if isinstance(error, ExecutionFileInputError):
        return ProjectError('素材路径不是普通文件。', 409, code='storage_unavailable')
    if isinstance(error, ProjectError):
        return error
    if isinstance(error, FileNotFoundError):
        return ProjectError('素材文件缺失，元信息与历史已保留，请恢复文件。', 409, code='source_offline')
    if isinstance(error, OSError):
        if _is_access_denied(error):
            return ProjectError('操作系统拒绝读取该媒体文件，请恢复系统或共享目录读取权限后重试。', 403, code='source_access_denied')
        if getattr(error, 'winerror', None) == 1920 or getattr(error, 'errno', None) == errno.ELOOP:
            return ProjectError('拒绝通过符号链接或重解析点访问外部媒体。', 409, code='storage_unavailable')
        if getattr(error, 'winerror', None) in {123, 206}:
            return ProjectError('媒体路径包含系统不支持的片段。', 422)
        if isinstance(error, (IsADirectoryError, NotADirectoryError)) or getattr(error, 'winerror', None) == 267:
            return ProjectError('素材路径不是普通文件。', 409, code='storage_unavailable')
    return ProjectError('无法打开素材文件。', 409, code='source_offline')


def _normalize_unc_share(path: str) -> str | None:
    cleaned = path
    if cleaned.startswith('\\\\?\\UNC\\'):
        cleaned = '\\\\' + cleaned[8:]
    if not cleaned.startswith(('\\\\', '//')):
        return None
    parts = [part for part in cleaned.lstrip('\\/').replace('/', '\\').split('\\') if part]
    if len(parts) < 2:
        return None
    return f'unc://{parts[0].casefold()}/{parts[1].casefold()}'


def device_group_key(location: str) -> str:
    """Return a storage-volume or normalized-NAS-share key for D1.3 per-device serialization."""
    unc = _normalize_unc_share(location)
    if unc is not None:
        return unc
    abs_path = os.path.abspath(location)
    unc_abs = _normalize_unc_share(abs_path)
    if unc_abs is not None:
        return unc_abs
    if os.name == 'nt':
        buf_size = w.DWORD(4096)
        buf = c.create_unicode_buffer(4096)
        rc = _mpr.WNetGetUniversalNameW(abs_path, _UNIVERSAL_NAME_INFO_LEVEL, buf, c.byref(buf_size))
        if rc == 0:
            uni = c.cast(buf, c.POINTER(_UniversalNameInfo)).contents
            if uni.lpUniversalName:
                mapped_unc = _normalize_unc_share(uni.lpUniversalName)
                if mapped_unc is not None:
                    return mapped_unc
        vol_mount = c.create_unicode_buffer(1024)
        if _kernel32.GetVolumePathNameW(abs_path, vol_mount, 1024):
            vol_guid = c.create_unicode_buffer(1024)
            if _kernel32.GetVolumeNameForVolumeMountPointW(vol_mount.value, vol_guid, 1024):
                return 'vol:' + vol_guid.value.rstrip('\\').casefold()
            return 'vol:' + vol_mount.value.rstrip('\\').casefold()
        drive, _ = ntpath.splitdrive(abs_path)
        return 'vol:' + (drive or abs_path).casefold()
    try:
        return f'dev:{os.lstat(abs_path).st_dev}'
    except OSError:
        return 'path:' + abs_path


def _has_reparse_point(st: os.stat_result) -> bool:
    attrs = getattr(st, 'st_file_attributes', 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _stat_to_source_stat(st: os.stat_result, *, fd: int) -> SourceStat:
    mtime_ns = getattr(st, 'st_mtime_ns', int(st.st_mtime * 1_000_000_000))
    if os.name == 'nt':
        identity = windows_file_identity(fd)
        if identity is not None:
            token = f'win2:{identity[0]}:{identity[1]}:{st.st_size}:{mtime_ns}:{identity[2]}'
            strength = 'strong'
        else:
            token = f'stat:{st.st_size}:{mtime_ns}'
            strength = 'weak'
    else:
        if st.st_ino:
            ctime_ns = getattr(st, 'st_ctime_ns', int(st.st_ctime * 1_000_000_000))
            token = f'posix:{st.st_dev}:{st.st_ino}:{st.st_size}:{mtime_ns}:{ctime_ns}'
            strength = 'strong'
        else:
            token = f'stat:{st.st_size}:{mtime_ns}'
            strength = 'weak'
    modified = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
    return SourceStat(size=st.st_size, changeToken=token, tokenStrength=strength, modifiedAt=modified)


def _is_broad_or_invalid_root(location: str) -> bool:
    if not location or not isinstance(location, str) or '\x00' in location:
        return True
    if os.name == 'nt':
        drive, tail = ntpath.splitdrive(location)
        if not drive and not (location.startswith('\\\\') or location.startswith('//')):
            return True
        if drive and len(drive) == 2 and drive[1] == ':' and not tail.startswith(('\\', '/')):
            return True
        if location.startswith(('\\\\', '//')):
            trimmed = location.lstrip('\\/')
            parts = [p for p in trimmed.replace('/', '\\').split('\\') if p]
            if len(parts) < 2:
                return True
            return False
        normalized = os.path.abspath(location)
        d, t = ntpath.splitdrive(normalized)
        if d and t in ('', '\\', '/'):
            sys_drive = (os.environ.get('SystemDrive') or 'C:').rstrip('\\/').upper()
            return d.upper() == sys_drive
        return False
    if not os.path.isabs(location):
        return True
    return os.path.abspath(location) == '/'


class _HandleReader:
    """Read-only file-descriptor-backed RandomAccessReader."""

    def __init__(self, stream) -> None:
        self._stream = stream

    def read(self, n: int = -1) -> bytes:
        return self._stream.read(n)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._stream.seek(offset, whence)

    def tell(self) -> int:
        return self._stream.tell()

    def fileno(self) -> int:
        return self._stream.fileno()

    def stat(self) -> SourceStat:
        fd = self._stream.fileno()
        return _stat_to_source_stat(os.fstat(fd), fd=fd)

    def close(self) -> None:
        self._stream.close()

    def __enter__(self) -> _HandleReader:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool | None:
        self.close()
        return None


class LocalFsMediaSourceProvider:
    """Read-only provider for local disks and OS-mounted SMB/NFS/AFP directories."""

    id = 'local_fs'

    def _checked_root_path(self, root: SourceRoot) -> Path:
        if _is_broad_or_invalid_root(root.location):
            raise ProjectError('授权根目录无效或范围过大，不能作为媒体源根目录。', 422)
        root_str = _long_windows_path(Path(root.location)) if os.name == 'nt' else os.path.abspath(root.location)
        try:
            st = os.lstat(root_str)
        except FileNotFoundError:
            raise ProjectError('授权根目录不可访问。', 409, code='source_offline') from None
        except OSError as error:
            if _is_access_denied(error):
                raise ProjectError('操作系统拒绝访问该媒体目录，请恢复系统或共享目录读取权限后重试。', 403, code='source_access_denied') from error
            raise ProjectError('授权根目录不可访问。', 409, code='source_offline') from error
        if stat_module.S_ISLNK(st.st_mode) or (os.name == 'nt' and _has_reparse_point(st)):
            raise ProjectError('授权根目录不能是符号链接。', 409, code='storage_unavailable')
        if not stat_module.S_ISDIR(st.st_mode):
            raise ProjectError('授权根目录必须是目录。', 422)
        return Path(os.path.abspath(root.location))

    def validate_root(self, root: SourceRoot) -> None:
        self._checked_root_path(root)

    def _normalize_rel_parts(self, rel_path: str) -> list[str]:
        if not isinstance(rel_path, str) or '\x00' in rel_path:
            raise ProjectError('媒体相对路径无效。', 422)
        if os.path.isabs(rel_path) or rel_path.startswith(('/', '\\')):
            raise ProjectError('媒体路径不能是绝对路径。', 422)
        if ntpath.splitdrive(rel_path)[0]:
            raise ProjectError('媒体路径不能包含盘符。', 422)
        raw_parts = rel_path.replace('\\', '/').split('/')
        if rel_path == '':
            raise ProjectError('媒体相对路径不能为空。', 422)
        parts: list[str] = []
        for part in raw_parts:
            if part in ('', '.', '..'):
                raise ProjectError('媒体相对路径不能越出授权根目录。', 422)
            if os.name == 'nt':
                try:
                    _validate_windows_component(part)
                except OSError:
                    raise ProjectError('媒体路径包含系统不支持的片段。', 422) from None
            parts.append(part)
        return parts

    def stat(self, root: SourceRoot, rel_path: str) -> SourceStat:
        with self.open(root, rel_path) as reader:
            return reader.stat()

    def open(self, root: SourceRoot, rel_path: str) -> _HandleReader:
        root_path = self._checked_root_path(root)
        parts = tuple(self._normalize_rel_parts(rel_path))
        try:
            stream = open_confined_readonly(root_path, parts)
        except BaseException as error:
            raise _translate_open_error(error) from error
        return _HandleReader(stream)
