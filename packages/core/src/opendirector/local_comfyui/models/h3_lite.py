"""MiniMax H3 Lite video weights, installation policy and generation."""
from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path

import httpx

from opendirector import local_hardware
from opendirector.domain.providers.local_catalog import Recipe
from opendirector.local_comfyui import catalog as engine, hardware, modelscope
from opendirector.local_comfyui.catalog import Artifact, Capability, artifact_bytes, supported_host
from opendirector.local_comfyui.client import ComfyUIClient, video_outputs
from opendirector.local_comfyui.errors import ComfyUIError
from opendirector.local_comfyui.hardware import GIB, MIN_DRIVER_MAJOR, driver_major, largest_gpu
from opendirector.local_comfyui.installer import ComfyUIInstaller, InstallStatus, managed_runtime_root
from opendirector.local_comfyui.manager import ComfyUIManager
from opendirector.local_comfyui.models.h3_workflow import align_frames, build_h3_reference_workflow, build_h3_workflow
from opendirector.local_comfyui.supervisor import Running, Supervisor
from opendirector.workspace_directories import is_reparse_or_link

RECIPE_ID = 'comfyui-h3-lite'
MODELSCOPE_REPO = 'Comfy-Org/minimax-H3'
MODELSCOPE_REVISION = 'master'


TEXT_ENCODER = Artifact('text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors',
                        15_687_142_551, '35a88d51044231fe332301d7a62aa81e3f2cba62febeb446e2c1e3e0ef76f2c6')
VIDEO_VAE = Artifact('vae/minimax_h3_video_vae_int8_convrot.safetensors',
                     2_811_065_184, '52a2c8c73583c86e4f41cdcce3a6ad0ea562987bc0bf3d60a0cef5f5c8e60c0e')
AUDIO_VAE = Artifact('vae/minimax_h3_audio_vae_fp32.safetensors',
                     605_254_808, '8e505d95dd1561d47abd43d4238fd40d9bb1ae9e147ed0a4cba778d76ae4db48')
FRAME_MODEL = Artifact('diffusion_models/minimax_h3_fl2va_pruned_w6a8.safetensors',
                       15_983_746_636, 'ac746a2e41628ab25afd44d2b22a7fab8d7e66cd07a01bf89ed9d74b0d3f0c35')
FRAME_LORA = Artifact('loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors',
                      1_956_193_000, '2339acdf19bfe123f46b971ea35d367a84adb85de43627e1eceafa5a5b2b111e')
REFERENCE_MODEL = Artifact('diffusion_models/minimax_h3_ref2va_pruned_w6a8.safetensors',
                           15_983_746_636, 'ece96bbbce76670ec782de84acc888fd9d9b210bd2ab97c1957b39896734f9f1')
REFERENCE_LORA = Artifact('loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors',
                          1_956_193_000, '5b9ab5ade15d0775676d01a907268a69a1468dc6033b3b0d3ded5502f3ebb84c')

COMMON_ARTIFACTS = (TEXT_ENCODER, VIDEO_VAE, AUDIO_VAE)

CAPABILITIES = (
    Capability('t2v', (FRAME_MODEL, FRAME_LORA)),
    Capability('i2v', (FRAME_MODEL, FRAME_LORA)),
    Capability('flf2v', (FRAME_MODEL, FRAME_LORA)),
    Capability('r2v', (REFERENCE_MODEL, REFERENCE_LORA)),
)
CAPABILITY_IDS = tuple(capability.id for capability in CAPABILITIES)
DEFAULT_CAPABILITIES = ('t2v', 'i2v', 'flf2v')

MODEL_NAMES = {
    'diffusion': FRAME_MODEL.filename,
    'reference_diffusion': REFERENCE_MODEL.filename,
    'text_encoder': TEXT_ENCODER.filename,
    'video_vae': VIDEO_VAE.filename,
    'audio_vae': AUDIO_VAE.filename,
    'turbo_lora': FRAME_LORA.filename,
    'reference_lora': REFERENCE_LORA.filename,
}


def selected_capabilities(capabilities=None) -> tuple[str, ...]:
    selected = DEFAULT_CAPABILITIES if capabilities is None else tuple(capabilities)
    chosen = {capability.id: capability for capability in CAPABILITIES}
    for capability_id in selected:
        if capability_id not in chosen:
            raise ValueError(f'unknown local H3 capability: {capability_id}')
    return tuple(dict.fromkeys(selected))


def artifacts_for(capabilities=None) -> tuple[Artifact, ...]:
    """Union of common artifacts and every selected capability, order preserved."""
    selected = selected_capabilities(capabilities)
    if not selected:
        return ()
    chosen = {capability.id: capability for capability in CAPABILITIES}
    ordered = list(COMMON_ARTIFACTS)
    for capability_id in selected:
        ordered.extend(chosen[capability_id].artifacts)
    seen, unique = set(), []
    for artifact in ordered:
        if artifact.path not in seen:
            seen.add(artifact.path)
            unique.append(artifact)
    return tuple(unique)


def install_bytes(capabilities=None) -> int:
    return artifact_bytes(artifacts_for(capabilities)) + engine.EXTRA_BYTES


MODEL_ID = 'minimax-h3-lite'
LICENSE = 'GPL-3.0 (ComfyUI) + MiniMax H3 Community License'


def library_recipe(*, system: str, arch: str) -> Recipe:
    return Recipe(id=RECIPE_ID, model_id=MODEL_ID, name='MiniMax H3 Lite', kind='video',
                  engine='comfyui', backend='cuda', capabilities=CAPABILITY_IDS,
                  actions=('deploy', 'start', 'stop', 'restart', 'remove'),
                  setup='h3', requirement=engine.HOST_REQUIREMENT,
                  platform_supported=supported_host(system, arch),
                  download_bytes=artifact_bytes(artifacts_for(CAPABILITY_IDS)),
                  license=LICENSE)


def catalog() -> dict:
    """Descriptor consumed by the settings UI."""
    common = artifact_bytes(COMMON_ARTIFACTS)
    all_files = artifacts_for(CAPABILITY_IDS)
    return {
        'models': [{
            'id': MODEL_ID,
            'tier': 'lite',
            'kind': 'video',
            'version': engine.COMFYUI_VERSION,
            'license': LICENSE,
            'capabilities': [{
                'id': capability.id,
                'bytes': artifact_bytes(capability.artifacts),
                'totalBytes': common + artifact_bytes(capability.artifacts),
                'artifacts': [artifact.path for artifact in capability.artifacts],
            } for capability in CAPABILITIES],
            'commonArtifacts': [artifact.path for artifact in COMMON_ARTIFACTS],
            'commonBytes': common,
            'artifactBytes': {artifact.path: artifact.size for artifact in all_files},
            'totalBytes': install_bytes(CAPABILITY_IDS),
        }],
    }


MIN_VRAM_MB = 8 * 1024
RECOMMENDED_VRAM_MB = 16 * 1024
MIN_RAM_BYTES = 30 * 1024 ** 3
RECOMMENDED_RAM_BYTES = 64 * 1024 ** 3


def _gib(value: int) -> str:
    return f'{value / GIB:.1f} GiB'


def space_plan(root: Path, models: Path, capabilities=None, *, runtime_ready: bool = False,
               installed: Iterable[str] = (), verify: bool = False, runtime_dir: Path | None = None) -> dict[str, object]:
    selected_ids = selected_capabilities(capabilities)
    installed_ids = selected_capabilities(tuple(installed))
    retained_ids = tuple(dict.fromkeys((*selected_ids, *installed_ids)))
    return hardware.artifact_space_plan(
        root, models, artifacts_for(selected_ids),
        retained=artifacts_for(retained_ids), runtime_ready=runtime_ready,
        verify=verify, capabilities=selected_ids, installed_capabilities=installed_ids, runtime_dir=runtime_dir)


def checks(capabilities: list[str] | tuple[str, ...] | None, root: Path,
           models: Path | None = None, *, runtime_ready: bool = False,
           installed: Iterable[str] = (), verify: bool = False, runtime_dir: Path | None = None) -> dict[str, object]:
    """Detected values plus pass/fail rows for the selected capabilities."""
    devices = local_hardware.nvidia_gpus()
    detected_gpu = largest_gpu(devices or ())
    host = local_hardware.host()
    is_supported_windows = supported_host(host.system, host.arch)
    ram = host.memory_bytes or 0
    models_path = models or root
    try:
        plan = space_plan(root, models_path, capabilities, runtime_ready=runtime_ready,
                          installed=installed, verify=verify, runtime_dir=runtime_dir)
    except OSError:
        selected_ids = selected_capabilities(capabilities)
        installed_ids = selected_capabilities(tuple(installed))
        retained_ids = tuple(dict.fromkeys((*selected_ids, *installed_ids)))
        selected_files = artifacts_for(selected_ids)
        retained_files = artifacts_for(retained_ids)
        selected_weights = sum(item.size for item in selected_files)
        retained_weights = sum(item.size for item in retained_files)
        runtime = hardware.runtime_space(root, runtime_ready, runtime_dir)
        has_selection = bool(selected_files)
        new_download = selected_weights + (
            int(runtime['remainingDownloadBytes']) if has_selection else 0)
        runtime_reserve = (0 if runtime_ready or not has_selection
                           else max(0, engine.EXTRA_BYTES - int(runtime['cachedBytes'])))
        install_peak = selected_weights + runtime_reserve
        long_term = retained_weights + (int(runtime['longTermBytes']) if retained_files else 0)
        cached = int(runtime['cachedBytes']) if retained_files else 0
        free = 0
        plan = {
            'capabilities': list(selected_ids),
            'installedCapabilities': list(installed_ids),
            'verifiedArtifacts': [],
            'runtime': runtime,
            'volumes': [{'volume': hardware.volume_label(root), 'freeBytes': 0,
                         'newDownloadBytes': new_download, 'longTermBytes': long_term,
                         'installPeakBytes': install_peak, 'cachedBytes': cached,
                         'deficitBytes': install_peak}],
            'totals': {'newDownloadBytes': new_download, 'longTermBytes': long_term,
                       'installPeakBytes': install_peak, 'cachedBytes': cached,
                       'deficitBytes': install_peak},
            'ok': False,
        }
    volumes = plan['volumes']
    if volumes:
        worst = min(volumes, key=lambda row: row['freeBytes'] - row['installPeakBytes'])
        free = int(worst['freeBytes'])
        needed = int(worst['installPeakBytes'])
        disk_ok = all(row['deficitBytes'] == 0 for row in volumes)
    else:
        free = needed = 0
        disk_ok = True
    rows = [
        {'id': 'os', 'ok': is_supported_windows,
         'detected': f"Windows {'ARM64' if engine.windows_arch(host.arch) == 'arm64' else 'x64'}"
         if is_supported_windows else f'{host.system} {host.arch}',
         'required': 'Windows x64 / ARM64'},
        {'id': 'gpu', 'ok': detected_gpu is not None,
         'detected': detected_gpu.name if detected_gpu else '未检测到',
         'required': 'NVIDIA GeForce（驱动 ≥ 580）'},
        {'id': 'vram', 'ok': bool(detected_gpu and round(detected_gpu.vram_mb / 1024) >= MIN_VRAM_MB / 1024),
         'detected': f'{detected_gpu.vram_mb / 1024:.0f} GiB' if detected_gpu else '未知',
         'required': '≥ 8 GiB（推荐 16 GiB）'},
        {'id': 'ram', 'ok': ram >= MIN_RAM_BYTES,
         'detected': f'{ram / GIB:.1f} GiB' if ram else '未知',
         'required': '≥ 30 GiB（推荐 64 GiB）'},
        {'id': 'disk', 'ok': disk_ok,
         'detected': _gib(free) if free else '未知',
         'required': f'≥ {_gib(needed)}'},
        {'id': 'driver', 'ok': bool(detected_gpu and driver_major(detected_gpu.driver) >= MIN_DRIVER_MAJOR),
         'detected': detected_gpu.driver if detected_gpu else '未知',
         'required': f'≥ {MIN_DRIVER_MAJOR}'},
    ]
    return {
        'ok': all(row['ok'] for row in rows),
        'gpuProbe': 'unknown' if devices is None else 'available' if devices else 'empty',
        'detected': {'gpu': detected_gpu.name if detected_gpu else None,
                     'vramMb': detected_gpu.vram_mb if detected_gpu else None,
                     'driver': detected_gpu.driver if detected_gpu else None,
                     'ramBytes': ram, 'diskFreeBytes': free},
        'required': {'vramMb': MIN_VRAM_MB, 'recommendedVramMb': RECOMMENDED_VRAM_MB,
                     'ramBytes': MIN_RAM_BYTES, 'recommendedRamBytes': RECOMMENDED_RAM_BYTES,
                     'driverMajor': MIN_DRIVER_MAJOR, 'diskBytes': needed},
        'checks': rows,
        'space': plan,
    }


def root_config_path() -> Path:
    return hardware.application_data_dir() / 'local-h3-root.json'


def saved_root() -> Path | None:
    try:
        value = json.loads(root_config_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    root = value.get('root') if isinstance(value, dict) else None
    return Path(root).expanduser() if isinstance(root, str) and root else None


def save_root(root: Path) -> None:
    path = root_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f'.{uuid.uuid4().hex}.tmp')
    try:
        temporary.write_text(json.dumps({'root': str(root)}), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def default_root() -> Path:
    explicit = os.environ.get('OPENDIRECTOR_LOCAL_H3_ROOT')
    if explicit:
        return Path(explicit).expanduser()
    saved = saved_root()
    if saved is not None:
        return saved
    return managed_runtime_root('local-h3')


def low_vram_args() -> list[str]:
    """Dynamic VRAM streaming crashed on an 8 GB RTX 5060; use estimate loading there."""
    device = largest_gpu(local_hardware.nvidia_gpus() or ())
    return ['--disable-dynamic-vram'] if device and device.vram_mb < 10 * 1024 else []


class H3LiteInstaller(ComfyUIInstaller):
    default_capabilities = DEFAULT_CAPABILITIES

    @property
    def capabilities(self) -> tuple[Capability, ...]:
        return CAPABILITIES

    @property
    def common(self) -> tuple[Artifact, ...]:
        return COMMON_ARTIFACTS

    def __init__(self, root: Path | None = None, *, client: httpx.Client | None = None):
        super().__init__(root or default_root(), client=client)
        if root is None:
            self.layout.select_runtime()

    @property
    def all_files(self) -> tuple[Artifact, ...]:
        return artifacts_for(CAPABILITY_IDS)

    def artifact_url(self, artifact: Artifact) -> str:
        return modelscope.resolve_url(MODELSCOPE_REPO, MODELSCOPE_REVISION, artifact.path)

    def model_files(self, capabilities=None) -> list[Artifact]:
        return list(artifacts_for(capabilities or DEFAULT_CAPABILITIES))


def _supervisor(installer: H3LiteInstaller) -> Supervisor:
    port = int(os.environ.get('OPENDIRECTOR_LOCAL_H3_PORT') or 18188)
    return Supervisor(installer, port=port, extra_args_env='OPENDIRECTOR_LOCAL_H3_ARGS')


def _reject_junctions(directory, names):
    for name in names:
        path = Path(directory, name)
        if is_reparse_or_link(path) and not path.is_symlink():
            raise ComfyUIError('local_h3_path', detail=str(path))
    return ()


def _move_installation(current: Path, target: Path) -> None:
    try:
        current.rename(target)
    except OSError as error:
        if error.errno != errno.EXDEV and getattr(error, 'winerror', None) != 17:
            raise
    else:
        try:
            save_root(target)
        except OSError:
            target.rename(current)
            raise
        return

    with tempfile.TemporaryDirectory(dir=target.parent) as scratch:
        staged = Path(scratch, 'installation')
        shutil.copytree(current, staged, symlinks=True, ignore=_reject_junctions)
        staged.rename(target)
        try:
            save_root(target)
        except OSError:
            target.rename(staged)
            raise
    try:
        shutil.rmtree(current)
    except OSError:
        logging.getLogger(__name__).warning('Could not clean up previous installation %s', current, exc_info=True)


class H3LiteManager(ComfyUIManager):
    def __init__(self, root: Path | None = None, *, installer: H3LiteInstaller | None = None,
                 supervisor: Supervisor | None = None):
        installer = installer or H3LiteInstaller(root)
        super().__init__(installer, supervisor or _supervisor(installer))
        self._access_lock = threading.Lock()
        self._users = 0
        self._relocating = False

    @contextmanager
    def runtime_access(self, *, relocating: bool = False):
        with self._access_lock:
            if self._relocating or (relocating and self._users):
                raise ComfyUIError('local_model_busy')
            self._users += 1
            self._relocating = relocating
        try:
            yield
        finally:
            with self._access_lock:
                self._users -= 1
                self._relocating = False

    def start(self) -> Running:
        with self.runtime_access():
            return self.supervisor.start(vram_args=low_vram_args)

    def status(self, capabilities=None) -> dict:
        running = self.supervisor.running()
        healthy = bool(running and self.supervisor.healthy(running.port))
        status: InstallStatus = self.installer.status(
            capabilities=capabilities, running=healthy,
            port=running.port if healthy else None, pid=running.pid if healthy else None)
        value = status.as_dict()
        value.update({'tier': 'lite', 'license': LICENSE,
                      'totalBytes': install_bytes(CAPABILITY_IDS),
                      'modelsBytes': artifact_bytes(artifacts_for(CAPABILITY_IDS)),
                      'configuredPort': self.supervisor.port,
                      'artifacts': self.installer.artifact_state()})
        return value

    def catalog(self) -> dict:
        return catalog()

    def hardware(self, capabilities: list[str] | tuple[str, ...] | None = None) -> dict[str, object]:
        installed = [capability for capability, ready
                     in self.installer.status().capabilities.items() if ready]
        return checks(capabilities, self.layout.root, self.layout.models,
                      runtime_ready=self.installer.runtime_ready(), installed=installed,
                      verify=self.installer.verify_space_cache, runtime_dir=self.layout.shared)

    def relocate(self, path: str, *, move: bool = True, reserved: Iterable[Path] = ()) -> dict:
        """Move the managed root (or switch to an empty one) and persist it."""
        target = Path(path).expanduser()
        if not target.is_absolute():
            raise ValueError('安装路径必须是绝对路径。')
        target = target.resolve()
        current = self.root.resolve()
        if target == current:
            return self.status()
        if current in target.parents:
            raise ValueError('安装路径不能位于当前安装目录内部。')
        for root in (*reserved, self.layout.models):
            owner = root.resolve()
            if target.is_relative_to(owner) or owner.is_relative_to(target):
                raise ComfyUIError('local_h3_path', detail=path)
        existed = target.exists()
        if existed and (not target.is_dir() or any(target.iterdir())):
            raise ComfyUIError('local_h3_path', detail='目标目录不为空，请选择空目录。')
        self.supervisor.stop_all()
        self.supervisor.require_stopped()
        if self.supervisor.has_foreign_activity():
            raise ComfyUIError('local_model_busy')
        moving = move and current.exists() and any(current.iterdir())
        if moving:
            if existed:
                target.rmdir()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
            try:
                _move_installation(current, target)
            except (OSError, ComfyUIError):
                if existed:
                    target.mkdir(exist_ok=True)
                raise
        else:
            target.mkdir(parents=True, exist_ok=True)
            save_root(target)
        self.installer = H3LiteInstaller(target)
        self.installer.layout.select_runtime()
        self.supervisor = _supervisor(self.installer)
        return self.status()

    def connection(self, capabilities=None, *, require_running: bool = True) -> dict:
        """A video model connection pointing at this machine's runtime."""
        running = self.supervisor.running()
        healthy = bool(running and self.supervisor.healthy(running.port))
        if require_running and not healthy:
            raise LookupError('local H3 runtime is not running')
        installed = self.installer.status().capabilities
        selected = [capability for capability in (capabilities or CAPABILITY_IDS)
                    if installed.get(capability)]
        port = running.port if healthy else self.supervisor.port
        return {'kind': 'video', 'url': f'http://127.0.0.1:{port}',
                'modelId': MODEL_ID, 'connectionType': 'self_hosted', 'protocol': 'comfyui',
                'authMode': 'none', 'localCapabilities': selected}

    async def generate(self, prompt: str, *, width: int = 864, height: int = 480, seconds: float = 5.0,
                       seed: int | None = None, turbo: bool = True, steps: int | None = None,
                       first_frame: tuple[str, bytes] | None = None,
                       last_frame: tuple[str, bytes] | None = None,
                       reference_images: list[tuple[str, bytes]] | None = None,
                       mode: str = 'first_frame',
                       on_submitted=None, poll: float = 2.0, timeout: float = 3600.0,
                       client: ComfyUIClient | None = None,
                       resume_prompt_id: str | None = None) -> dict:
        await asyncio.to_thread(self.start)
        client = client or self.client()
        if resume_prompt_id:
            started = time.monotonic()
            entry = await client.history(resume_prompt_id)
            if entry is None:
                raise ComfyUIError('local_h3_generation', detail='previous ComfyUI prompt is no longer available')
            if not (entry.get('status') or {}).get('completed'):
                entry = await client.wait(resume_prompt_id, poll=poll, timeout=timeout)
            if entry.get('status', {}).get('status_str') == 'error':
                raise ComfyUIError('local_h3_generation', detail='previous ComfyUI prompt failed')
            outputs = video_outputs(entry)
            if not outputs:
                raise ComfyUIError('local_h3_generation', detail='previous prompt produced no video')
            output = outputs[0]
            data = await client.view(output['filename'], output.get('subfolder') or '',
                                     output.get('type') or 'output')
            return {'promptId': resume_prompt_id, 'filename': output['filename'], 'data': data,
                    'seconds': round(time.monotonic() - started, 1), 'frames': 0}

        frames = align_frames(seconds)
        reference = mode == 'reference'
        uploaded = []
        for index, (name, data) in enumerate(reference_images or [], 1):
            uploaded.append(await client.upload_image(f'ref_{index}_{name}', data))
        workflow = (build_h3_reference_workflow if reference else build_h3_workflow)(
            prompt=prompt, width=width, height=height, frames=frames,
            seed=seed if seed is not None else uuid.uuid4().int % (2 ** 31),
            steps=steps or ((4 if reference else 8) if turbo else 20),
            unet=MODEL_NAMES['reference_diffusion' if reference else 'diffusion'],
            clip=MODEL_NAMES['text_encoder'],
            video_vae=MODEL_NAMES['video_vae'],
            audio_vae=MODEL_NAMES['audio_vae'],
            lora=MODEL_NAMES['reference_lora' if reference else 'turbo_lora'] if turbo else None,
            **({'reference_images': uploaded} if reference else
               {'first_frame': (await client.upload_image(*first_frame)) if first_frame else None,
                'last_frame': (await client.upload_image(*last_frame)) if last_frame else None}))
        started = time.monotonic()
        prompt_id = await client.queue_prompt(workflow, str(uuid.uuid4()))
        if on_submitted:
            await on_submitted(prompt_id)
        entry = await client.wait(prompt_id, poll=poll, timeout=timeout)
        outputs = video_outputs(entry)
        if not outputs:
            raise RuntimeError('ComfyUI finished without a saved video output')
        output = outputs[0]
        data = await client.view(output['filename'], output.get('subfolder') or '', output.get('type') or 'output')
        return {'promptId': prompt_id, 'filename': output['filename'], 'data': data,
                'seconds': round(time.monotonic() - started, 1), 'frames': frames}
