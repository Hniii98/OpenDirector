"""Install the managed ComfyUI runtime and verify model weights."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit
from zipfile import ZipFile

import httpx
from filelock import FileLock, Timeout

from opendirector import local_hardware
from opendirector.domain.providers.local_models import local_error
from opendirector.local_download_sources import ORIGINS, SourceRoute, config_root, hub_offline
from opendirector.local_comfyui import catalog, modelscope
from opendirector.local_comfyui.errors import ComfyUIError
from opendirector.local_model_paths import huggingface_paths
from opendirector.local_comfyui.hardware import (
    installation_space, remember_verified_weight,
    require_space, runtime_space, weight_path,
)

MSVC_LIBRARIES = catalog.MSVC_LIBRARIES


def _is_windows_arm64() -> bool:
    host = local_hardware.host()
    return host.system == 'Windows' and catalog.windows_arch(host.arch) == 'arm64'


@dataclass
class Layout:
    root: Path
    models: Path = field(default_factory=lambda: huggingface_paths()[1])

    shared: Path | None = None

    @property
    def runtime(self) -> Path:
        return self.shared or self.root / 'runtime'

    @property
    def portable(self) -> Path: return self.runtime / f'portable-{catalog.COMFYUI_VERSION}'
    @property
    def source(self) -> Path: return self.portable / 'ComfyUI'
    @property
    def python(self) -> Path: return self.portable / 'python_embeded' / 'python.exe'

    def select_runtime(self) -> None:
        if _is_windows_arm64() or not self.portable.is_dir():
            self.shared = shared_runtime()

    def temporary_env(self) -> dict[str, str]:
        directory = (self.temp if self.shared else self.root / 'runtime' / 'tmp').absolute()
        directory.mkdir(parents=True, exist_ok=True)
        return dict.fromkeys(('TMPDIR', 'TEMP', 'TMP'), str(directory))

    def weight(self, artifact: catalog.Artifact) -> Path:
        return weight_path(self.root, self.models, artifact)

    def has_weight(self, artifact: catalog.Artifact) -> bool:
        path = self.weight(artifact)
        return path.is_file() and path.stat().st_size == artifact.size

    def extra_model_paths(self, artifacts) -> Path | None:
        legacy = self.root / 'models'
        if legacy == self.models:
            return None
        folders = {Path(item.path).parts[0] for item in artifacts
                   if self.weight(item) == legacy / item.path and (legacy / item.path).is_file()}
        if not folders:
            return None
        config = self.root / 'opendirector-extra-model-paths.yaml'
        paths = {name: str((legacy / name).absolute()) for name in sorted(folders)}
        config.write_text(json.dumps({'existing_weights': paths}), encoding='utf-8')
        return config

    @property
    def outputs(self) -> Path: return self.root / 'outputs'
    @property
    def inputs(self) -> Path: return self.root / 'inputs'
    @property
    def temp(self) -> Path: return self.root / 'temp'
    @property
    def user(self) -> Path: return self.root / 'user'
    @property
    def logs(self) -> Path: return self.root / 'logs'
    @property
    def state(self) -> Path: return self.root / 'state.json'
    @property
    def runtime_state(self) -> Path: return self.root / 'runtime.json'

    def ensure(self) -> None:
        for directory in (self.root, self.models, self.outputs, self.inputs, self.temp, self.user, self.logs):
            directory.mkdir(parents=True, exist_ok=True)


@dataclass
class InstallStatus:
    installed: bool
    root: str
    platform_ok: bool
    source_version: str | None
    env_ready: bool
    weights_ready: bool
    weights_bytes: int
    missing: list[str] = field(default_factory=list)
    capabilities: dict[str, bool] = field(default_factory=dict)
    running: bool = False
    port: int | None = None
    pid: int | None = None

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {}


def managed_runtime_root(name: str) -> Path:
    return config_root() / name


def shared_runtime() -> Path:
    portable = catalog.portable_artifact()
    return managed_runtime_root('engines') / f'comfyui-nvidia-{catalog.COMFYUI_VERSION}-{portable.sha256[:12]}'


def runtime_lock_path(layout: Layout) -> Path:
    return layout.runtime.parent / f'.comfyui-portable-{catalog.COMFYUI_VERSION}.lock'


def source_host(url: str) -> str:
    try:
        host = urlsplit(url).hostname or ''
    except ValueError:
        return ''
    return host if re.fullmatch(r'[a-z0-9.:-]{1,253}', host) else ''


class DownloadTransfer:
    def __init__(self, url, *, weight=None):
        self.weight = weight
        self.index = source_host(url)
        self.artifact = urlsplit(url).path.rsplit('/', 1)[-1]
        self.snapshot = None
        self.previous = None

    def update(self, done, total):
        now = time.monotonic()
        stamp = int(time.time() * 1000)
        previous = self.previous
        speed = None
        started = stamp
        if previous and previous[:2] == (done, total):
            return
        if previous and done > previous[0] and previous[1] == total and now > previous[2]:
            speed = round((done - previous[0]) / (now - previous[2]))
            started = previous[3]
        self.previous = (done, total, now, started)
        snapshot = dict(completedBytes=done, totalBytes=total, sourceHost=self.index,
                        bytesPerSecond=speed, phaseStartedAt=started, sampledAt=stamp,
                        percent=min(100, done * 100 // total) if total else 0)
        if self.weight:
            snapshot.update(step='weights', phase='downloading_weights', artifact=self.weight,
                            downloaded=done, total=total)
        else:
            snapshot.update(step='package', phase='downloading_package', artifact=self.artifact,
                            fileHost=self.index)
        self.snapshot = snapshot


class ComfyUIInstaller:
    """One model's weights and state, with a potentially shared portable runtime."""

    common: tuple[catalog.Artifact, ...] = ()
    capabilities: tuple[catalog.Capability, ...]
    verify_space_cache = False

    @property
    def all_files(self) -> tuple[catalog.Artifact, ...]:
        raise NotImplementedError

    def artifact_url(self, artifact: catalog.Artifact) -> str:
        raise NotImplementedError

    def model_files(self, capabilities=None) -> list[catalog.Artifact]:
        raise NotImplementedError

    @property
    def default_capabilities(self) -> tuple[str, ...]:
        return tuple(item.id for item in self.capabilities)

    def artifact_route(self, artifact: catalog.Artifact):
        return None

    def __init__(self, root: Path, *, client: httpx.Client | None = None):
        self.layout = Layout(Path(root))
        self.msvc_libraries = MSVC_LIBRARIES
        if _is_windows_arm64():
            self.msvc_libraries = (*MSVC_LIBRARIES, 'vcomp140.dll')
            self.layout.select_runtime()
        self._client = client
        self.cancel = threading.Event()
        self.on_output: Callable[[str], None] | None = None
        self.transfer: DownloadTransfer | None = None
        self.source_host = ''

    @property
    def platform_ok(self) -> bool:
        host = local_hardware.host()
        return catalog.supported_host(host.system, host.arch)

    def runtime_artifacts(self) -> tuple[catalog.Artifact, catalog.Artifact, catalog.Artifact]:
        return catalog.runtime_artifacts()

    def _check_cancelled(self) -> None:
        if self.cancel.is_set():
            raise ComfyUIError('local_h3_python', detail='cancelled')

    def runtime_lock(self, timeout: float):
        lock = FileLock(str(runtime_lock_path(self.layout)), thread_local=False)
        return lock.acquire(timeout=timeout, cancel_check=self.cancel.is_set)

    def _run(self, args, cwd: Path | None = None) -> str:
        from opendirector.local_comfyui import supervisor

        self._check_cancelled()
        env = {**os.environ, **self.layout.temporary_env(),
               'PYTHONIOENCODING': 'utf-8', 'PYTHONUNBUFFERED': '1'}
        detail = ''
        process = subprocess.Popen([str(item) for item in args], cwd=str(cwd) if cwd else None,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   encoding='utf-8', errors='replace', env=env, start_new_session=os.name != 'nt')
        job = supervisor._guard_child(process)
        output_error = None

        def read_output():
            nonlocal detail, output_error
            try:
                with process.stdout:
                    for line in process.stdout:
                        if line.strip():
                            detail = line.strip()
                            if self.on_output:
                                self.on_output(line.rstrip())
            except Exception as error:
                output_error = error

        reader = threading.Thread(target=read_output, daemon=True)
        try:
            reader.start()
            while process.poll() is None:
                if self.cancel.wait(.1):
                    break
        finally:
            if job:
                try:
                    supervisor._close_job(job)
                except OSError:
                    job = None
            if os.name != 'nt':
                with suppress(OSError):
                    os.killpg(process.pid, signal.SIGKILL)
            elif not job and process.poll() is None:
                supervisor._terminate(process.pid)
            while process.poll() is None:
                with suppress(OSError):
                    process.kill()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=1)
            if reader.ident is None:
                process.stdout.close()
            else:
                reader.join()
        self._check_cancelled()
        if output_error:
            raise output_error
        if process.returncode:
            raise ComfyUIError('local_h3_python', detail=detail or f'exit {process.returncode}')
        return detail

    async def _select_source(self, route):
        task = asyncio.create_task(route.select())
        while not task.done():
            await asyncio.wait([task], timeout=.2)
            self._check_cancelled()
        return task.result()

    def _from_source(self, route, transfer):
        while True:
            self._check_cancelled()
            endpoint = asyncio.run(self._select_source(route))
            self.source_host = source_host(endpoint)
            try:
                if self.on_output and self.source_host:
                    label = getattr(route, 'current_name', '') or route.name
                    self.on_output(f'{label} · {self.source_host}')
                return transfer(endpoint)
            except (ComfyUIError, httpx.HTTPError):
                if self.cancel.is_set():
                    raise
                route.failed()
                if getattr(route, 'retry', False):
                    continue
                raise
            finally:
                self.source_host = ''

    def _package(self, client, prefix, artifact, directory):
        url = prefix + artifact.path
        target = directory / artifact.filename
        self.transfer = DownloadTransfer(url)
        try:
            modelscope.download(client, url, target, size=artifact.size, sha256=artifact.sha256,
                                progress=self.transfer.update, cancel=self.cancel)
        finally:
            self.transfer = None
        return target

    def ensure_source(self) -> str:
        layout = self.layout
        if self.runtime_ready():
            return self._version()
        directory = layout.portable.parent
        directory.mkdir(parents=True, exist_ok=True)
        portable_artifact, extractor_artifact, msvc_artifact = self.runtime_artifacts()
        route = SourceRoute(config_root(), 'comfyui-portable', '/' + ORIGINS['github'] + portable_artifact.path)

        def portable(endpoint):
            prefix = ORIGINS['github']
            if endpoint != ORIGINS['comfyui-portable']:
                prefix = endpoint + '/' + prefix
            return (self._package(client, prefix, extractor_artifact, directory),
                    self._package(client, prefix, portable_artifact, directory))

        try:
            client, owned = self._client_or_new()
            try:
                extractor, package = self._from_source(route, portable)
                wheel = self._from_source(
                    SourceRoute(config_root(), 'pypi', ORIGINS['pypi'] + msvc_artifact.path),
                    lambda prefix: self._package(client, prefix, msvc_artifact, directory))
            finally:
                if owned:
                    client.close()
            with tempfile.TemporaryDirectory(dir=directory) as stage:
                self._run([extractor, 'x', '-y', '-bsp0', '-o' + stage, package])
                bundle = Path(stage) / 'ComfyUI_windows_portable'
                if not (bundle / 'ComfyUI/main.py').is_file() or not (bundle / 'python_embeded/python.exe').is_file():
                    raise ComfyUIError('local_h3_source', detail=package.name)
                with ZipFile(wheel) as archive:
                    for name in self.msvc_libraries:
                        data = archive.read('msvc_runtime-14.51.36231.data/data/' + name)
                        (bundle / 'python_embeded' / name).write_bytes(data)
                self._check_cancelled()
                previous = Path(stage) / 'incomplete'
                if layout.portable.exists():
                    layout.portable.rename(previous)
                try:
                    bundle.rename(layout.portable)
                except OSError:
                    if previous.exists():
                        previous.rename(layout.portable)
                    raise
            package.unlink(missing_ok=True)
            wheel.unlink(missing_ok=True)
            return self._version()
        except (OSError, httpx.HTTPError) as error:
            raise ComfyUIError('local_h3_source', detail=type(error).__name__) from error

    def ensure_runtime(self, progress: Callable[[str], None] | None = None, *, lock_timeout: float = 900) -> str:
        runtime = self.layout.runtime
        runtime.parent.mkdir(parents=True, exist_ok=True)
        try:
            lock = self.runtime_lock(lock_timeout)
        except Timeout:
            self._check_cancelled()
            raise
        with lock:
            self._check_cancelled()
            runtime.mkdir(parents=True, exist_ok=True)
            if self.runtime_ready():
                if progress:
                    progress('installed')
                return self._version()
            if progress:
                progress('source')
            if self.layout.shared and self.layout.portable.exists():
                from opendirector.local_comfyui.supervisor import Supervisor
                if Supervisor.pids_in(self.layout.portable) != []:
                    raise local_error('local_runtime_in_use')
            version = self.ensure_source()
            self._check_cancelled()
            if version != catalog.COMFYUI_VERSION:
                raise ComfyUIError('local_h3_source', detail=f'ComfyUI {version} != {catalog.COMFYUI_VERSION}')
            if progress:
                progress('environment')
            if not self.env_ready():
                self.ensure_env()
            if not self.runtime_ready():
                raise ComfyUIError('local_h3_python', detail='runtime readiness check failed')
            if progress:
                progress('installed')
            return version

    def _version(self) -> str:
        path = self.layout.source / 'comfyui_version.py'
        try:
            for line in path.read_text(encoding='utf-8').splitlines():
                if line.startswith('__version__'):
                    return line.split('=', 1)[1].strip().strip('"\'')
        except OSError:
            pass
        return ''

    def runtime_ready(self) -> bool:
        return ((self.layout.source / 'main.py').is_file()
                and self._version() == catalog.COMFYUI_VERSION and self.env_ready())

    def env_ready(self) -> bool:
        return (self.layout.python.is_file() and (self.layout.portable / 'ready').is_file()
                and all(self.layout.python.with_name(name).is_file() for name in self.msvc_libraries))

    def ensure_env(self) -> None:
        self._check_cancelled()
        marker = self.layout.portable / 'ready'
        marker.unlink(missing_ok=True)
        self._run([self.layout.python, '-s', '-X', 'utf8', '-c',
                   'import torch, torchvision, torchaudio; print(torch.__version__, torch.version.cuda)'])
        marker.touch()

    def _client_or_new(self) -> tuple[httpx.Client | modelscope.DownloadClient, bool]:
        if self._client is not None:
            return self._client, False
        return modelscope.DownloadClient(self.cancel), True

    def capability_ready(self, capability: str) -> bool:
        spec = next((item for item in self.capabilities if item.id == capability), None)
        return spec is not None and all(self.layout.has_weight(item) for item in (*spec.artifacts, *self.common))

    def ensure_models(self, *, capabilities=None,
                      progress: Callable[[str, int, int], None] | None = None) -> dict[str, str]:
        layout = self.layout
        layout.models.mkdir(parents=True, exist_ok=True)
        client, owned = self._client_or_new()
        try:
            files = self.model_files(capabilities)
            total = sum(artifact.size for artifact in files)
            finished = 0
            results = {}
            routes = {}
            for artifact in files:
                url = self.artifact_url(artifact)
                offset = finished

                def report(done: int, _size: int, *, name=artifact.path, base=offset) -> None:
                    if progress:
                        progress(name, base + done, total)

                destination = layout.models / artifact.path
                existing = layout.weight(artifact)
                if modelscope.verify(existing, artifact.size, artifact.sha256, cancel=self.cancel):
                    remember_verified_weight(existing, artifact)
                    report(artifact.size, artifact.size)
                    results[artifact.path] = 'reused'
                else:
                    remaining = modelscope.remaining_bytes(destination, artifact.size, artifact.sha256)
                    require_space(layout.models, local_hardware.disk_free_bytes(layout.models), remaining)
                    route = self.artifact_route(artifact)
                    if route is not None:
                        def transfer(url):
                            meter = DownloadTransfer(url, weight=artifact.path)

                            def update(done, size):
                                meter.update(offset + done, total)
                                self.transfer = meter
                                report(done, size)

                            try:
                                return modelscope.download(
                                    client, url, destination, size=artifact.size,
                                    sha256=artifact.sha256, progress=update, cancel=self.cancel)
                            finally:
                                self.transfer = None
                        results[artifact.path] = self._from_source(route, transfer)
                        remember_verified_weight(destination, artifact)
                        finished += artifact.size
                        continue
                    name = 'huggingface' if url.startswith(ORIGINS['huggingface'] + '/') else 'modelscope'
                    if name == 'huggingface' and hub_offline():
                        raise ComfyUIError('local_h3_download', path=artifact.path)
                    suffix = url.removeprefix(ORIGINS[name])
                    if name not in routes:
                        routes[name] = SourceRoute(config_root(), name, suffix)

                    def transfer(endpoint):
                        meter = DownloadTransfer(endpoint + suffix, weight=artifact.path)

                        def update(done, size):
                            meter.update(offset + done, total)
                            self.transfer = meter
                            report(done, size)

                        try:
                            return modelscope.download(
                                client, endpoint + suffix, destination, size=artifact.size,
                                sha256=artifact.sha256, progress=update, cancel=self.cancel)
                        finally:
                            self.transfer = None

                    results[artifact.path] = self._from_source(routes[name], transfer)
                    remember_verified_weight(destination, artifact)
                finished += artifact.size
            if progress:
                progress('', total, total)
            return results
        finally:
            if owned:
                client.close()

    def status(self, *, capabilities=None,
               running: bool = False, port: int | None = None, pid: int | None = None) -> InstallStatus:
        source_version = self._version() if (self.layout.source / 'main.py').is_file() else None
        files = self.model_files(capabilities)
        missing = [artifact.path for artifact in files if not self.layout.has_weight(artifact)]
        weights_bytes = 0
        for artifact in self.all_files:
            weight_path = self.layout.models / artifact.path
            if weight_path.is_file():
                weights_bytes += weight_path.stat().st_size
        enabled = self._enabled_capabilities()
        ready = {item.id: item.id in enabled and self.capability_ready(item.id)
                 for item in self.capabilities}
        available = not missing if capabilities else any(ready.values())
        installed = source_version == catalog.COMFYUI_VERSION and self.env_ready() and available
        return InstallStatus(installed=installed, root=str(self.layout.root),
                             platform_ok=self.platform_ok, source_version=source_version,
                             env_ready=self.env_ready(), weights_ready=not missing,
                             weights_bytes=weights_bytes, missing=missing,
                             capabilities=ready,
                             running=running, port=port, pid=pid)

    def artifact_state(self) -> list[dict]:
        return [{'path': artifact.path, 'bytes': artifact.size,
                 'installed': self.layout.has_weight(artifact)}
                for artifact in self.all_files]

    def _enabled_capabilities(self) -> set[str]:
        state = _read_json(self.layout.state)
        ids = {item.id for item in self.capabilities}
        stored = state.get('enabledCapabilities')
        if stored is None and self.layout.shared:
            return set()
        if stored is None:
            return {capability for capability in ids
                    if self.capability_ready(capability)}
        return {capability for capability in stored if capability in ids}

    def _write_enabled(self, enabled: set[str]) -> None:
        state = _read_json(self.layout.state)
        state['enabledCapabilities'] = sorted(enabled)
        state['capabilities'] = sorted(enabled)
        self.layout.state.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')

    def uninstall(self, *, capabilities=None, models: bool = False,
                  framework: bool = False) -> InstallStatus:
        """Remove selected capabilities, all weights, or the inference runtime."""
        layout = self.layout
        layout.ensure()
        enabled = self._enabled_capabilities()
        if framework:
            if not layout.shared and (layout.root / 'runtime').exists():
                shutil.rmtree(layout.root / 'runtime')
            if layout.shared:
                enabled.clear()
            from opendirector.local_comfyui.supervisor import Supervisor
            default_port = int(os.environ.get('OPENDIRECTOR_LOCAL_H3_PORT') or 18188)
            Supervisor(self, port=default_port)._forget()
        if models:
            for artifact in self.all_files:
                (layout.models / artifact.path).unlink(missing_ok=True)
            enabled = set()
        elif capabilities:
            selected = set(capabilities)
            unknown = selected - {item.id for item in self.capabilities}
            if unknown:
                raise ValueError(f'unknown ComfyUI capability: {sorted(unknown)[0]}')
            remaining = enabled - selected
            needed = {artifact.path for capability in remaining
                      for artifact in next(item for item in self.capabilities
                                           if item.id == capability).artifacts}
            for capability in selected:
                for artifact in next(item for item in self.capabilities
                                     if item.id == capability).artifacts:
                    if artifact.path not in needed:
                        (layout.models / artifact.path).unlink(missing_ok=True)
            enabled = remaining
        self._write_enabled(enabled)
        return self.status()

    def install(self, *, accept_license: bool, capabilities=None,
                progress: Callable[[dict], None] | None = None) -> InstallStatus:
        self._check_cancelled()
        if not self.platform_ok:
            raise ComfyUIError('local_h3_platform')
        if not accept_license:
            raise ComfyUIError('local_h3_license')
        files = self.model_files(capabilities)
        ready = self.runtime_ready()
        cached = 0 if ready else runtime_space(
            self.layout.root, ready, self.layout.shared, cancel=self.cancel)['cachedBytes']
        require_space(*installation_space(
            self.layout.root, self.layout.models, files, ready, verify=True,
            runtime_cached=cached, runtime_dir=self.layout.shared, cancel=self.cancel))
        total = catalog.artifact_bytes(files)
        self.layout.ensure()
        state = _read_json(self.layout.state)
        started = int(time.time())
        selected = list(capabilities or self.default_capabilities)
        state.update({'startedAt': started, 'comfyuiVersion': catalog.COMFYUI_VERSION,
                      'capabilities': selected})

        def emit(step: str, **extra) -> None:
            state['step'] = step
            state.update(extra)
            self.layout.state.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
            if progress:
                progress({'step': step, **extra})

        def runtime_progress(step: str) -> None:
            if step == 'environment':
                emit(step)

        emit('source')
        self.ensure_runtime(progress=runtime_progress, lock_timeout=-1)
        emit('weights', total=total, artifact='', downloaded=0, percent=0)
        self.ensure_models(capabilities=capabilities,
                           progress=lambda name, done, total: emit(
                               'weights', artifact=name, downloaded=done, total=total,
                               percent=round(done * 100 / total) if total else 0))
        self._check_cancelled()
        state.update({'installedAt': int(time.time()), 'step': 'installed',
                      'downloaded': total, 'percent': 100,
                      'enabledCapabilities': sorted(self._enabled_capabilities() | set(selected))})
        self.layout.state.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        if progress:
            progress({'step': 'installed'})
        return self.status(capabilities=capabilities)
