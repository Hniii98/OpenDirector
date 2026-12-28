"""Common CUDA checks, installation and start-up for Windows image models."""
import json
from pathlib import Path

import httpx

from opendirector import local_hardware
from opendirector.domain.providers.local_models import local_error
from opendirector.local_comfyui.client import ComfyUIClient
from opendirector.local_comfyui.errors import ComfyUIError
from opendirector.local_comfyui import catalog, hardware
from opendirector.local_comfyui.installer import ComfyUIInstaller, _read_json, managed_runtime_root
from opendirector.local_comfyui.manager import ComfyUIManager
from opendirector.local_comfyui.supervisor import DEFAULT_START_TIMEOUT, Running, Supervisor


class ComfyImageInstaller(ComfyUIInstaller):
    verify_space_cache = True

    @staticmethod
    def _device() -> local_hardware.NvidiaGpu | None:
        devices = local_hardware.visible_gpus(local_hardware.nvidia_gpus() or ())
        return hardware.largest_gpu(tuple(
            gpu for gpu in devices
            if gpu.vram_mb > 0 and hardware.driver_major(gpu.driver) >= hardware.MIN_DRIVER_MAJOR
        ))

    def check_device(self) -> local_hardware.NvidiaGpu:
        device = self._device() if self.platform_ok else None
        if not device:
            raise local_error('local_moss_cuda')
        return device


class FixedImageInstaller(ComfyImageInstaller):
    @property
    def all_files(self):
        return self.model.ARTIFACTS

    @property
    def capabilities(self):
        return tuple(catalog.Capability(key, self.all_files) for key in self.model.CAPABILITIES)

    def artifact_url(self, artifact):
        return self.model.url(artifact)

    def model_files(self, capabilities=None):
        return list(self.all_files)

    def space_plan(self, files, *, capabilities=None):
        installed = self._enabled_capabilities() if all(self.layout.has_weight(f) for f in files) else set()
        return hardware.artifact_space_plan(
            self.layout.root, self.layout.models, files, retained=files,
            runtime_ready=self.runtime_ready(), runtime_dir=self.layout.shared, verify=True,
            capabilities=capabilities or self.model.CAPABILITIES, installed_capabilities=sorted(installed))

    def select_profile(self):
        self.check_device()

    def launch_args(self, gpu):
        return ('--lowvram', '--disable-smart-memory')


class ComfyImageManager(ComfyUIManager):
    installer: ComfyImageInstaller
    start_timeout = DEFAULT_START_TIMEOUT

    def __init__(self, root: Path | None = None):
        installer = self.installer_type(root or managed_runtime_root(self.model.FOLDER))
        if root is None:
            installer.layout.select_runtime()
        supervisor = Supervisor(installer, port=self.model.PORT, extra_args_env=self.extra_args_env)
        super().__init__(installer=installer, supervisor=supervisor)

    @property
    def removed(self) -> bool:
        return _read_json(self.layout.state).get('enabledCapabilities') == []

    def remove(self, *, models: bool, framework: bool) -> None:
        self.uninstall(models=models, framework=framework)
        self.installer._write_enabled(set())

    def status(self, capabilities=None) -> dict:
        running = self.supervisor.running() if self.layout.root.is_dir() else None
        return self.installer.status(
            running=bool(running), port=running.port if running else None,
            pid=running.pid if running else None,
        ).as_dict()

    def client(self) -> ComfyUIClient:
        if not self.installer.platform_ok:
            raise local_error('local_moss_cuda')
        if not self.installer.status().installed:
            raise local_error('local_model_runtime')
        return super().client()

    def check_cuda(self) -> None:
        try:
            self.installer._run([self.layout.python, '-s', '-c',
                                 'import torch, sys; sys.exit(0 if torch.cuda.is_available() else 1)'])
        except (ComfyUIError, OSError):
            raise local_error('local_moss_cuda') from None

    def start(self, accelerated: bool | None = None) -> Running:
        mode = self.accelerated if accelerated is None else accelerated
        gpu = self.installer.check_device()
        launch = dict(cuda_uuid=gpu.uuid, vram_args=self.installer.launch_args(gpu), timeout=self.start_timeout)
        if not self.installer.status().installed:
            raise local_error('local_model_runtime')
        if self.supervisor.running():
            if mode != self.accelerated:
                raise local_error('local_model_busy')
            return self.supervisor.start(**launch)
        self.check_cuda()
        if mode:
            try:
                self.installer.ensure_models(capabilities=['accelerated'])
            except (ComfyUIError, OSError, httpx.HTTPError) as error:
                raise local_error('local_model_download') from error
        running = self.supervisor.start(**launch)
        try:
            state = _read_json(self.layout.state)
            state['accelerated'] = mode
            state['memoryProfile'] = self.memory_profile
            temporary = self.layout.state.with_suffix('.tmp')
            temporary.write_text(json.dumps(state), encoding='utf-8')
            temporary.replace(self.layout.state)
        except OSError:
            self.stop()
            raise local_error('local_model_state') from None
        return running

    def connection(self, capabilities=None, *, require_running=True) -> dict:
        running = self.supervisor.running()
        if not running:
            raise local_error('local_model_stopped')
        return {'kind': 'image', 'url': f'http://127.0.0.1:{running.port}', 'modelId': self.model.MODEL_ID,
                'localCapabilities': self.local_capabilities()}


class FixedImageManager(ComfyImageManager):
    extra_args_env = None
    accelerated = False

    @property
    def memory_profile(self):
        return self.model.sampling()['memoryProfile']

    def local_capabilities(self):
        return list(self.model.CAPABILITIES)
