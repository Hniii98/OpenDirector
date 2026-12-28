"""Bind image recipes to independent ComfyUI installations and servers."""
from opendirector.local_comfyui.image_base import ComfyImageManager, FixedImageInstaller, FixedImageManager
from opendirector.local_comfyui.installer import _read_json
from opendirector.local_comfyui.models import h3_image, moss, qwen_image


class H3ImageInstaller(FixedImageInstaller):
    model = h3_image


class QwenImageInstaller(FixedImageInstaller):
    model = qwen_image


class MossManager(ComfyImageManager):
    model = moss
    installer_type = moss.MossInstaller
    extra_args_env = moss.EXTRA_ARGS_ENV

    @property
    def memory_profile(self) -> str:
        return self.installer.profile.value

    @property
    def accelerated(self) -> bool:
        return _read_json(self.layout.state).get('accelerated', True) is True

    def local_capabilities(self):
        return moss.capabilities(self.accelerated, self.memory_profile)


class H3ImageManager(FixedImageManager):
    model = h3_image
    installer_type = H3ImageInstaller


class QwenImageManager(FixedImageManager):
    model = qwen_image
    installer_type = QwenImageInstaller
    start_timeout = qwen_image.START_TIMEOUT
