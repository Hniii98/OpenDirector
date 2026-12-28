"""MOSS-Image-SFT text-to-image recipes for the managed ComfyUI runtime."""

from enum import StrEnum
from functools import cached_property

from opendirector.domain.providers.local_models import local_error
from opendirector.local_download_sources import (
    ORIGINS, ArtifactRoute, ArtifactSource, config_root, hf_override, hub_offline, load_policy,
)
from opendirector.local_comfyui import hardware
from opendirector.local_comfyui.image_base import ComfyImageInstaller
from opendirector.local_comfyui.installer import _read_json
from opendirector.local_comfyui.catalog import Artifact, Capability

MODEL_ID = 'OpenMOSS-Team/MOSS-Image-SFT'
RECIPE_ID = 'moss-image-sft-comfyui'
FOLDER = 'local-moss-sft'
PORT = 18288
EXTRA_ARGS_ENV = 'OPENDIRECTOR_LOCAL_MOSS_ARGS'

REVISION = '2929efe3cdd506c0a430bcfca70a9a8d805cc095'
MODELSCOPE_REVISION = 'master'
HF_REPO = 'Comfy-Org/MOSS-Image'
HF_LORA_REPO = 'lvladikov/MOSS-SFT-Distill-4step-LoRA'
HF_LORA_REVISION = 'a4d7d0e0fdb301ff373ef5db0dc3a51294d6a18c'
# The published ModelScope archive keeps the same bytes under this archival path.
MODELSCOPE_LORA_PATH = (
    '_archive/checkpoints/moss_sft_4step_rank_64_lora_chk00060000_comfyui.safetensors'
)

DIFFUSION = Artifact('diffusion_models/moss_image_sft_bf16.safetensors',
                     10_164_655_808, 'f96738d8116d78b7316b57c663d8c98591ddafab7488f48e3099b7655e34ab6f')
INT8 = Artifact('diffusion_models/moss_image_sft_int8_convrot.safetensors',
                5_413_698_958, 'b4d1475bc7eeffd7b809e82ea13a1fba1fb85c4e18365af3813722faa5c0fe4f')
TEXT_ENCODER = Artifact('text_encoders/qwen3.5_9b_w4a8_gptq.safetensors',
                        7_343_591_088, '4cc6a1543ad2061806da46f35f90cadb4801dcba246c44782cf42ec0feb6407c')
VAE = Artifact('vae/flux2-vae_small.safetensors',
               249_521_340, 'd8d52ba036475f5fb07c8b435e176d3d97ebfa82f0d1a1c317f9cc1e25bd013b')
LORA = Artifact('loras/moss_sft_4step_rank_64_lora_comfyui.safetensors',
                594_633_680, '173c30d319b18d7dfda78e53883a8953d747696a5ad17dae06d389891c0c5628')
ARTIFACTS = (DIFFUSION, TEXT_ENCODER, VAE, LORA)


class MemoryProfile(StrEnum):
    BF16 = 'bf16'
    INT8 = 'int8'
    LOW_VRAM = 'int8-lowvram'

    @classmethod
    def for_device(cls, vram_mb: int) -> 'MemoryProfile':
        if vram_mb >= 16 * 1024 - 128:
            return cls.BF16
        if vram_mb >= 10 * 1024 - 128:
            return cls.INT8
        return cls.LOW_VRAM

    @property
    def artifacts(self) -> tuple[Artifact, ...]:
        return ARTIFACTS if self == self.BF16 else (INT8, *ARTIFACTS[1:])

    @property
    def vram_args(self) -> tuple[str, ...]:
        if self == self.LOW_VRAM:
            return ('--disable-dynamic-vram', '--lowvram', '--disable-smart-memory')
        return ()


PROFILES = tuple(profile.value for profile in MemoryProfile)


def capabilities(accelerated: bool, memory_profile: str) -> list[str]:
    result = ['t2i']
    if accelerated:
        result.append('accelerated')
    if MemoryProfile(memory_profile) != MemoryProfile.BF16:
        result.append(memory_profile)
    return result


def source_paths(artifact: Artifact) -> dict[str, str]:
    """Relative URLs on each source; artifacts share sizes and SHA-256 across both."""
    if artifact == LORA:
        return {
            'huggingface': f'/{HF_LORA_REPO}/resolve/{HF_LORA_REVISION}/{artifact.filename}',
            'modelscope': f'/models/{HF_LORA_REPO}/resolve/{MODELSCOPE_REVISION}/{MODELSCOPE_LORA_PATH}',
        }
    return {
        'huggingface': f'/{HF_REPO}/resolve/{REVISION}/{artifact.path}',
        'modelscope': f'/models/{HF_REPO}/resolve/{MODELSCOPE_REVISION}/{artifact.path}',
    }


def url(artifact: Artifact) -> str:
    return ORIGINS['huggingface'] + source_paths(artifact)['huggingface']


def sampling(accelerated: bool, memory_profile: str = 'bf16') -> dict:
    common = {'memoryProfile': MemoryProfile(memory_profile).value, 'sampler': 'euler'}
    if accelerated:
        return {**common, 'num_inference_steps': 4, 'guidance_scale': 1.0,
                'sigmas': [1.0, 0.910, 0.717, 0.024, 0.0], 'lora_strength': 1.0,
                'imageAdapterId': 'lvladikov-4step-r64-comfyui'}
    return {**common, 'num_inference_steps': 50, 'guidance_scale': 3.0, 'scheduler': 'simple'}


def workflow(prompt: str, width: int, height: int, seed: int, accelerated: bool,
             memory_profile: str = 'bf16') -> dict:
    profile = MemoryProfile(memory_profile)
    params = sampling(accelerated, profile)
    nodes = {
        '20': {'class_type': 'UNETLoader', 'inputs': {'unet_name': profile.artifacts[0].filename, 'weight_dtype': 'default'}},
        '22': {'class_type': 'CLIPLoader', 'inputs': {'clip_name': TEXT_ENCODER.filename, 'type': 'moss_image'}},
        '23': {'class_type': 'VAELoader', 'inputs': {'vae_name': VAE.filename}},
        '30': {'class_type': 'CLIPTextEncode', 'inputs': {'clip': ['22', 0], 'text': prompt}},
        '32': {'class_type': 'RandomNoise', 'inputs': {'noise_seed': seed}},
        '33': {'class_type': 'KSamplerSelect', 'inputs': {'sampler_name': params['sampler']}},
        '35': {'class_type': 'EmptyFlux2LatentImage', 'inputs': {'width': width, 'height': height, 'batch_size': 1}},
        '36': {'class_type': 'SamplerCustomAdvanced',
               'inputs': {'noise': ['32', 0], 'guider': ['31', 0], 'sampler': ['33', 0],
                          'sigmas': ['34', 0], 'latent_image': ['35', 0]}},
        '37': {'class_type': 'VAEDecode', 'inputs': {'samples': ['36', 0], 'vae': ['23', 0]}},
        '40': {'class_type': 'SaveImage', 'inputs': {'images': ['37', 0], 'filename_prefix': 'opendirector/moss'}},
    }
    if accelerated:
        nodes['21'] = {'class_type': 'LoraLoaderModelOnly',
                       'inputs': {'model': ['20', 0], 'lora_name': LORA.filename,
                                  'strength_model': params['lora_strength']}}
        nodes['31'] = {'class_type': 'BasicGuider', 'inputs': {'model': ['21', 0], 'conditioning': ['30', 0]}}
        nodes['34'] = {'class_type': 'ManualSigmas', 'inputs': {'sigmas': ', '.join(map(str, params['sigmas']))}}
    else:
        nodes['29'] = {'class_type': 'CLIPTextEncode', 'inputs': {'clip': ['22', 0], 'text': ''}}
        nodes['31'] = {'class_type': 'CFGGuider',
                       'inputs': {'model': ['20', 0], 'positive': ['30', 0], 'negative': ['29', 0],
                                  'cfg': params['guidance_scale']}}
        nodes['34'] = {'class_type': 'BasicScheduler',
                       'inputs': {'model': ['20', 0], 'scheduler': params['scheduler'],
                                  'steps': params['num_inference_steps'], 'denoise': 1.0}}
    return nodes


class MossInstaller(ComfyImageInstaller):
    artifact_url = staticmethod(url)

    @cached_property
    def profile(self) -> MemoryProfile:
        saved = _read_json(self.layout.state).get('memoryProfile')
        if saved in PROFILES:
            return MemoryProfile(saved)
        device = self._device()
        return MemoryProfile.for_device(device.vram_mb) if device else MemoryProfile.BF16

    @property
    def all_files(self):
        return (*ARTIFACTS, INT8)

    @property
    def capabilities(self):
        return (Capability('t2i', self.profile.artifacts[:-1]),)

    def model_files(self, capabilities=None):
        if capabilities and set(capabilities) == {'accelerated'}:
            return [LORA]
        files = self.profile.artifacts
        return list(files if capabilities and 'accelerated' in capabilities else files[:-1])

    def installed_space_capabilities(self) -> list[str]:
        enabled = self._enabled_capabilities()
        stored = _read_json(self.layout.state).get('enabledCapabilities')
        installed = []
        if ('t2i' in enabled
                and all(self.layout.has_weight(item) for item in self.model_files(['t2i']))):
            installed.append('t2i')
        if (isinstance(stored, list) and 'accelerated' in stored
                and all(self.layout.has_weight(item)
                        for item in self.model_files(['t2i', 'accelerated']))):
            installed.append('accelerated')
        return installed

    def space_plan(self, files: list[Artifact], *,
                   capabilities: list[str] | tuple[str, ...] | None = None) -> dict[str, object]:
        selected = tuple(files)
        if capabilities is None:
            capabilities = ('t2i', 'accelerated') if any(
                item.path == LORA.path for item in selected) else ('t2i',)
        installed = self.installed_space_capabilities()
        retained = list(selected)
        if 't2i' in installed:
            retained.extend(self.model_files(['t2i']))
        if 'accelerated' in installed:
            retained.append(LORA)
        return hardware.artifact_space_plan(
            self.layout.root, self.layout.models, selected, retained=retained,
            runtime_ready=self.runtime_ready(), runtime_dir=self.layout.shared, verify=self.verify_space_cache,
            capabilities=capabilities, installed_capabilities=installed)

    def artifact_route(self, artifact):
        if hf_override() is not None:
            return None
        root = config_root()
        policy = load_policy(root)
        paths = source_paths(artifact)
        sources = ('modelscope',) if hub_offline() else ('modelscope', 'huggingface')
        candidates = []
        seen = set()
        for name in sources:
            for index, endpoint in enumerate((ORIGINS[name], *policy.mirrors.get(name, ()))):
                url = endpoint.rstrip('/') + paths[name]
                if url in seen:
                    continue
                seen.add(url)
                candidates.append(ArtifactSource(name, url, mirror=index > 0))
        return ArtifactRoute(root, candidates, artifact.size, policy=policy, error_path=artifact.path)

    def select_profile(self) -> None:
        self.profile = MemoryProfile.for_device(self.check_device().vram_mb)

    def launch_args(self, gpu):
        if MemoryProfile.for_device(gpu.vram_mb) != self.profile:
            raise local_error('local_model_runtime')
        return self.profile.vram_args
