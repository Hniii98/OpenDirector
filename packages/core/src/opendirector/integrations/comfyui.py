"""Local generation through managed ComfyUI runtimes."""
from __future__ import annotations

import asyncio
import base64
import secrets
from io import BytesIO

import httpx
from PIL import Image

from opendirector.domain.projects import ProjectError
from opendirector.domain.providers.local_models import local_error
from opendirector.integrations.reference_inputs import generation_references
from opendirector.local_comfyui.models import h3_image, moss, qwen_image
from opendirector.local_comfyui.image_runtime import H3ImageManager, MossManager, QwenImageManager
from opendirector.local_comfyui.client import ComfyUIClient
from opendirector.local_comfyui.errors import ComfyUIError
from opendirector.local_comfyui.models.h3_lite import H3LiteManager


def _decode_frame(data_uri: str, index: int) -> tuple[str, bytes]:
    header, payload = data_uri.split(',', 1)
    mime = header.removeprefix('data:').split(';', 1)[0]
    suffix = mime.split('/')[1].replace('jpeg', 'jpg')
    return f'frame_{index}.{suffix}', base64.b64decode(payload)


class _ComfyGeneration:
    store: object

    def prepare_inputs(self, project_id, node, config, *, complete=True):
        prepared = generation_references(self.store, {**node, 'projectId': project_id}, config, complete=complete)
        return {'profile': prepared['rules']['profile'], 'references': prepared['manifest']}

    async def resume_result(self, config, suffix, url):
        raise ProjectError('本地生成结果保存在本机，不能通过远端地址恢复。', 409, code='local_h3_resume')


class ComfyLocalGeneration(_ComfyGeneration):
    """Video adapter for the managed local H3 runtime."""

    def __init__(self, store, transport=None, poll_interval=3, manager: H3LiteManager | None = None,
                 client_factory=None):
        self.store, self.transport, self.poll_interval = store, transport, poll_interval
        self.manager = manager or H3LiteManager()
        self.client_factory = client_factory

    def _require_installed(self):
        if not self.manager.status()['installed']:
            raise ProjectError('本地 H3 运行时尚未安装。', 409, code='local_h3_not_installed')

    def _client(self) -> ComfyUIClient:
        try:
            return self.client_factory(self.manager) if self.client_factory else self.manager.client()
        except LookupError:
            raise ProjectError('本地 H3 运行时尚未启动。', 409, code='local_h3_not_running') from None

    def validate(self, kind, config):
        if kind != 'video':
            raise ProjectError('本地 H3 只用于视频生成。', 409, code='local_h3_kind')
        try:
            with self.manager.runtime_access():
                self._require_installed()
        except ComfyUIError as error:
            raise ProjectError(str(error), 409, code=error.code) from None

    def _frames(self, prepared: dict):
        images = prepared.get('images') or []
        roles = prepared.get('imageRoles') or []
        first = last = None
        for index, (uri, role) in enumerate(zip(images, roles or ['first_frame'] * len(images)), 1):
            frame = _decode_frame(uri, index)
            if role == 'last_frame':
                last = last or frame
            elif first is None:
                first = frame
        return first, last

    async def generate(self, config, task, submitted, *, result_ready=None):
        try:
            with self.manager.runtime_access():
                self._require_installed()
                return await self._generate(config, task, submitted)
        except ComfyUIError as error:
            raise ProjectError(str(error), error.status, code=error.code) from None

    async def _generate(self, config, task, submitted):
        prepared = await asyncio.to_thread(generation_references, self.store, task, config)
        parameters = task['parameters']
        size = str(parameters.get('size') or '').lower()
        width, height = (int(part) for part in size.split('x', 1)) if 'x' in size else (864, 480)
        mode = task.get('videoMode', 'first_frame')
        external_id = task.get('externalTaskId')
        try:
            await asyncio.to_thread(self.manager.start)
            if mode == 'reference':
                references = [self._decode(uri, index)
                              for index, uri in enumerate((prepared.get('images') or [])[:9], 1)]
                result = await self.manager.generate(
                    prepared['prompt'], width=width, height=height,
                    seconds=float(parameters.get('duration') or 5.0),
                    seed=parameters.get('seed'), turbo=bool(parameters.get('turbo', True)),
                    steps=parameters.get('steps'), mode='reference', reference_images=references,
                    on_submitted=None if external_id else submitted, poll=self.poll_interval,
                    client=self._client(), resume_prompt_id=external_id)
            else:
                first, last = self._frames(prepared)
                result = await self.manager.generate(
                    prepared['prompt'], width=width, height=height,
                    seconds=float(parameters.get('duration') or 5.0),
                    seed=parameters.get('seed'), turbo=bool(parameters.get('turbo', True)),
                    steps=parameters.get('steps'), first_frame=first, last_frame=last,
                    on_submitted=None if external_id else submitted, poll=self.poll_interval,
                    client=self._client(), resume_prompt_id=external_id)
        except ComfyUIError as error:
            raise ProjectError(str(error), 502, code=error.code) from None
        return 'mp4', result['data']

    @staticmethod
    def _decode(uri: str, index: int) -> tuple[str, bytes]:
        name, data = _decode_frame(uri, index)
        return name, data

    async def cancel(self, config, external_id):
        if not external_id:
            return 'not-ready'
        try:
            return 'accepted' if await self._client().cancel(external_id) else 'not-ready'
        except (ComfyUIError, LookupError, ProjectError):
            return 'not-ready'


def comfy_image_sampling(config):
    for model in (h3_image, qwen_image):
        if config['modelId'] == model.MODEL_ID:
            return model.sampling()
    capabilities = config['localCapabilities']
    profile = next((name for name in moss.PROFILES if name in capabilities), 'bf16')
    return moss.sampling('accelerated' in capabilities, profile)


def comfy_image_sampling_matches(config, parameters):
    frozen = {key: value for key, value in parameters.items() if key not in {'size', 'seed'}}
    return frozen == comfy_image_sampling(config)


def _image_error(code, status=409):
    return ProjectError(str(ComfyUIError(code)), status, code=code)


def _verify_png(data, size):
    try:
        with Image.open(BytesIO(data), formats=['PNG']) as image:
            if image.size != size:
                raise _image_error('local_moss_output', 502)
            image.verify()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise _image_error('local_moss_output', 502) from None


class _ComfyImageGeneration(_ComfyGeneration):
    manager_type: type
    model_id: str
    mode_error: str
    generation_error: str

    def __init__(self, store, poll_interval=3):
        self.store = store
        self.poll_interval = poll_interval
        self.manager = self.manager_type()

    def _client(self, config):
        try:
            client = self.manager.client()
        except LookupError:
            raise local_error('local_model_stopped') from None
        capabilities = self._capabilities()
        if client.base_url != config['url'] or capabilities != config['localCapabilities']:
            raise _image_error(self.mode_error)
        return client

    def validate(self, kind, config):
        if kind != 'image' or config['modelId'] != self.model_id or 't2i' not in config.get('localCapabilities', []):
            raise local_error('local_model_recipe')
        self._client(config)

    async def generate(self, config, task, submitted, *, result_ready=None):
        params = task['parameters']
        if not comfy_image_sampling_matches(config, params):
            raise _image_error(self.mode_error)
        width, height = map(int, params['size'].split('x'))
        prompt_id = task.get('externalTaskId')
        client = await asyncio.to_thread(self._client, config)
        try:
            if not prompt_id:
                prepared = await asyncio.to_thread(generation_references, self.store, task, config)
                graph = await self._graph(client, prepared, width, height, params)
                prompt_id = await client.queue_prompt(graph, task['id'])
                await submitted(prompt_id)
            entry = await client.wait(prompt_id, poll=self.poll_interval)
            images = [image for output in entry['outputs'].values() for image in output.get('images', [])
                      if image.get('type') == 'output']
            if len(images) != 1:
                raise _image_error('local_moss_output', 502)
            data = await client.view(images[0]['filename'], images[0].get('subfolder', ''))
        except ComfyUIError as error:
            if error.code == 'local_h3_prompt':
                raise ProjectError(str(error), 502, code=error.code) from None
            raise _image_error(self.generation_error, 502) from error
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise _image_error(self.generation_error, 502) from error
        await asyncio.to_thread(_verify_png, data, (width, height))
        return 'png', data

    async def cancel(self, config, external_id):
        if not external_id:
            return 'not-ready'
        try:
            client = await asyncio.to_thread(self._client, config)
            return 'accepted' if await client.cancel(external_id) else 'not-ready'
        except (ComfyUIError, ProjectError, httpx.HTTPError):
            return 'not-ready'


class ComfyMossGeneration(_ComfyImageGeneration):
    manager_type = MossManager
    model_id = moss.MODEL_ID
    mode_error = 'local_moss_mode'
    generation_error = 'local_moss_generation'

    def _capabilities(self):
        return moss.capabilities(self.manager.accelerated, self.manager.memory_profile)

    async def _graph(self, client, prepared, width, height, params):
        return moss.workflow(prepared['prompt'], width, height, params['seed'],
                             'imageAdapterId' in params, params['memoryProfile'])


class _ComfyReferenceImageGeneration(_ComfyImageGeneration):
    mode_error = 'local_image_mode'
    generation_error = 'local_image_generation'

    def _capabilities(self):
        return self.manager.local_capabilities()

    async def _graph(self, client, prepared, width, height, params):
        images = []
        prefix = secrets.token_hex(16)
        for index, uri in enumerate(prepared['images'], 1):
            name, data = _decode_frame(uri, index)
            images.append(await client.upload_image(f'{prefix}_{name}', data))
        return self.manager.model.workflow(prepared['prompt'], width, height, params['seed'], images)


class ComfyH3ImageGeneration(_ComfyReferenceImageGeneration):
    manager_type = H3ImageManager
    model_id = h3_image.MODEL_ID


class ComfyQwenImageGeneration(_ComfyReferenceImageGeneration):
    manager_type = QwenImageManager
    model_id = qwen_image.MODEL_ID
