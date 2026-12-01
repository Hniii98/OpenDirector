"""SQLite-backed host-local binding store and read-only stream opener (§19).

Persists bindings strictly in workspace/state/linked-media.sqlite (outside all
project directories). Every external stat, probe, and open executes outside
SQLite locks with a bounded timeout so a hung mount never blocks the host.
"""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import sqlite3
import struct
from threading import Lock
from typing import BinaryIO
from uuid import UUID, uuid4

from opendirector.domain.creation.linked_draft import (
    LinkedSourceAvailability, LinkedVideoSourceInfo,
)
from opendirector.domain.projects import ProjectError
from opendirector.media.probe import probe_file

DEFAULT_EXTERNAL_IO_TIMEOUT = 10.0
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

_MIME_BY_SUFFIX = {
    '.mp4': 'video/mp4',
    '.m4v': 'video/mp4',
    '.mov': 'video/quicktime',
    '.webm': 'video/webm',
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS linked_video_sources (
    project_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    title TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    modified_at TEXT NOT NULL,
    duration_seconds REAL NOT NULL,
    width INTEGER,
    height INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, source_id)
);

CREATE INDEX IF NOT EXISTS idx_linked_video_sources_project
    ON linked_video_sources (project_id, created_at DESC);
"""


def _iso_utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _is_file_symlink_or_reparse(path: Path) -> bool:
    st = os.lstat(path)
    if path.is_symlink():
        return True
    attrs = getattr(st, 'st_file_attributes', 0)
    return bool(attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT)


def _parse_mvhd_duration(data: bytes) -> float | None:
    """Fallback header-only ISO BMFF (MP4/MOV) mvhd duration parser when ffprobe is absent."""
    idx = 0
    while True:
        pos = data.find(b'mvhd', idx)
        if pos < 4 or pos + 24 > len(data):
            return None
        version = data[pos + 4]
        if version == 0 and pos + 24 <= len(data):
            timescale, duration = struct.unpack('>II', data[pos + 16:pos + 24])
            if timescale > 0 and duration > 0:
                return duration / timescale
        elif version == 1 and pos + 36 <= len(data):
            timescale, duration = struct.unpack('>IQ', data[pos + 24:pos + 36])
            if timescale > 0 and duration > 0:
                return duration / timescale
        idx = pos + 4


def _probe_video_header(path: Path, size: int) -> tuple[str, float, int | None, int | None]:
    suffix = path.suffix.lower()
    if suffix not in _MIME_BY_SUFFIX:
        raise ProjectError('请选择受支持的视频格式（MP4、MOV、WebM）。', 422, code='invalid_input')
    if shutil.which('ffprobe'):
        facts = probe_file(path, 'video', include_container=True)
        container = facts.get('container', '')
        brand = facts.get('majorBrand', '')
        mime = (
            'video/webm' if container == 'matroska,webm'
            else 'video/quicktime' if brand == 'qt'
            else 'video/mp4' if 'mp4' in container
            else _MIME_BY_SUFFIX[suffix]
        )
        duration = facts.get('durationSeconds')
        if not duration or duration <= 0:
            raise ProjectError('无法读取视频有效时长，请更换视频文件。', 422, code='invalid_input')
        return mime, float(duration), facts.get('width'), facts.get('height')

    # Lightweight fallback for environments without ffprobe: inspect head/tail boxes only (<= 512 KiB).
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        with os.fdopen(fd, 'rb') as stream:
            head = stream.read(min(262144, size))
            duration = _parse_mvhd_duration(head)
            if duration is None and size > 262144:
                stream.seek(max(0, size - 262144))
                duration = _parse_mvhd_duration(stream.read(262144))
    except OSError as exc:
        raise ProjectError('无法读取源视频文件头。', 409, code='linked_source_offline') from exc
    if duration is None or duration <= 0:
        raise ProjectError('视频探测需要安装 ffprobe，或使用包含标准 mvhd 头部的 MP4/MOV 文件。', 409, code='storage_unavailable')
    return _MIME_BY_SUFFIX[suffix], float(duration), None, None


class SqliteLinkedSourceStore:
    """Host-local SQLite store for bound single-file video sources."""

    def __init__(self, state_dir: Path, *, io_timeout: float = DEFAULT_EXTERNAL_IO_TIMEOUT):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / 'linked-media.sqlite'
        self.io_timeout = io_timeout
        self._db_lock = Lock()
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='opendirector-linked-video')
        with self._connect() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _connect(self):
        with self._db_lock:
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('PRAGMA busy_timeout=10000')
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _run_io(self, fn, *, cleanup_late=None):
        future = self._executor.submit(fn)
        try:
            return future.result(timeout=self.io_timeout)
        except FutureTimeoutError:
            if cleanup_late is not None:
                def _close_late(done):
                    if not done.cancelled() and done.exception() is None:
                        try:
                            cleanup_late(done.result())
                        except Exception:
                            pass
                future.add_done_callback(_close_late)
            raise ProjectError(
                '读取外部视频超时，请检查挂载盘或网络连接。',
                409,
                code='linked_source_offline',
            ) from None

    @staticmethod
    def _row_to_info(row: sqlite3.Row) -> LinkedVideoSourceInfo:
        return LinkedVideoSourceInfo(
            sourceId=UUID(row['source_id']),
            projectId=UUID(row['project_id']),
            title=row['title'],
            mimeType=row['mime_type'],
            size=row['size'],
            modifiedAt=row['modified_at'],
            durationSeconds=row['duration_seconds'],
            width=row['width'],
            height=row['height'],
        )

    def _get_row(self, project_id: UUID, source_id: UUID) -> sqlite3.Row | None:
        with self._connect() as db:
            return db.execute(
                'SELECT * FROM linked_video_sources WHERE project_id = ? AND source_id = ?',
                (str(project_id), str(source_id)),
            ).fetchone()

    def bind_video(self, project_id: UUID, file_path: str) -> LinkedVideoSourceInfo:
        if not isinstance(file_path, str) or not file_path.strip() or '\x00' in file_path:
            raise ProjectError('无效的视频文件路径。', 400, code='invalid_input')
        path = Path(file_path)
        if not path.is_absolute():
            raise ProjectError('绑定视频必须使用本机绝对路径。', 400, code='invalid_input')

        def _inspect():
            try:
                if _is_file_symlink_or_reparse(path):
                    raise ProjectError('不支持直接绑定符号链接文件，请选择原始视频文件。', 400, code='invalid_input')
                fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
                try:
                    st = os.fstat(fd)
                finally:
                    os.close(fd)
            except FileNotFoundError:
                raise ProjectError('所选视频文件不存在或挂载盘已断开。', 409, code='linked_source_offline') from None
            except PermissionError:
                raise ProjectError('没有读取所选视频文件的权限。', 403, code='linked_source_offline') from None
            except OSError as exc:
                raise ProjectError('无法访问所选视频文件，请检查挂载盘状态。', 409, code='linked_source_offline') from exc
            if st.st_size <= 0:
                raise ProjectError('所选视频文件为空。', 422, code='invalid_input')
            mime, duration, width, height = _probe_video_header(path, st.st_size)
            return st.st_size, st.st_mtime_ns, _iso_utc(st.st_mtime), mime, duration, width, height

        size, mtime_ns, modified_at, mime, duration, width, height = self._run_io(_inspect)
        source_id = uuid4()
        title = (path.name or 'video.mp4')[:255]
        created_at = _utc_now()

        with self._connect() as db:
            db.execute(
                """
                INSERT INTO linked_video_sources (
                    project_id, source_id, file_path, title, mime_type,
                    size, mtime_ns, modified_at, duration_seconds, width, height, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(project_id), str(source_id), str(path), title, mime,
                    size, mtime_ns, modified_at, duration, width, height, created_at,
                ),
            )

        return LinkedVideoSourceInfo(
            sourceId=source_id,
            projectId=UUID(str(project_id)),
            title=title,
            mimeType=mime,
            size=size,
            modifiedAt=modified_at,
            durationSeconds=duration,
            width=width,
            height=height,
        )

    def latest_for_project(self, project_id: UUID) -> LinkedVideoSourceInfo | None:
        with self._connect() as db:
            row = db.execute(
                'SELECT * FROM linked_video_sources WHERE project_id = ? ORDER BY created_at DESC LIMIT 1',
                (str(project_id),),
            ).fetchone()
            return self._row_to_info(row) if row is not None else None

    def get_source(self, project_id: UUID, source_id: UUID) -> LinkedVideoSourceInfo | None:
        row = self._get_row(project_id, source_id)
        return self._row_to_info(row) if row is not None else None

    def inspect_availability(
        self, project_id: UUID, source_id: UUID,
    ) -> tuple[LinkedVideoSourceInfo | None, LinkedSourceAvailability, str | None, str | None]:
        row = self._get_row(project_id, source_id)
        if row is None:
            return (
                None,
                'unbound',
                'linked_source_unbound',
                '当前机器没有该外部视频的绑定授权，已保留片段与剪点记录。',
            )
        info = self._row_to_info(row)
        target = Path(row['file_path'])
        expected_size = int(row['size'])
        expected_mtime_ns = int(row['mtime_ns'])

        def _stat():
            if _is_file_symlink_or_reparse(target):
                return 'offline', 'linked_source_offline', '源视频路径已变为符号链接，已暂停读取并保留剪点。'
            fd = os.open(target, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            try:
                st = os.fstat(fd)
            finally:
                os.close(fd)
            if st.st_size != expected_size or st.st_mtime_ns != expected_mtime_ns:
                return 'modified', 'linked_source_modified', '检测到源视频文件大小或修改时间发生变化，已暂停读取并保留剪点。'
            return 'online', None, None

        try:
            status, code, reason = self._run_io(_stat)
            return info, status, code, reason
        except ProjectError as exc:
            return info, 'offline', exc.code, str(exc)
        except (FileNotFoundError, PermissionError, OSError):
            return (
                info,
                'offline',
                'linked_source_offline',
                '源视频当前不可用（挂载盘已断开、文件已移走或无读取权限），已保留片段与剪点。',
            )

    def open_stream(self, project_id: UUID, source_id: UUID) -> tuple[BinaryIO, LinkedVideoSourceInfo]:
        row = self._get_row(project_id, source_id)
        if row is None:
            raise ProjectError('当前机器未绑定该外部视频源。', 409, code='linked_source_unbound')
        info = self._row_to_info(row)
        target = Path(row['file_path'])
        expected_size = int(row['size'])
        expected_mtime_ns = int(row['mtime_ns'])

        def _open():
            try:
                if _is_file_symlink_or_reparse(target):
                    raise ProjectError('源视频路径异常，已拒绝打开。', 409, code='linked_source_offline')
                fd = os.open(target, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
                stream = os.fdopen(fd, 'rb')
                try:
                    st = os.fstat(stream.fileno())
                    if st.st_size != expected_size or st.st_mtime_ns != expected_mtime_ns:
                        raise ProjectError(
                            '检测到源视频文件大小或修改时间发生变化，已阻止返回不一致的媒体字节。',
                            409,
                            code='linked_source_modified',
                        )
                    return stream
                except BaseException:
                    stream.close()
                    raise
            except ProjectError:
                raise
            except (FileNotFoundError, PermissionError, OSError) as exc:
                raise ProjectError(
                    '源视频当前不可用（挂载盘已断开、文件已移走或无读取权限），已保留片段与剪点。',
                    409,
                    code='linked_source_offline',
                ) from exc

        stream = self._run_io(_open, cleanup_late=lambda handle: handle.close())
        return stream, info
