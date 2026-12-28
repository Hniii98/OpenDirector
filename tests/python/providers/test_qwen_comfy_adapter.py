import json
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from generation_helpers import command, new_project, settled
from test_creation_generation_service import anyio_backend  # noqa: F401
from opendirector.agent.tools import AgentTools
from opendirector.application.creation.creation_generation import CreationGeneration
from opendirector.application.media_tools.creation_tool_assets import CreationToolAssets
from opendirector.application.providers.local_engines import LocalEngines, QwenImageEngine
from opendirector.domain.input_rules import input_rules
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.model_configs import ModelConfigs
from opendirector.integrations.reference_inputs import generation_references
from opendirector.local_comfyui.models import qwen_image
from opendirector.local_comfyui.client import ComfyUIClient

pytestmark = pytest.mark.cpu
URL = 'http://127.0.0.1:18488'


@pytest.fixture(autouse=True)
def isolated_qwen_env(tmp_path, isolate_host_runtime_env):
    isolate_host_runtime_env(tmp_path, models_root=tmp_path / 'models-root')


def png(color, size=(64, 64)):
    output = BytesIO()
    Image.new('RGB', size, color).save(output, 'PNG')
    return output.getvalue()


def save(configs, url=URL, capabilities=('t2i', 'i2i')):
    return configs.save('image', url, qwen_image.MODEL_ID, '', protocol='comfyui',
                        connection_type='self_hosted', local_capabilities=list(capabilities))


def test_qwen_comfy_is_a_managed_profile_distinct_from_omni(tmp_path):
    configs = ModelConfigs(new_project(tmp_path)[0].local.repository)
    with pytest.raises(ProjectError) as rejected:
        save(configs, 'http://remote.example:8188')
    assert rejected.value.code == 'local_model_recipe'
    with pytest.raises(ProjectError) as rejected:
        save(configs, capabilities=['t2i'])
    assert rejected.value.code == 'local_model_managed'
    rules = save(configs)['inputRules']
    assert rules['profile'] == 'comfyui-qwen-image'
    assert rules['maxImages'] == 10
    assert rules['allowedKinds'] == ['text', 'image']
    assert {'aspectRatio': '16:9', 'size': '2752x1536'} in rules['imageOutputs']
    omni = input_rules(dict(kind='image', modelId=qwen_image.MODEL_ID, url=URL,
                            protocol='openai', connectionType='self_hosted'))
    assert omni['profile'] == 'vllm-omni-qwen-image' and omni['maxImages'] == 4


@pytest.mark.anyio
async def test_qwen_comfy_canvas_and_agent_preserve_generation_and_edit(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path / 'engines'))
    project = new_project(tmp_path)
    store, pid, session = project
    configs = ModelConfigs(store.local.repository)
    config = save(configs)
    generation = CreationGeneration(store, configs)
    manager = generation.provider.comfy_qwen.manager
    host = SimpleNamespace(device={'platform': 'Windows', 'arch': 'AMD64'}, configs=configs, busy=lambda _: False)
    generation.local_engines = LocalEngines(QwenImageEngine(manager, host))
    assets = CreationToolAssets(store)
    sources = [png('blue'), png('green')]
    refs = [assets.import_file(pid, str(uuid4()), f'private-{i}.png', data, session)['id']
            for i, data in enumerate(sources)]
    output = png('red', (1024, 1024))
    uploads, graphs, views = [], [], []

    def handle(request):
        if request.url.path == '/upload/image':
            assert sources[len(uploads)] in request.content
            uploads.append(f'image-{len(uploads)}.png')
            return httpx.Response(200, json={'name': uploads[-1]})
        if request.url.path == '/prompt':
            graphs.append(json.loads(request.content)['prompt'])
            return httpx.Response(200, json={'prompt_id': f'job-{len(graphs)}'})
        job_id = f'job-{len(graphs)}'
        if request.url.path == f'/history/{job_id}':
            images = [dict(type='output', filename='output.png')]
            return httpx.Response(200, json={job_id: {'status': {'completed': True}, 'outputs': {'13': {'images': images}}}})
        assert request.url.path == '/view'
        views.append(job_id)
        if job_id == 'job-2' and views.count(job_id) == 1:
            return httpx.Response(200, content=png('red', (256, 256)))
        return httpx.Response(200, content=output)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        manager.client = lambda: ComfyUIClient(URL, client=http)
        rejected = command(project, config, parameters={'size': '1025x1025'})
        assert (await generation.execute(rejected, session=session)).status == 'rejected'
        extra = [assets.import_file(pid, str(uuid4()), f'extra-{i}.png', png((i, 0, 0)), session)['id']
                 for i in range(9)]
        too_many = command(project, config, prompt='Combine', references=refs + extra)
        assert (await generation.execute(too_many, session=session)).status == 'rejected'
        assert not store.snapshot(pid).jobs and not uploads and not graphs
        request = command(project, config, prompt='A red mug')
        assert (await generation.execute(request, session=session)).status == 'accepted'
        await settled(generation)
        edit = command(project, config, references=refs, prompt='Change the color')
        args = edit.model_dump(mode='json', include={'type', 'payload', 'expectedVersions'})
        receipt = await AgentTools(store, generation, configs).execute(
            pid, uuid4(), session, 'generate', 'execute_command', args, [], None)
        assert receipt['status'] == 'accepted', receipt
        await settled(generation)
        failed = store.snapshot(pid).jobs[-1]
        assert failed.status == 'failed' and failed.recovery == 'remote' and failed.asset is None
        await generation.recover(pid, str(failed.id))
        await settled(generation)
        await generation.close()

    snapshot = store.snapshot(pid)
    assert len(snapshot.jobs) == len(graphs) == 2
    assert views == ['job-1', 'job-2', 'job-2']
    for job in snapshot.jobs:
        assert job.status == 'succeeded' and job.adopted, job.errorDetails
        assert job.inputSnapshot.model.localRecipeId == 'comfyui-qwen-image-21-turbo'
        assert job.adapterParameters['revision'] == qwen_image.REVISION
        assert job.adapterParameters['sigmas'] == list(qwen_image.SIGMAS)
        assert job.execution.size == '1024x1024' and job.execution.numInferenceSteps == 8
        assert assets.read_bytes(pid, job.asset.assetId, local=False) == output
    text, edit = [next(n['inputs'] for n in graph.values() if n['class_type'] == 'TextEncodeQwenImage21')
                  for graph in graphs]
    assert text['prompt'] == 'A red mug' and 'images.image_1' not in text
    assert edit['prompt'] == 'Change the color'
    assert len(uploads) == 2
    for i, filename in enumerate(uploads, 1):
        key, slot = edit[f'images.image_{i}']
        assert slot == 0 and graphs[1][key]['inputs']['image'] == filename

    task = generation.task(snapshot.jobs[-1])
    task['promptContent'] = [dict(type='reference', assetId=refs[1], name='second'),
                             dict(type='text', text=' onto '), dict(type='reference', assetId=refs[0], name='first')]
    assert generation_references(generation.store, task, config)['prompt'] == '<image2> onto <image1>'
