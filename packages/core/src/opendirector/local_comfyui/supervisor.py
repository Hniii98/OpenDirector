"""Process lifecycle for the managed ComfyUI server (loopback only)."""
from __future__ import annotations

import hashlib
import json
import logging
import ntpath
import os
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from subprocess import list2cmdline

import httpx
from filelock import Timeout

from opendirector import local_hardware
from opendirector.local_model_paths import huggingface_paths
from opendirector.local_comfyui.errors import ComfyUIError
from opendirector.local_comfyui.installer import ComfyUIInstaller, Layout

logger = logging.getLogger(__name__)
DEFAULT_START_TIMEOUT = 240.0
_shutdown_deadline: ContextVar[float | None] = ContextVar('comfyui_shutdown_deadline', default=None)
VramArgs = Sequence[str] | Callable[[], Sequence[str]]

_AUTH_NODE = '''"""Loopback token gate for the managed OpenDirector runtime."""
import os

from aiohttp import web
from server import PromptServer

TOKEN = os.environ.get("OPENDIRECTOR_H3_TOKEN", "")
PROTECTED = ("/prompt", "/queue", "/history", "/view", "/upload", "/interrupt", "/api/")


@web.middleware
async def require_open_director_token(request, handler):
    if TOKEN and request.path.startswith(PROTECTED):
        if request.headers.get("X-OpenDirector-Token") != TOKEN:
            return web.json_response({"error": "unauthorized"}, status=401)
    return await handler(request)


_prompt_server = getattr(PromptServer, "instance", None)
if _prompt_server is not None:
    _prompt_server.app.middlewares.append(require_open_director_token)
'''


def _port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(('127.0.0.1', port))
            return True
        except OSError:
            return False


def _decode_output(data) -> str:
    if data is None:
        return ''
    if isinstance(data, str):
        return data
    for encoding in ('utf-8', 'mbcs', 'latin-1'):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode('utf-8', 'replace')


def _remaining(seconds: float) -> float:
    deadline = _shutdown_deadline.get()
    if deadline is None:
        return seconds
    return max(0, min(seconds, deadline - time.monotonic()))


def _command_output(args: list[str], timeout: float = 15.0, env: dict | None = None) -> str:
    """Read diagnostic command output as bytes; console codepages vary."""
    try:
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   stdin=subprocess.DEVNULL, env=env)
    except OSError:
        return ''
    try:
        data, _ = process.communicate(timeout=_remaining(timeout))
    except subprocess.TimeoutExpired:
        process.kill()
        with suppress(subprocess.TimeoutExpired):
            process.communicate(timeout=_remaining(1))
        return ''
    except (OSError, subprocess.SubprocessError):
        return ''
    return _decode_output(data)


def _pid_on_port(port: int) -> int:
    output = _command_output(['netstat', '-ano', '-p', 'tcp'])
    suffix = f':{port}'
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(suffix) and parts[3].upper() == 'LISTENING':
            try:
                return int(parts[4])
            except ValueError:
                return 0
    return 0


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == 'nt':
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return ctypes.get_last_error() == 5
            try:
                code = wintypes.DWORD()
                return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259)
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, AttributeError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate(pid: int) -> None:
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_remaining(5))
        else:
            os.kill(pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass


def _guard_child(process: subprocess.Popen):
    """Kill the runtime with its parent on Windows, even without a clean exit."""
    if os.name != 'nt':
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                     wintypes.LPVOID, wintypes.DWORD]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

        class IoCounters(ctypes.Structure):
            _fields_ = [('ReadOperationCount', ctypes.c_ulonglong),
                        ('WriteOperationCount', ctypes.c_ulonglong),
                        ('OtherOperationCount', ctypes.c_ulonglong),
                        ('ReadTransferCount', ctypes.c_ulonglong),
                        ('WriteTransferCount', ctypes.c_ulonglong),
                        ('OtherTransferCount', ctypes.c_ulonglong)]

        class BasicLimits(ctypes.Structure):
            _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64),
                        ('PerJobUserTimeLimit', ctypes.c_int64),
                        ('LimitFlags', wintypes.DWORD),
                        ('MinimumWorkingSetSize', ctypes.c_size_t),
                        ('MaximumWorkingSetSize', ctypes.c_size_t),
                        ('ActiveProcessLimit', wintypes.DWORD),
                        ('Affinity', ctypes.c_size_t),
                        ('PriorityClass', wintypes.DWORD),
                        ('SchedulingClass', wintypes.DWORD)]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [('BasicLimitInformation', BasicLimits),
                        ('IoInfo', IoCounters),
                        ('ProcessMemoryLimit', ctypes.c_size_t),
                        ('JobMemoryLimit', ctypes.c_size_t),
                        ('PeakProcessMemoryUsed', ctypes.c_size_t),
                        ('PeakJobMemoryUsed', ctypes.c_size_t)]

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = 0x2000
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(job)
            return None
        if not kernel32.AssignProcessToJobObject(job, int(process._handle)):
            kernel32.CloseHandle(job)
            return None
        return job
    except (OSError, AttributeError):
        return None


def _close_job(job) -> None:
    if job:
        import _winapi
        _winapi.CloseHandle(job)


def low_memory_args() -> list[str]:
    """Pinned memory and async offload need more RAM than a 32 GB laptop has."""
    ram = local_hardware.host().memory_bytes
    if ram and ram < 48 * 1024 ** 3:
        return ['--cache-none', '--disable-async-offload', '--disable-pinned-memory']
    return []


@dataclass
class Running:
    pid: int
    port: int
    started_at: int
    token: str = ''


class Supervisor:
    def __init__(self, installer: ComfyUIInstaller, *, vram_headroom_gb: float = 0.8, fast_disk: bool = True,
                 port: int, extra_args_env: str | None = None):
        self.installer = installer
        self.layout: Layout = installer.layout
        self.vram_headroom_gb = vram_headroom_gb
        self.fast_disk = fast_disk
        self.extra_args_env = extra_args_env
        self.port = port
        self._process: subprocess.Popen | None = None
        self._job = None
        self._lifecycle = threading.RLock()
        self._generation = 0
        self._shutdown_complete = False
        self._owned_record: dict[str, object] | None = None
        self._terminated_pids: set[int] = set()

    @property
    def log_path(self) -> Path:
        return self.layout.logs / 'comfyui.log'

    def _owned_state_path(self) -> Path:
        key = hashlib.sha256(
            f'{self.layout.root.resolve()}\0{(self.layout.source / "main.py").resolve()}'.encode('utf-8')
        ).hexdigest()[:12]
        return self.layout.runtime / f'.runtime-{key}.json'

    @staticmethod
    def _read_record(path: Path) -> dict[str, object] | None:
        try:
            value = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def _custom_probe(self) -> bool:
        return (
            getattr(self.healthy, '__func__', None) is not _DEFAULT_HEALTHY
            or getattr(self._ours, '__func__', None) is not _DEFAULT_OURS
        )

    def _probe_port(self, port: int, probed: dict[int, tuple[bool, bool]] | None = None,
                    argvs: dict[int, list[str] | None] | None = None) -> tuple[bool, bool]:
        if probed is not None and port in probed:
            return probed[port]
        if not self._custom_probe():
            args = self._system_argv(port)
            if argvs is not None:
                argvs[port] = args
            result = (args is not None, bool(args) and self._ours_argv(args))
        else:
            is_healthy = self.healthy(port)
            result = (is_healthy, self._ours(port) if is_healthy else False)
        if probed is not None:
            probed[port] = result
        return result

    def _classify_record(self, value: object, *,
                         probed: dict[int, tuple[bool, bool]] | None = None,
                         argvs: dict[int, list[str] | None] | None = None) -> tuple[str, Running | None]:
        if not isinstance(value, dict):
            return ('stale', None)
        try:
            running = Running(
                int(value['pid']), int(value['port']),
                int(value.get('startedAt') or 0), str(value.get('token') or ''),
            )
        except (TypeError, ValueError, KeyError):
            return ('stale', None)
        entry = value.get('entry')
        has_entry = isinstance(entry, str) and bool(entry)
        if has_entry:
            try:
                if Path(entry).resolve() != (self.layout.source / 'main.py').resolve():
                    return ('foreign', running)
            except OSError:
                return ('foreign', running)
        models = value.get('models')
        if isinstance(models, str) and models:
            try:
                if Path(models).resolve() != self.layout.models.resolve():
                    return ('stale' if has_entry else 'foreign', running)
            except OSError:
                return ('stale' if has_entry else 'foreign', running)
        is_healthy, is_ours = self._probe_port(running.port, probed, argvs)
        if is_healthy:
            return ('owned', running) if is_ours else ('foreign', running)
        if not has_entry:
            listener_pid = _pid_on_port(running.port)
            live_pid = listener_pid if listener_pid > 0 else (
                running.pid if running.pid > 0 and _pid_exists(running.pid) else 0
            )
            if live_pid > 0 and live_pid not in self._terminated_pids:
                owned = self.runtime_pids()
                if owned is None or live_pid not in owned:
                    return ('foreign', running)
        return ('stale', running)

    def running(self) -> Running | None:
        with self._lifecycle:
            generation = self._generation
        try:
            probed: dict[int, tuple[bool, bool]] = {}
            for record in (
                self._read_record(self.layout.runtime_state),
                self._read_record(self._owned_state_path()),
                self._owned_record,
            ):
                if record is None:
                    continue
                state, running = self._classify_record(record, probed=probed)
                if state == 'owned' and running is not None:
                    owner = _pid_on_port(running.port)
                    changed = owner > 0 and owner != running.pid
                    if changed:
                        running = Running(owner, running.port, running.started_at, running.token)
                    return self._observed(running, generation, save=changed)
            is_healthy, is_ours = self._probe_port(self.port, probed)
            if not is_healthy or not is_ours:
                return None
            pid = _pid_on_port(self.port)
            return self._observed(Running(pid, self.port, 0), generation, save=True)
        except Exception:
            logger.exception('failed to inspect the local ComfyUI runtime')
            return None

    def _write_auth_node(self) -> None:
        folder = self.layout.source / 'custom_nodes'
        path = folder / 'opendirector_auth.py'
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if not path.is_file() or path.read_text(encoding='utf-8') != _AUTH_NODE:
                temporary = path.with_suffix(f'.{secrets.token_hex(8)}.tmp')
                temporary.write_text(_AUTH_NODE, encoding='utf-8')
                temporary.replace(path)
        except OSError as error:
            raise ComfyUIError('local_h3_start', detail=str(error)) from error

    def _write_state(self, running: Running) -> None:
        record: dict[str, object] = {
            'pid': running.pid,
            'port': running.port,
            'startedAt': running.started_at,
            'token': running.token,
            'models': str(self.layout.models),
            'entry': str((self.layout.source / 'main.py').resolve()),
        }
        payload = json.dumps(record)
        self._owned_record = record
        if self.layout.runtime.is_dir():
            with suppress(OSError):
                self._owned_state_path().write_text(payload, encoding='utf-8')
        existing = self._read_record(self.layout.runtime_state)
        if existing is not None and self._classify_record(existing)[0] == 'foreign':
            return
        self.layout.runtime_state.write_text(payload, encoding='utf-8')

    def _observed(self, running: Running, generation: int, *, save: bool) -> Running | None:
        with self._lifecycle:
            if generation != self._generation:
                return None
            if save and self._process is not None and self._process.poll() is None:
                if not running.token or running.pid == self._process.pid:
                    return None
            if save and not self.installer.cancel.is_set():
                with suppress(OSError):
                    self._write_state(running)
            return running

    def _require_open(self, generation: int | None = None) -> None:
        if self.installer.cancel.is_set() or (generation is not None and generation != self._generation):
            raise ComfyUIError('local_h3_start', detail=self.log_tail())

    @contextmanager
    def while_open(self, generation: int | None = None) -> Iterator[None]:
        with self._lifecycle:
            self._require_open(generation)
            yield

    def _system_argv(self, port: int, timeout: float = 2.0) -> list[str] | None:
        try:
            response = httpx.get(f'http://127.0.0.1:{port}/system_stats', timeout=_remaining(timeout))
            if response.status_code != 200:
                return None
            value = response.json()
            system = value.get('system') if isinstance(value, dict) else None
            if not isinstance(system, dict):
                return None
            argv = system.get('argv')
            return [str(item) for item in argv] if isinstance(argv, list) else []
        except (httpx.HTTPError, ValueError, AttributeError, TypeError):
            return None

    def _args_use_root(self, args: list[str]) -> bool:
        raw_root = Path(os.path.abspath(self.layout.root))
        resolved_root = self.layout.root.resolve()
        for item in args:
            if item.startswith('-'):
                if '=' not in item:
                    continue
                candidate = item.split('=', 1)[1]
            else:
                candidate = item
            if not candidate or not os.path.isabs(candidate):
                continue
            with suppress(OSError, ValueError):
                if Path(os.path.abspath(candidate)).is_relative_to(raw_root):
                    return True
            with suppress(OSError, ValueError):
                if Path(candidate).resolve().is_relative_to(resolved_root):
                    return True
        return False

    def _listener_uses_root(self, port: int) -> bool:
        args = self._system_argv(port)
        return bool(args) and self._args_use_root(args)

    def _ours_argv(self, args: list[str]) -> bool:
        try:
            if not args or Path(args[0]).resolve() != (self.layout.source / 'main.py').resolve():
                return False
            if '--models-directory' not in args:
                return False
            index = args.index('--models-directory') + 1
            if index >= len(args) or Path(args[index]) != self.layout.models:
                return False
            if self.layout.shared:
                if '--user-directory' not in args:
                    return False
                index = args.index('--user-directory') + 1
                if index >= len(args) or Path(args[index]) != self.layout.user:
                    return False
            return self._args_use_root(args) and 'comfyui' in ' '.join(args).lower()
        except (ValueError, AttributeError, TypeError, OSError):
            return False

    def _ours(self, port: int) -> bool:
        """Only adopt a listener whose ComfyUI argv points at this deployment root."""
        args = self._system_argv(port)
        return bool(args) and self._ours_argv(args)

    def healthy(self, port: int, timeout: float = 2.0) -> bool:
        return self._system_argv(port, timeout) is not None

    def start(self, *, timeout: float = DEFAULT_START_TIMEOUT, cuda_uuid: str | None = None,
              vram_args: VramArgs = ()) -> Running:
        with self.while_open():
            generation = self._generation
        if not self.installer.platform_ok:
            raise ComfyUIError('local_h3_platform')
        if self.layout.shared and not self.layout.runtime.is_dir():
            raise ComfyUIError('local_h3_not_installed')
        if not self.layout.shared and not self.installer.status().installed:
            raise ComfyUIError('local_h3_not_installed')
        self.layout.runtime.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.installer.runtime_lock(timeout):
                self._require_open(generation)
                return self._start(timeout, cuda_uuid, vram_args, generation)
        except Timeout:
            self._require_open(generation)
            raise ComfyUIError('local_model_busy') from None

    def _start(self, timeout: float, cuda_uuid: str | None, vram_args: VramArgs, generation: int) -> Running:
        if not self.installer.status().installed:
            raise ComfyUIError('local_h3_not_installed')
        current = self.running()
        if current and self.healthy(current.port):
            with self.while_open(generation):
                return current
        self.layout.ensure()
        token = secrets.token_urlsafe(32)
        self._write_auth_node()
        port = self.port
        if not _port_available(port):
            is_healthy, is_ours = self._probe_port(port)
            if is_healthy and is_ours:
                pid = _pid_on_port(port)
                adopted = Running(pid, port, 0)
                with self.while_open(generation):
                    with suppress(OSError):
                        self._write_state(adopted)
                    return adopted
            for candidate in range(port + 1, port + 31):
                if _port_available(candidate):
                    port = candidate
                    self.port = candidate
                    break
            else:
                raise ComfyUIError('local_h3_start', detail=f'no free port near {self.port}')
        args = [
            str(self.layout.python), '-s', str(self.layout.source / 'main.py'),
            '--listen', '127.0.0.1', '--port', str(port), '--disable-auto-launch',
            '--models-directory', str(self.layout.models),
            '--output-directory', str(self.layout.outputs),
            '--input-directory', str(self.layout.inputs),
            '--temp-directory', str(self.layout.temp),
            '--user-directory', str(self.layout.user),
            '--vram-headroom', str(self.vram_headroom_gb),
        ]
        extra = self.layout.extra_model_paths(self.installer.all_files)
        if extra:
            args.extend(['--extra-model-paths-config', str(extra)])
        if self.fast_disk:
            args.append('--fast-disk')
        args.extend(low_memory_args())
        args.extend(vram_args() if callable(vram_args) else vram_args)
        if self.extra_args_env:
            args.extend(os.environ.get(self.extra_args_env, '').split())
        environment = {key: value for key, value in os.environ.items()
                       if key not in {'PYTHONHOME', 'PYTHONPATH', 'VIRTUAL_ENV'}}
        environment.update(self.layout.temporary_env())
        environment.update({'HF_HOME': str(huggingface_paths()[0]), 'HF_HUB_CACHE': str(self.layout.models),
                            'PYTHONUNBUFFERED': '1', 'PYTHONIOENCODING': 'utf-8',
                            'OPENDIRECTOR_H3_TOKEN': token})
        if cuda_uuid:
            environment['CUDA_VISIBLE_DEVICES'] = cuda_uuid
        with self.while_open(generation):
            with self.log_path.open('ab') as log:
                process = subprocess.Popen(args, cwd=str(self.layout.source), env=environment,
                                           stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                           creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
            self._process = process
            self._job = _guard_child(process)
            self._watch_exit(process)
        started = int(time.time())
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise ComfyUIError('local_h3_start', detail=self.log_tail())
            is_healthy, is_ours = self._probe_port(port)
            ready = is_healthy and is_ours
            with self.while_open(generation):
                if process.poll() is not None:
                    raise ComfyUIError('local_h3_start', detail=self.log_tail())
                if ready:
                    running = Running(process.pid, port, started, token)
                    self._write_state(running)
                    return running
            self.installer.cancel.wait(min(1.0, deadline - time.monotonic()))
        with self.while_open(generation):
            self.stop()
        raise ComfyUIError('local_h3_timeout', seconds=int(timeout))

    def shutdown(self, *, deadline: float | None = None) -> int:
        self.installer.cancel.set()
        token = _shutdown_deadline.set(deadline if deadline is not None else time.monotonic() + 15)
        try:
            if not self._lifecycle.acquire(timeout=_remaining(15)):
                raise ComfyUIError('local_model_busy')
            try:
                if self._shutdown_complete:
                    return 0
                stopped = self.stop_all()
                self._shutdown_complete = True
                return stopped
            finally:
                self._lifecycle.release()
        finally:
            _shutdown_deadline.reset(token)

    def stop(self, *, timeout: float = 30.0) -> bool:
        with self._lifecycle:
            if self._shutdown_complete or not self._stop(timeout):
                return False
            self._forget()
            return True

    def _stop(self, timeout: float) -> bool:
        self._generation += 1
        process = self._process
        if process is not None and process.poll() is None:
            _terminate(process.pid)
            self._terminated_pids.add(process.pid)
            try:
                process.wait(timeout=_remaining(timeout))
            except subprocess.TimeoutExpired:
                raise ComfyUIError('local_model_busy') from None
            return True
        current = self.running()
        if current is None:
            return False
        pid = current.pid or _pid_on_port(current.port)
        if not pid:
            raise ComfyUIError('local_model_busy')
        _terminate(pid)
        self._terminated_pids.add(pid)
        deadline = time.monotonic() + _remaining(timeout)
        while self.healthy(current.port, timeout=0.5):
            if time.monotonic() >= deadline:
                raise ComfyUIError('local_model_busy')
            time.sleep(_remaining(0.5))
        return True

    def _forget(self) -> None:
        self._owned_record = None
        with suppress(OSError):
            self._owned_state_path().unlink(missing_ok=True)
        existing = self._read_record(self.layout.runtime_state)
        if existing is None or self._classify_record(existing)[0] != 'foreign':
            self.layout.runtime_state.unlink(missing_ok=True)
        self._process = None
        _close_job(self._job)
        self._job = None

    def _owned_pids(self) -> set[int]:
        pids = self.runtime_pids()
        if pids is None:
            raise ComfyUIError('local_model_busy')
        return set(pids) - {os.getpid()}

    def stop_all(self) -> int:
        """Stop every runtime deployed from this root, including orphans."""
        with self._lifecycle:
            if self._shutdown_complete:
                return 0
            stopped = int(self._stop(30))
            if not stopped and self._process is None and not self.layout.root.is_dir():
                return 0
            orphans = self._owned_pids()
            for pid in orphans:
                _terminate(pid)
                self._terminated_pids.add(pid)
            if orphans:
                deadline = time.monotonic() + _remaining(2)
                while self._owned_pids():
                    if time.monotonic() >= deadline:
                        raise ComfyUIError('local_model_busy')
                    time.sleep(_remaining(.1))
            if _remaining(1) <= 0:
                raise ComfyUIError('local_model_busy')
            self._forget()
            return stopped + len(orphans)

    def require_stopped(self) -> None:
        process = self._process
        if process is not None and process.poll() is None:
            raise ComfyUIError('local_model_busy')
        pids = self.runtime_pids()
        if pids is None or self.running() is not None or any(pid != os.getpid() for pid in pids):
            raise ComfyUIError('local_model_busy')

    def has_foreign_activity(self) -> bool:
        if self.layout.root.is_dir():
            pids = self.pids_in(self.layout.root)
            if pids is None or any(pid != os.getpid() for pid in pids):
                return True
        existing = self._read_record(self.layout.runtime_state)
        if existing is None:
            return False
        probed: dict[int, tuple[bool, bool]] = {}
        argvs: dict[int, list[str] | None] = {}
        if self._classify_record(existing, probed=probed, argvs=argvs)[0] != 'foreign':
            return False
        try:
            port = int(existing['port'])
            pid = int(existing.get('pid') or 0)
        except (TypeError, ValueError, KeyError):
            return False
        if port in argvs:
            args = argvs[port]
            if args is not None:
                return self._args_use_root(args)
        elif getattr(self.healthy, '__func__', None) is _DEFAULT_HEALTHY:
            args = self._system_argv(port)
            if args is not None:
                return self._args_use_root(args)
        else:
            is_healthy = probed[port][0] if port in probed else self.healthy(port)
            if is_healthy:
                return self._listener_uses_root(port)
        if pid > 0 and (_pid_on_port(port) == pid or _pid_exists(pid)):
            return True
        return False

    def runtime_pids(self) -> list[int] | None:
        """Match the managed entry point and this deployment's user directory."""
        entry = ['-s', str(self.layout.source / 'main.py')]
        user = ['--user-directory', str(self.layout.user)]
        if os.name == 'nt':
            return self._windows_pids(f' {list2cmdline(user)} ', f' {list2cmdline(entry)} ')
        output = _command_output(['ps', '-axww', '-o', 'pid=,command='], timeout=10)
        if not output.strip():
            return None
        script = f" {' '.join(entry)} "
        directory = f" {' '.join(user)} "
        pids = []
        for line in output.splitlines():
            fields = line.split(None, 1)
            if len(fields) != 2 or not fields[0].isdigit():
                continue
            interpreter, match, args = fields[1].partition(script)
            if match and re.fullmatch(r'python[0-9.]*', Path(interpreter).name, re.IGNORECASE):
                if directory in f' {args} ':
                    pids.append(int(fields[0]))
        return pids

    @staticmethod
    def pids_in(root: Path) -> list[int] | None:
        if os.name != 'nt':
            output = _command_output(['pgrep', '-f', rf'{re.escape(str(root))}/.*main[.]py'], timeout=10)
            return [int(value) for value in output.split() if value.isdigit()]
        return Supervisor._windows_pids(ntpath.join(str(root), ''), 'main.py')

    @staticmethod
    def _windows_pids(root: str, entry: str) -> list[int] | None:
        script = ("$ErrorActionPreference = 'Stop'; $ids = @("
                  "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
                  "Where-Object { $cmd = ' ' + $_.CommandLine + ' '; "
                  "$cmd.IndexOf($env:OPENDIRECTOR_COMFYUI_ROOT, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 -and "
                  "$cmd.IndexOf($env:OPENDIRECTOR_COMFYUI_ENTRY, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 } | "
                  "Select-Object -ExpandProperty ProcessId); ConvertTo-Json -InputObject $ids -Compress")
        output = _command_output(['powershell', '-NoProfile', '-Command', script], timeout=20,
                                 env={**os.environ, 'OPENDIRECTOR_COMFYUI_ROOT': root,
                                      'OPENDIRECTOR_COMFYUI_ENTRY': entry})
        try:
            pids = json.loads(output)
        except json.JSONDecodeError:
            return None
        if not isinstance(pids, list) or not all(type(pid) is int and pid > 0 for pid in pids):
            return None
        return pids

    def _watch_exit(self, process: subprocess.Popen) -> None:
        def watch() -> None:
            code = process.wait()
            try:
                with (self.layout.logs / 'comfyui-exit.log').open('a', encoding='utf-8') as handle:
                    handle.write(f'{time.strftime("%Y-%m-%dT%H:%M:%S")} pid={process.pid} exit={code}\n')
            except OSError:
                pass
        threading.Thread(target=watch, name='comfyui-exit-watch', daemon=True).start()

    def log_tail(self, lines: int = 12) -> str:
        try:
            content = self.log_path.read_text(encoding='utf-8', errors='replace').splitlines()
        except OSError:
            return ''
        return ' | '.join(content[-lines:])


_DEFAULT_HEALTHY = Supervisor.healthy
_DEFAULT_OURS = Supervisor._ours
