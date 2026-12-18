"""Read-only MediaSourceProvider contracts and isolated per-root execution guard."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import threading
import time
from typing import Literal, Protocol, TypeVar

from pydantic import Field

from opendirector.domain.creation.base import Contract
from opendirector.domain.projects import ProjectError

T = TypeVar('T')


class SourceStat(Contract):
    """Lightweight stat metadata returned without reading file bytes."""

    size: int = Field(strict=True, ge=0, description='Source object size in bytes.')
    changeToken: str = Field(description='Opaque platform or provider change signature.')
    tokenStrength: Literal['strong', 'weak'] = Field(
        default='strong',
        description='Whether changeToken includes kernel/filesystem change identity beyond size and mtime.',
    )
    modifiedAt: datetime | None = Field(
        default=None,
        description='Last modification timestamp when reported by the source.',
    )


class SourceRoot(Contract):
    """Host-local location bound to a media source provider."""

    rootId: str = Field(description='Stable host-local root identifier.')
    providerId: str = Field(description='Target MediaSourceProvider identifier.')
    displayName: str = Field(description='Human-readable root display label.')
    location: str = Field(description='Provider-specific root location such as a directory path.')


class RandomAccessReader(Protocol):
    """Read-only seekable byte stream opened against a media source."""

    def read(self, n: int = -1) -> bytes: ...

    def seek(self, offset: int, whence: int = 0) -> int: ...

    def tell(self) -> int: ...

    def stat(self) -> SourceStat: ...

    def close(self) -> None: ...

    def __enter__(self) -> RandomAccessReader: ...

    def __exit__(self, exc_type, exc, tb) -> bool | None: ...


class MediaSourceProvider(Protocol):
    """Strictly read-only port for reading media bytes and metadata from a source."""

    id: str

    def validate_root(self, root: SourceRoot) -> None: ...

    def stat(self, root: SourceRoot, rel_path: str) -> SourceStat: ...

    def open(self, root: SourceRoot, rel_path: str) -> RandomAccessReader: ...


class _RootWorker:
    """Reusable daemon worker bound to one root semaphore slot; detaches cleanly if blocked."""

    def __init__(self, root_id: str) -> None:
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._task: Callable[[], None] | None = None
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f'media-source-{root_id}',
            daemon=True,
        )
        self._thread.start()

    def submit(self, task: Callable[[], None]) -> None:
        with self._lock:
            self._task = task
        self._event.set()

    def _run_loop(self) -> None:
        while True:
            self._event.wait()
            with self._lock:
                self._event.clear()
                task = self._task
                self._task = None
            if task is not None:
                task()


class _RootState:
    def __init__(self, max_concurrency: int) -> None:
        self.lock = threading.Lock()
        self.max_concurrency = max_concurrency
        self.semaphore = threading.BoundedSemaphore(max_concurrency)
        self.idle_workers: list[_RootWorker] = []
        self.in_flight = 0
        self.consecutive_failures = 0
        self.open_until: float | None = None
        self.half_open_probe = False


def _is_root_availability_error(error: BaseException) -> bool:
    if isinstance(error, TimeoutError):
        return True
    if isinstance(error, PermissionError):
        return False
    if isinstance(error, OSError):
        return not isinstance(error, FileNotFoundError)
    if isinstance(error, ProjectError):
        return error.status == 503 or error.code == 'storage_unavailable'
    return False


class _GuardedReader:
    """RandomAccessReader wrapper routing read/seek/stat/close through MediaSourceGuard."""

    def __init__(self, guard: MediaSourceGuard, root: SourceRoot, reader: RandomAccessReader) -> None:
        self._guard = guard
        self._root = root
        self._reader = reader
        self._handle_lock = threading.Lock()
        self._busy = False
        self._poisoned = False
        self._closed = False
        self._raw_closed = False

    def _run_op(self, fn: Callable[[], T]) -> T:
        with self._handle_lock:
            if self._closed:
                raise ValueError('I/O operation on closed file.')
            if self._busy or self._poisoned:
                raise ProjectError(
                    '外部存储读取超时或当前句柄正忙，已阻止并发操作。',
                    503,
                    code='storage_unavailable',
                )
            self._busy = True

        def wrapped() -> T:
            try:
                return fn()
            finally:
                close_now = False
                with self._handle_lock:
                    self._busy = False
                    if self._closed and not self._raw_closed:
                        self._raw_closed = True
                        close_now = True
                if close_now:
                    try:
                        self._reader.close()
                    except Exception:
                        pass

        try:
            return self._guard._call(self._root, wrapped)
        except BaseException:
            with self._handle_lock:
                if self._busy:
                    self._poisoned = True
            raise

    def read(self, n: int = -1) -> bytes:
        return self._run_op(lambda: self._reader.read(n))

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._run_op(lambda: self._reader.seek(offset, whence))

    def tell(self) -> int:
        return self._run_op(lambda: self._reader.tell())

    def stat(self) -> SourceStat:
        return self._run_op(lambda: self._reader.stat())

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def close(self) -> None:
        close_now = False
        with self._handle_lock:
            if self._closed:
                return
            self._closed = True
            if not self._busy and not self._raw_closed:
                self._raw_closed = True
                close_now = True
        if close_now:
            done = threading.Event()

            def _close_raw() -> None:
                try:
                    self._reader.close()
                except Exception:
                    pass
                finally:
                    done.set()

            threading.Thread(
                target=_close_raw,
                name=f'media-close-{self._root.rootId}',
                daemon=True,
            ).start()
            done.wait(timeout=min(self._guard.timeout_seconds, 1.0))

    def __enter__(self) -> _GuardedReader:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool | None:
        self.close()
        return None


class MediaSourceGuard:
    """Wraps a MediaSourceProvider with per-root concurrency, timeout, and circuit breaking."""

    def __init__(
        self,
        provider: MediaSourceProvider,
        *,
        max_concurrency_per_root: int = 4,
        timeout_seconds: float = 10.0,
        failure_threshold: int = 3,
        cooldown_seconds: float = 15.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if max_concurrency_per_root < 1:
            raise ValueError('max_concurrency_per_root must be >= 1')
        if timeout_seconds <= 0:
            raise ValueError('timeout_seconds must be > 0')
        if failure_threshold < 1:
            raise ValueError('failure_threshold must be >= 1')
        if cooldown_seconds < 0:
            raise ValueError('cooldown_seconds must be >= 0')
        self.provider = provider
        self.id = provider.id
        self.max_concurrency_per_root = max_concurrency_per_root
        self.timeout_seconds = timeout_seconds
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock or time.monotonic
        self._roots_lock = threading.Lock()
        self._roots: dict[str, _RootState] = {}

    def _state(self, root_id: str) -> _RootState:
        with self._roots_lock:
            state = self._roots.get(root_id)
            if state is None:
                state = _RootState(self.max_concurrency_per_root)
                self._roots[root_id] = state
            return state

    def active_slots(self, root_id: str) -> int:
        state = self._state(root_id)
        with state.lock:
            return state.in_flight

    def circuit_state(self, root_id: str) -> Literal['closed', 'open', 'half_open']:
        state = self._state(root_id)
        with state.lock:
            if state.open_until is None:
                return 'closed'
            if self._clock() < state.open_until:
                return 'open'
            return 'half_open'

    def _acquire_circuit(self, state: _RootState) -> bool:
        with state.lock:
            if state.open_until is None:
                return False
            if self._clock() < state.open_until:
                raise ProjectError(
                    '外部存储暂时不可用，请稍后重试。',
                    503,
                    code='storage_unavailable',
                )
            if state.half_open_probe:
                raise ProjectError(
                    '外部存储正在恢复探测，请稍后重试。',
                    503,
                    code='storage_unavailable',
                )
            state.half_open_probe = True
            return True

    def _record_success(self, state: _RootState, *, is_probe: bool) -> None:
        with state.lock:
            state.consecutive_failures = 0
            state.open_until = None
            if is_probe:
                state.half_open_probe = False

    def _record_failure(self, state: _RootState, *, is_probe: bool) -> None:
        with state.lock:
            if is_probe:
                state.half_open_probe = False
                state.consecutive_failures = self.failure_threshold
                state.open_until = self._clock() + self.cooldown_seconds
                return
            state.consecutive_failures += 1
            if state.consecutive_failures >= self.failure_threshold:
                state.open_until = self._clock() + self.cooldown_seconds

    def _release_probe(self, state: _RootState, *, is_probe: bool) -> None:
        if not is_probe:
            return
        with state.lock:
            state.half_open_probe = False

    def _call(
        self,
        root: SourceRoot,
        operation: Callable[[], T],
        *,
        on_late_result: Callable[[T], None] | None = None,
    ) -> T:
        state = self._state(root.rootId)
        is_probe = self._acquire_circuit(state)
        acquired = state.semaphore.acquire(timeout=self.timeout_seconds)
        if not acquired:
            self._record_failure(state, is_probe=is_probe)
            raise ProjectError(
                '外部存储并发已满且响应超时，已阻止阻塞当前操作。',
                503,
                code='storage_unavailable',
            )

        worker = None
        with state.lock:
            state.in_flight += 1
            if state.idle_workers:
                worker = state.idle_workers.pop()
        if worker is None:
            worker = _RootWorker(root.rootId)

        done = threading.Event()
        handoff_lock = threading.Lock()
        caller_left = False
        result_box: list[T] = []
        error_box: list[BaseException] = []

        def run() -> None:
            late_value = None
            has_late_value = False
            try:
                value = operation()
                with handoff_lock:
                    if caller_left:
                        late_value = value
                        has_late_value = True
                    else:
                        result_box.append(value)
            except BaseException as error:  # pragma: no branch - propagated via error_box
                with handoff_lock:
                    if not caller_left:
                        error_box.append(error)
            finally:
                if has_late_value and on_late_result is not None:
                    try:
                        on_late_result(late_value)
                    except Exception:
                        pass
                with state.lock:
                    state.in_flight -= 1
                    if len(state.idle_workers) < state.max_concurrency:
                        state.idle_workers.append(worker)
                state.semaphore.release()
                done.set()

        worker.submit(run)

        if not done.wait(timeout=self.timeout_seconds):
            timed_out = False
            with handoff_lock:
                if not result_box and not error_box:
                    caller_left = True
                    timed_out = True
            if timed_out:
                self._record_failure(state, is_probe=is_probe)
                raise ProjectError(
                    '外部存储响应超时，已阻止阻塞当前操作。',
                    503,
                    code='storage_unavailable',
                )
            done.wait()

        if error_box:
            error = error_box[0]
            if _is_root_availability_error(error):
                self._record_failure(state, is_probe=is_probe)
            else:
                self._release_probe(state, is_probe=is_probe)
            raise error

        self._record_success(state, is_probe=is_probe)
        return result_box[0]

    def validate_root(self, root: SourceRoot) -> None:
        self._call(root, lambda: self.provider.validate_root(root))

    def stat(self, root: SourceRoot, rel_path: str) -> SourceStat:
        return self._call(root, lambda: self.provider.stat(root, rel_path))

    def open(self, root: SourceRoot, rel_path: str) -> RandomAccessReader:
        raw = self._call(
            root,
            lambda: self.provider.open(root, rel_path),
            on_late_result=lambda reader: reader.close(),
        )
        return _GuardedReader(self, root, raw)
