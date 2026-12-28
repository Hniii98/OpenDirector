import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from filelock import FileLock
from PIL import Image

from generation_helpers import command, new_project, settled
from test_creation_canvas_service import image_material
from test_creation_generation_service import anyio_backend  # noqa: F401
from opendirector import local_hardware
from opendirector.agent.tools import AgentTools
from opendirector.application.creation.creation_generation import CreationGeneration
from opendirector.application.providers.local_engines import H3ImageEngine, LocalEngines
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.model_configs import ModelConfigs
from opendirector.local_comfyui import catalog, supervisor
from opendirector.local_comfyui.client import ComfyUIClient
from opendirector.local_comfyui.errors import ComfyUIError
from opendirector.local_comfyui.image_runtime import H3ImageManager, MossManager, QwenImageManager
from opendirector.local_comfyui.installer import ComfyUIInstaller, MSVC_LIBRARIES, runtime_lock_path
from opendirector.local_comfyui.models import h3_image, h3_lite, moss, qwen_image
from opendirector.local_comfyui.models.h3_lite import H3LiteInstaller, H3LiteManager
from opendirector.local_comfyui.supervisor import Supervisor


pytestmark = pytest.mark.cpu


@pytest.fixture(autouse=True)
def isolated_comfy_shared_env(tmp_path, isolate_host_runtime_env):
    isolate_host_runtime_env(tmp_path, models_root=tmp_path / 'models-root')


def test_existing_windows_deployments_reopen_without_downloading(tmp_path, monkeypatch):
    weights = tmp_path / 'weights'
    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='AMD64', memory_bytes=64 << 30))
    monkeypatch.setenv('HF_HUB_CACHE', str(weights))
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.delenv('OPENDIRECTOR_LOCAL_H3_ROOT', raising=False)
    monkeypatch.delenv('OPENDIRECTOR_LOCAL_H3_PORT', raising=False)
    monkeypatch.setattr(ComfyUIInstaller, 'platform_ok', True)

    saved_root = tmp_path / 'OpenDirector' / 'local-h3-root.json'
    saved_root.parent.mkdir()
    saved_root.write_text(json.dumps({'root': str(tmp_path / 'moved-video')}), encoding='utf-8')
    runtime = tmp_path / 'engines' / 'comfyui-nvidia-0.49.0-e9b0c0ca2cb1'
    portable = runtime / 'portable-0.49.0'
    source = portable / 'ComfyUI'
    source.mkdir(parents=True)
    (source / 'main.py').touch()
    (source / 'comfyui_version.py').write_text('__version__ = "0.49.0"', encoding='utf-8')
    python = portable / 'python_embeded' / 'python.exe'
    python.parent.mkdir()
    python.touch()
    for name in MSVC_LIBRARIES:
        python.with_name(name).touch()
    (portable / 'ready').touch()
    lock = runtime.parent / '.comfyui-portable-0.49.0.lock'
    lock.touch()

    def cache(item):
        data = item.path.encode()
        path = weights / item.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return catalog.Artifact(item.path, len(data), hashlib.sha256(data).hexdigest())

    video = catalog.Capability('t2v', (cache(h3_lite.FRAME_MODEL),))
    monkeypatch.setattr(h3_lite, 'COMMON_ARTIFACTS', ())
    monkeypatch.setattr(h3_lite, 'CAPABILITIES', (video, *h3_lite.CAPABILITIES[1:]))
    monkeypatch.setattr(moss, 'ARTIFACTS', (cache(moss.DIFFUSION), moss.LORA))
    for model in (h3_image, qwen_image):
        monkeypatch.setattr(model, 'ARTIFACTS', (cache(model.DIFFUSION),))

    def unexpected_download(*args, **kwargs):
        pytest.fail('A verified Windows deployment should not contact a download source')

    monkeypatch.setattr(ComfyUIInstaller, '_from_source', unexpected_download)
    deployments = [
        (H3LiteManager, 'moved-video', 18188, 't2v', h3_lite.FRAME_MODEL),
        (MossManager, 'local-moss-sft', 18288, 't2i', moss.DIFFUSION),
        (H3ImageManager, 'local-minimax-image', 18388, 'i2i', h3_image.DIFFUSION),
        (QwenImageManager, 'local-qwen-image-21-turbo', 18488, 't2i', qwen_image.DIFFUSION),
    ]
    for manager_type, folder, port, capability, weight in deployments:
        root = tmp_path / folder
        root.mkdir()
        state = {'enabledCapabilities': [capability]}
        if manager_type is MossManager:
            state.update(memoryProfile='bf16', accelerated=False)
        (root / 'state.json').write_text(json.dumps(state), encoding='utf-8')
        manager = manager_type()
        assert manager.root == root and manager.supervisor.port == port
        assert manager.layout.python == python and manager.layout.models == weights
        assert runtime_lock_path(manager.layout) == lock
        assert manager.installer.ensure_runtime() == '0.49.0'
        assert manager.installer.ensure_models(capabilities=[capability]) == {weight.path: 'reused'}
        status = manager.installer.status()
        assert status.installed
        assert [name for name, ready in status.capabilities.items() if ready] == [capability]

    monkeypatch.setenv('OPENDIRECTOR_LOCAL_H3_PORT', '19001')
    assert H3LiteManager().supervisor.port == 19001
    assert [manager().supervisor.port for manager, *_ in deployments[1:]] == [18288, 18388, 18488]
    assert not MossManager().accelerated
    QwenImageManager().installer.uninstall(models=True, framework=True)
    assert not (weights / qwen_image.DIFFUSION.path).exists()
    for manager_type, *_ in deployments[:-1]:
        assert manager_type().installer.status().installed


def test_concurrent_comfy_preparation_and_independent_removal(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_H3_ROOT', str(tmp_path / 'video'))
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'weights'))
    monkeypatch.setattr(ComfyUIInstaller, 'platform_ok', True)
    managers = [H3LiteManager(), MossManager(), H3ImageManager(), QwenImageManager()]
    calls = []

    def source(self):
        calls.append('checkout')
        self.layout.source.mkdir(parents=True, exist_ok=True)
        (self.layout.source / 'main.py').touch()
        (self.layout.source / 'comfyui_version.py').write_text(f'__version__ = "{catalog.COMFYUI_VERSION}"')
        return catalog.COMFYUI_VERSION

    def env(self):
        calls.append('env')
        self.layout.python.parent.mkdir(parents=True, exist_ok=True)
        self.layout.python.touch()
        for name in MSVC_LIBRARIES:
            self.layout.python.with_name(name).touch()
        (self.layout.portable / 'ready').touch()

    monkeypatch.setattr(ComfyUIInstaller, 'ensure_source', source)
    monkeypatch.setattr(ComfyUIInstaller, 'ensure_env', env)
    monkeypatch.setattr(ComfyUIInstaller, 'ensure_models', lambda *a, **kw: None)
    monkeypatch.setattr('opendirector.local_comfyui.installer.require_space', lambda *args: None)
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(manager.installer.install, accept_license=True, capabilities=[cap])
                for manager, cap in zip(managers, ['t2v', 't2i', 'i2i', 't2i'])]
        assert all(job.result().env_ready for job in jobs)
    assert calls == ['checkout', 'env']
    assert len({m.layout.python for m in managers}) == 1
    assert len({m.layout.user for m in managers}) == 4
    temporary_dirs = {m.layout.temporary_env()['TEMP'] for m in managers}
    assert len(temporary_dirs) == 4
    for original in managers:
        reopened = type(original)()
        assert reopened.layout.python == original.layout.python
        assert reopened.installer.runtime_ready()
    plan = managers[2].installer.space_plan(h3_image.ARTIFACTS)
    assert plan['runtime']['ready'] and plan['totals']['newDownloadBytes'] == 40_859_641_994
    managers[0].installer.uninstall(framework=True)
    assert managers[0].installer._enabled_capabilities() == set()
    assert managers[1].installer.runtime_ready()
    assert managers[2].installer._enabled_capabilities() == {'i2i'}
    assert managers[3].installer._enabled_capabilities() == {'t2i'}
    assert managers[3].layout.models == managers[2].layout.models
    managers[1].layout.python.with_name(MSVC_LIBRARIES[0]).unlink()
    peer_weight = managers[1].layout.models / 'retained.safetensors'
    peer_weight.parent.mkdir(parents=True, exist_ok=True)
    peer_weight.write_bytes(b'preserved')
    for active in ([41], None):
        monkeypatch.setattr(Supervisor, 'pids_in', staticmethod(lambda path: active))
        with pytest.raises(ProjectError) as damaged:
            managers[2].installer.install(accept_license=True, capabilities=['t2i'])
        assert damaged.value.code == 'local_runtime_in_use'
        assert calls == ['checkout', 'env']
    monkeypatch.setattr(Supervisor, 'pids_in', staticmethod(lambda path: []))
    managers[2].installer.install(accept_license=True, capabilities=['t2i'])
    assert MossManager().installer.install(accept_license=True, capabilities=['t2i']).env_ready
    assert calls == ['checkout', 'env'] * 2
    assert peer_weight.read_bytes() == b'preserved'
    original_python = managers[1].layout.python
    monkeypatch.setattr(catalog, 'COMFYUI_VERSION', '99.0.0')
    assert H3ImageManager().layout.runtime != managers[2].layout.runtime
    assert original_python.exists()


def test_stale_image_port_cannot_adopt_another_recipe(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path))
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'weights'))
    image, other = H3ImageManager(), MossManager()
    image.layout.ensure()
    image.layout.runtime_state.write_text(json.dumps({
        'pid': 36, 'port': 18388, 'models': str(image.layout.models),
    }))
    args = [str(image.layout.source / 'main.py'), '--models-directory', str(image.layout.models),
            '--user-directory', str(other.layout.user)]
    monkeypatch.setattr(httpx, 'get', lambda *a, **kw: httpx.Response(200, json={'system': {'argv': args}}))
    monkeypatch.setattr(supervisor, '_pid_on_port', lambda _: 36)
    assert image.supervisor.running() is None
    args[-1] = str(image.layout.user)
    assert image.supervisor.running().pid == 36


def test_arm64_supervisor_does_not_adopt_legacy_x64_or_other_runtime_entrypoint(tmp_path, monkeypatch):
    from pathlib import Path
    from opendirector.local_comfyui import supervisor as supervisor_module

    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'appdata'))
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path / 'models-root'))
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'weights'))
    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='ARM64', memory_bytes=64 << 30))
    monkeypatch.setattr(local_hardware, 'nvidia_gpus', lambda: ())

    explicit_root = tmp_path / 'legacy-h3'
    manager = H3LiteManager(explicit_root)
    manager.layout.ensure()
    manager.layout.runtime.mkdir(parents=True, exist_ok=True)
    manager.layout.source.mkdir(parents=True, exist_ok=True)
    (manager.layout.source / 'main.py').touch()
    manager.layout.python.parent.mkdir(parents=True, exist_ok=True)
    manager.layout.python.touch()
    legacy_main = explicit_root / 'runtime' / f'portable-{catalog.COMFYUI_VERSION}' / 'ComfyUI' / 'main.py'
    other_shared_main = (
        tmp_path / 'models-root' / 'engines' / f'comfyui-nvidia-{catalog.COMFYUI_VERSION}-{catalog.PORTABLE_X64.sha256[:12]}'
        / f'portable-{catalog.COMFYUI_VERSION}' / 'ComfyUI' / 'main.py'
    )
    legacy_state = json.dumps({
        'pid': 77, 'port': 18188, 'models': str(manager.layout.models),
    })
    entry_state = json.dumps({
        'pid': 77, 'port': 18188, 'models': str(manager.layout.models), 'entry': str(other_shared_main.resolve()),
    })
    monkeypatch.setattr(supervisor_module, '_pid_on_port', lambda port: 77 if port == 18188 else 0)
    monkeypatch.setattr(supervisor_module, '_port_available', lambda port: port != 18188)
    monkeypatch.setattr(supervisor_module, '_guard_child', lambda _proc: None)

    for state_payload, foreign_main in ((legacy_state, legacy_main), (entry_state, other_shared_main)):
        current_manager = H3LiteManager(explicit_root)
        current_manager.layout.runtime_state.write_text(state_payload, encoding='utf-8')
        foreign_argv = [
            str(foreign_main),
            '--models-directory', str(current_manager.layout.models),
            '--user-directory', str(current_manager.layout.user),
        ]
        launched = []

        def fake_get(url, foreign_argv=foreign_argv, launched=launched, **kw):
            if url == 'http://127.0.0.1:18188/system_stats':
                return httpx.Response(200, json={'system': {'argv': foreign_argv}})
            if url == 'http://127.0.0.1:18189/system_stats' and launched:
                return httpx.Response(200, json={'system': {'argv': launched[0][2:]}})
            raise httpx.ConnectError('closed')

        monkeypatch.setattr(httpx, 'get', fake_get)
        assert current_manager.supervisor.running() is None

        class FakeProcess:
            pid = 8888

            def poll(self):
                return None

        monkeypatch.setattr(current_manager.installer, 'status', lambda *a, **kw: SimpleNamespace(installed=True))
        monkeypatch.setattr(
            supervisor_module.subprocess, 'Popen',
            lambda args, launched=launched, **kw: (launched.append(args), FakeProcess())[1],
        )
        monkeypatch.setattr(current_manager.supervisor, '_watch_exit', lambda _proc: None)
        started = current_manager.start()
        assert started.pid == 8888
        assert started.port == 18189
        assert Path(launched[0][0]) == current_manager.layout.python
        assert Path(launched[0][2]) == current_manager.layout.source / 'main.py'
        assert current_manager.supervisor._ours(18189) is True
        assert current_manager.supervisor.running() == started
        assert current_manager.layout.runtime_state.read_text(encoding='utf-8') == state_payload

    hijacked_manager = H3LiteManager(explicit_root)
    hijacked_manager.layout.runtime_state.write_text(entry_state, encoding='utf-8')
    hijack_argv = [
        str(other_shared_main),
        '--models-directory', str(hijacked_manager.layout.models),
        '--user-directory', str(hijacked_manager.layout.user),
    ]
    monkeypatch.setattr(
        httpx, 'get',
        lambda url, **kw: httpx.Response(200, json={'system': {'argv': hijack_argv}}),
    )

    class ExitingProcess:
        pid = 9999
        polls = 0

        def poll(self):
            self.polls += 1
            return None if self.polls <= 2 else 1

    monkeypatch.setattr(hijacked_manager.installer, 'status', lambda *a, **kw: SimpleNamespace(installed=True))
    monkeypatch.setattr(supervisor_module.subprocess, 'Popen', lambda args, **kw: ExitingProcess())
    monkeypatch.setattr(hijacked_manager.supervisor, '_watch_exit', lambda _proc: None)
    monkeypatch.setattr(hijacked_manager.installer.cancel, 'wait', lambda _s: None)
    with pytest.raises(ComfyUIError) as failed:
        hijacked_manager.start()
    assert failed.value.code == 'local_h3_start'
    assert hijacked_manager.supervisor.running() is None
    assert hijacked_manager.layout.runtime_state.read_text(encoding='utf-8') == entry_state


def test_standalone_port_reuse_by_unrelated_process_is_foreign_and_probes_once(tmp_path, monkeypatch):
    from opendirector.local_comfyui import supervisor as supervisor_module

    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='AMD64', memory_bytes=64 << 30,
    ))
    root = tmp_path / 'standalone-h3'
    portable = root / 'runtime' / f'portable-{catalog.COMFYUI_VERSION}'
    (portable / 'ComfyUI').mkdir(parents=True)
    (portable / 'ComfyUI' / 'main.py').touch()
    manager = H3LiteManager(root)
    manager.layout.ensure()
    assert manager.layout.shared is None

    record = {
        'pid': 1111,
        'port': 18188,
        'startedAt': 1,
        'token': 'old-token',
        'models': str(manager.layout.models),
        'entry': str((manager.layout.source / 'main.py').resolve()),
    }
    payload = json.dumps(record)
    manager.layout.runtime_state.write_text(payload, encoding='utf-8')
    manager.supervisor._owned_state_path().write_text(payload, encoding='utf-8')
    manager.supervisor._owned_record = dict(record)

    urls = []
    terminated = []
    monkeypatch.setattr(
        httpx, 'get',
        lambda url, **kw: (urls.append(url), httpx.Response(200, json={'system': {'argv': ['C:/unrelated/app.py']}}))[1],
    )
    monkeypatch.setattr(supervisor_module, '_pid_on_port', lambda port: 2222 if port == 18188 else 0)
    monkeypatch.setattr(supervisor_module, '_terminate', terminated.append)
    monkeypatch.setattr(manager.supervisor, 'runtime_pids', lambda: [])
    monkeypatch.setattr(supervisor_module.Supervisor, 'pids_in', staticmethod(lambda _root: []))

    assert manager.supervisor._classify_record(record)[0] == 'foreign'
    urls.clear()
    assert manager.supervisor.has_foreign_activity() is False
    assert urls == ['http://127.0.0.1:18188/system_stats']
    urls.clear()
    assert manager.supervisor.running() is None
    assert urls == ['http://127.0.0.1:18188/system_stats']
    assert manager.shutdown() == 0
    assert terminated == []
    assert manager.layout.runtime_state.read_text(encoding='utf-8') == payload


def test_relocate_allows_sibling_prefix_listener_and_blocks_same_root_listener(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from opendirector.infrastructure.local_projects import LocalProjects
    from opendirector.local_comfyui import supervisor as supervisor_module
    from opendirector_api.main import create_app

    workspace = tmp_path / 'workspace'
    source_root = tmp_path / 'h3'
    sibling_root = tmp_path / 'h3-backup'
    target_root = tmp_path / 'h3-moved'
    target_root.mkdir()
    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='ARM64', memory_bytes=64 << 30,
    ))
    monkeypatch.setattr(local_hardware, 'nvidia_gpus', lambda: ())
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'weights'))
    h3_lite.save_root(source_root)
    manager = H3LiteManager()
    manager.layout.ensure()
    sentinel = source_root / 'sentinel.txt'
    sentinel.write_text('move-me', encoding='utf-8')
    legacy_payload = json.dumps({
        'pid': 77,
        'port': 18188,
        'startedAt': 1,
        'models': str(manager.layout.models),
    })
    manager.layout.runtime_state.write_text(legacy_payload, encoding='utf-8')

    same_root_argv = [
        str(source_root / 'runtime' / f'portable-{catalog.COMFYUI_VERSION}' / 'ComfyUI' / 'main.py'),
        '--listen', '127.0.0.1', '--port', '18188',
        '--models-directory', str(manager.layout.models),
        f'--user-directory={source_root / "user"}',
    ]
    sibling_argv = [
        str(sibling_root / 'runtime' / f'portable-{catalog.COMFYUI_VERSION}' / 'ComfyUI' / 'main.py'),
        '--listen', '127.0.0.1', '--port', '18188',
        '--models-directory', str(manager.layout.models),
        f'--user-directory={sibling_root / "user"}',
    ]
    monkeypatch.chdir(source_root)
    assert manager.supervisor._args_use_root(same_root_argv) is True
    assert manager.supervisor._args_use_root(sibling_argv) is False
    monkeypatch.chdir(tmp_path)

    active = {'argv': same_root_argv}

    def fake_get(url, **kw):
        if url == 'http://127.0.0.1:18188/system_stats':
            return httpx.Response(200, json={'system': {'argv': active['argv']}})
        raise httpx.ConnectError('closed')

    monkeypatch.setattr(httpx, 'get', fake_get)
    monkeypatch.setattr(supervisor_module, '_pid_on_port', lambda port: 77 if port == 18188 else 0)
    monkeypatch.setattr(supervisor_module.Supervisor, 'pids_in', staticmethod(lambda _root: []))
    monkeypatch.setattr(supervisor_module.Supervisor, 'runtime_pids', lambda self: [])

    with TestClient(create_app(LocalProjects(workspace)), headers={'X-OpenDirector-Request': '1'}) as client:
        blocked = client.put(
            f'/api/local-models/recipes/{h3_lite.RECIPE_ID}/root',
            json={'path': str(target_root), 'move': True},
        )
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()['code'] == 'local_model_busy'
        assert sentinel.read_text(encoding='utf-8') == 'move-me'
        assert h3_lite.saved_root() == source_root
        assert list(target_root.iterdir()) == []

        active['argv'] = sibling_argv
        moved = client.put(
            f'/api/local-models/recipes/{h3_lite.RECIPE_ID}/root',
            json={'path': str(target_root), 'move': True},
        )
        assert moved.status_code == 200, moved.text

    assert (target_root / 'sentinel.txt').read_text(encoding='utf-8') == 'move-me'
    assert h3_lite.saved_root() == target_root


@pytest.mark.anyio
async def test_comfy_image_edit_persists_graph_result(tmp_path):
    project = new_project(tmp_path)
    store, pid, session = project
    configs = ModelConfigs(store.local.repository)
    url = 'http://127.0.0.1:18388'
    config = configs.save('image', url, h3_image.MODEL_ID, '', protocol='comfyui',
                          connection_type='self_hosted', local_capabilities=['t2i', 'i2i'])
    manager = CreationGeneration(store, configs)
    adapter = manager.provider.comfy_image
    host = SimpleNamespace(device={'platform': 'Windows', 'arch': 'AMD64'}, configs=configs, busy=lambda _: False)
    manager.local_engines = LocalEngines(H3ImageEngine(adapter.manager, host))
    _, asset = image_material(project, 'car')
    assert config['inputRules']['maxImages'] > 0
    output = BytesIO()
    Image.new('RGB', (2048, 2048), 'red').save(output, 'PNG')
    requests = []

    def handle(request):
        requests.append(request.url.path)
        if request.url.path == '/upload/image':
            assert b'\x89PNG' in request.content
            return httpx.Response(200, json={'name': 'original.png'})
        if request.url.path == '/prompt':
            graph = json.loads(request.content)['prompt']
            if requests.count('/prompt') == 1:
                ref, slot = graph['4']['inputs']['images.image_1']
                assert graph[ref]['inputs']['image'] == 'original.png' and slot == 0
            else:
                assert 'images.image_1' not in graph['4']['inputs']
                assert graph['4']['inputs']['prompt'] == 'A red car'
            assert graph['6']['inputs']['steps'] == 6
            return httpx.Response(200, json={'prompt_id': 'edit'})
        if request.url.path == '/history/edit':
            return httpx.Response(200, json={'edit': {'status': {'completed': True},
                'outputs': {'8': {'images': [{'type': 'output', 'filename': 'result.png'}]}}}})
        return httpx.Response(200, content=output.getvalue())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter.manager.client = lambda: ComfyUIClient(url, client=client)
        request = command(project, config, references=[asset.id], prompt='Paint the car red')
        assert (await manager.execute(request, session=session)).status == 'accepted'
        await settled(manager)
        arguments = command(project, config, prompt='A red car').model_dump(
            mode='json', include={'type', 'payload', 'expectedVersions'})
        receipt = await AgentTools(store, manager, configs).execute(
            pid, uuid4(), session, 'generate', 'execute_command', arguments, [], None)
        assert receipt['status'] == 'accepted', receipt
        await settled(manager)
        await manager.close()
    edit, job = store.snapshot(pid).jobs
    assert edit.status == 'succeeded' and edit.adopted, edit.errorDetails
    assert job.status == 'succeeded', job.errorDetails
    assert job.inputSnapshot.model.localRecipeId == 'comfyui-h3-image'
    assert job.adopted and job.asset.assetId == store.snapshot(pid).assets[-1].id
    assert requests == ['/upload/image', '/prompt', '/history/edit', '/view', '/prompt', '/history/edit', '/view']


@pytest.mark.parametrize('private', [False, True])
def test_relocate_preserves_comfy_runtime_choice(tmp_path, monkeypatch, private):
    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='AMD64', memory_bytes=64 << 30))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'appdata'))
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'app'))
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_H3_ROOT', str(tmp_path / 'old'))
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'weights'))
    if private:
        H3LiteInstaller(tmp_path / 'old').layout.portable.mkdir(parents=True)
    manager = H3LiteManager()
    manager.layout.ensure()
    original = manager.layout.python
    original.parent.mkdir(parents=True, exist_ok=True)
    original.touch()
    target = tmp_path / 'new'
    manager.relocate(str(target))
    assert manager.layout.python.is_file()
    if private:
        assert manager.layout.shared is None
        assert manager.layout.python.is_relative_to(target)
    else:
        assert manager.layout.python == original == MossManager().layout.python


@pytest.mark.parametrize(('supported', 'code'), [(False, 'local_h3_platform'), (True, 'local_h3_not_installed')])
def test_fresh_shared_start_does_not_create_runtime(tmp_path, monkeypatch, supported, code):
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'data'))
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_H3_ROOT', str(tmp_path / 'video'))
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path / 'models'))
    monkeypatch.setattr(ComfyUIInstaller, 'platform_ok', supported)
    manager = H3LiteManager()
    assert manager.layout.shared and not manager.layout.runtime.exists()
    with pytest.raises(ComfyUIError) as error:
        manager.start()
    assert error.value.code == code
    assert not manager.layout.runtime.exists()


@pytest.fixture
def managed_comfy(tmp_path, monkeypatch):
    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='AMD64', memory_bytes=64 << 30))
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'weights'))
    manager = MossManager(tmp_path)
    manager.layout.ensure()
    monkeypatch.setattr(ComfyUIInstaller, 'platform_ok', True)
    monkeypatch.setattr(manager.installer, 'status', lambda: SimpleNamespace(installed=True))
    monkeypatch.setattr(manager.supervisor, 'runtime_pids', lambda: [])
    return manager


@pytest.mark.parametrize('action', ['stop', 'shutdown'])
@pytest.mark.parametrize('phase', ['preparing', 'starting', 'ready', 'reuse', 'adoption'])
def test_stop_interrupts_comfy_launch_without_publishing_a_dead_pid(managed_comfy, monkeypatch, action, phase):
    manager = managed_comfy
    runtime = manager.supervisor
    paused, resume = Event(), Event()
    spawned, killed = [], []
    listener = supervisor.Running(4222, runtime.port, 0)

    def launch(*args, **kwargs):
        pid = 4242 + len(spawned)
        spawned.append(pid)
        return SimpleNamespace(pid=pid, poll=lambda: 1 if pid in killed else None, wait=lambda timeout: 1)

    def pause():
        paused.set()
        assert resume.wait(5)

    def prepare():
        if phase == 'preparing':
            pause()
        return []

    def probe(port):
        ready = phase != 'starting' or resume.is_set()
        if phase != 'preparing':
            pause()
        return ready

    monkeypatch.setattr(runtime, 'running', lambda: listener if phase == 'reuse' and not paused.is_set() else None)
    monkeypatch.setattr(runtime, '_watch_exit', lambda process: None)
    monkeypatch.setattr(runtime, 'healthy', probe)
    monkeypatch.setattr(runtime, '_ours', lambda port: True)
    monkeypatch.setattr(supervisor, '_port_available', lambda port: phase != 'adoption' or resume.is_set())
    monkeypatch.setattr(supervisor, '_pid_on_port', lambda port: listener.pid)
    monkeypatch.setattr(supervisor, 'low_memory_args', prepare)
    monkeypatch.setattr(supervisor, '_guard_child', lambda process: None)
    monkeypatch.setattr(supervisor, '_terminate', killed.append)
    monkeypatch.setattr(supervisor.subprocess, 'Popen', launch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        start = pool.submit(runtime.start, timeout=10)
        try:
            assert paused.wait(5)
            assert pool.submit(getattr(manager, action)).result(timeout=3) == int(phase in {'starting', 'ready'})
        finally:
            resume.set()
        with pytest.raises(ComfyUIError) as stopped:
            start.result(timeout=3)
    assert stopped.value.code == 'local_h3_start'
    assert killed == spawned == ([4242] if phase in {'starting', 'ready'} else [])
    assert not manager.layout.runtime_state.exists()
    if action == 'stop':
        restarted = runtime.start()
        assert restarted.pid == spawned[-1] == json.loads(manager.layout.runtime_state.read_text())['pid']
        assert manager.shutdown() == 1
    assert manager.shutdown() == 0
    with pytest.raises(ComfyUIError):
        runtime.start()
    assert killed == spawned
    assert not manager.layout.runtime_state.exists()


@pytest.mark.parametrize('action', ['stop', 'shutdown'])
@pytest.mark.parametrize('known', [False, True])
def test_status_cannot_restore_a_stopped_listener(managed_comfy, monkeypatch, action, known):
    runtime = managed_comfy.supervisor
    paused, resume = Event(), Event()
    if known:
        runtime.layout.runtime_state.write_text(json.dumps({'pid': 4242, 'port': runtime.port}))

    def owner(port):
        if not paused.is_set():
            paused.set()
            assert resume.wait(5)
        return 4242

    killed = []
    monkeypatch.setattr(runtime, 'healthy', lambda port, timeout=2: not killed)
    monkeypatch.setattr(runtime, '_ours', lambda port: True)
    monkeypatch.setattr(supervisor, '_pid_on_port', owner)
    monkeypatch.setattr(supervisor, '_terminate', killed.append)
    with ThreadPoolExecutor(max_workers=2) as pool:
        status = pool.submit(runtime.running)
        try:
            assert paused.wait(5)
            pool.submit(getattr(managed_comfy, action)).result(timeout=3)
        finally:
            resume.set()
        assert status.result(timeout=3) is None
    assert killed == [4242]
    assert not managed_comfy.layout.runtime_state.exists()


def test_shutdown_interrupts_start_waiting_for_runtime_lock(managed_comfy, monkeypatch):
    waiting = Event()

    def status():
        waiting.set()
        return SimpleNamespace(installed=True)

    monkeypatch.setattr(managed_comfy.installer, 'status', status)
    monkeypatch.setattr(managed_comfy.supervisor, 'running', lambda: None)
    with ThreadPoolExecutor() as pool:
        with FileLock(str(runtime_lock_path(managed_comfy.layout))):
            start = pool.submit(managed_comfy.supervisor.start, timeout=10)
            assert waiting.wait(5)
            managed_comfy.shutdown()
            with pytest.raises(ComfyUIError) as stopped:
                start.result(timeout=3)
        assert stopped.value.code == 'local_h3_start'


def test_shutdown_retries_unresolved_listener_only_until_cleanup_succeeds(managed_comfy, monkeypatch):
    runtime = managed_comfy.supervisor
    killed = []
    monkeypatch.setattr(runtime, 'healthy', lambda port, timeout=2: not killed)
    monkeypatch.setattr(runtime, '_ours', lambda port: True)
    monkeypatch.setattr(supervisor, '_terminate', killed.append)
    monkeypatch.setattr(supervisor, '_pid_on_port', lambda port: 0)
    with pytest.raises(ComfyUIError) as unresolved:
        managed_comfy.shutdown()
    assert unresolved.value.code == 'local_model_busy'
    monkeypatch.setattr(supervisor, '_pid_on_port', lambda port: 4242)
    assert managed_comfy.shutdown() == 1
    assert killed == [4242]
    monkeypatch.setattr(runtime, 'running', lambda: pytest.fail('checked a replacement runtime'))
    assert managed_comfy.shutdown() == 0
    assert not managed_comfy.stop()


@pytest.mark.parametrize('stale', [False, True])
def test_delayed_status_cannot_replace_a_new_launch_token(managed_comfy, monkeypatch, stale):
    runtime = managed_comfy.supervisor
    state = runtime.layout.runtime_state
    if stale:
        state.write_text(json.dumps({'pid': 4123, 'port': runtime.port, 'token': 'previous-launch'}))
    monkeypatch.setattr(runtime, 'healthy', lambda port: True)
    monkeypatch.setattr(runtime, '_ours', lambda port: True)

    def owner(port):
        runtime._process = SimpleNamespace(pid=4242, poll=lambda: None)
        state.write_text(json.dumps({'pid': 4242, 'port': port, 'token': 'new-launch'}))
        return 4242

    monkeypatch.setattr(supervisor, '_pid_on_port', owner)
    runtime.running()
    assert json.loads(state.read_text())['token'] == 'new-launch'


@pytest.mark.parametrize('has_state', [False, True])
def test_shutdown_verifies_orphans_before_retiring_the_deployment(managed_comfy, monkeypatch, has_state):
    runtime = managed_comfy.supervisor
    state = runtime.layout.runtime_state
    if has_state:
        state.write_text(json.dumps({'pid': 4242, 'port': runtime.port + 1}))
    killed = []
    monkeypatch.setattr(runtime, 'healthy', lambda *args, **kwargs: False)
    monkeypatch.setattr(supervisor, '_terminate', lambda pid, **kwargs: killed.append(pid))
    monkeypatch.setattr(runtime, 'runtime_pids', lambda **kwargs: None)
    with pytest.raises(ComfyUIError) as unknown:
        managed_comfy.shutdown()
    assert unknown.value.code == 'local_model_busy'
    assert state.exists() == has_state
    assert not killed

    monkeypatch.setattr(runtime, 'runtime_pids', lambda **kwargs: [4242])
    with pytest.raises(ComfyUIError) as busy:
        managed_comfy.shutdown()
    assert busy.value.code == 'local_model_busy'
    assert killed == [4242]
    assert state.exists() == has_state

    observations = iter(([4242], []))
    monkeypatch.setattr(runtime, 'runtime_pids', lambda **kwargs: next(observations))
    assert managed_comfy.shutdown() == 1
    assert killed == [4242, 4242]
    assert not state.exists()
    assert managed_comfy.shutdown() == 0


def test_windows_shutdown_shares_one_deadline_for_kill_wait_and_enumeration(managed_comfy, monkeypatch):
    runtime = managed_comfy.supervisor
    clock = SimpleNamespace(now=10.0)
    budgets = []

    def spend(*, timeout):
        budgets.append(timeout)
        clock.now += 1

    def terminate(command, **kwargs):
        assert command == ['taskkill', '/PID', '4242', '/T', '/F']
        spend(timeout=kwargs['timeout'])

    def query(command, **kwargs):
        assert command[0] == 'powershell'
        def communicate(*, timeout):
            spend(timeout=timeout)
            return b'[]', None
        return SimpleNamespace(communicate=communicate)

    monkeypatch.setattr(supervisor, 'os', SimpleNamespace(name='nt', environ={}, getpid=lambda: 1234))
    monkeypatch.setattr(supervisor, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(supervisor, 'subprocess', SimpleNamespace(run=terminate, Popen=query, PIPE=-1, DEVNULL=-3))
    monkeypatch.delattr(runtime, 'runtime_pids')
    runtime._process = SimpleNamespace(pid=4242, poll=lambda: None, wait=spend)
    assert managed_comfy.shutdown(deadline=14) == 1
    assert budgets == [4, 3, 2]


@pytest.mark.parametrize('shared', [False, True])
def test_shutdown_only_targets_the_deployment_entry_and_user_directory(tmp_path, monkeypatch, shared):
    import os
    from pathlib import Path
    import subprocess
    import sys

    manager = MossManager(tmp_path / 'model root')
    layout = manager.layout
    layout.shared = tmp_path / 'shared runtime' if shared else None
    runtime = manager.supervisor
    monkeypatch.setattr(runtime, 'healthy', lambda *args, **kwargs: False)
    script = layout.source / 'main.py'
    unrelated = layout.root / 'tools' / 'main.py'
    for path in (script, unrelated):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("import time\nprint('ready', flush=True)\ntime.sleep(60)")

    python = Path(sys.base_prefix) / 'python.exe' if os.name == 'nt' else Path(sys.executable)
    if not python.is_file():
        python = Path(sys.executable)
    children = []

    def launch(path, user):
        child = subprocess.Popen([str(python), '-s', path, '--listen', '127.0.0.1', '--port',
                                  str(runtime.port + 1), '--user-directory', user],
                                 stdout=subprocess.PIPE, text=True)
        children.append(child)
        assert child.stdout.readline().strip() == 'ready'
        return child

    try:
        other = launch(unrelated, layout.user)
        sibling = launch(script, layout.user.with_name('user-other'))
        owned = launch(script, layout.user)

        def terminate(pid):
            assert pid == owned.pid
            owned.kill()
            owned.wait(timeout=5)

        monkeypatch.setattr(supervisor, '_terminate', terminate)
        assert manager.shutdown() == 1
        assert owned.poll() is not None
        assert other.poll() is None and sibling.poll() is None
    finally:
        for child in children:
            child.kill()
            child.wait(timeout=5)
            child.stdout.close()


def test_runtime_enumeration_failure_is_not_an_empty_deployment(managed_comfy, monkeypatch):
    monkeypatch.delattr(managed_comfy.supervisor, 'runtime_pids')
    monkeypatch.setattr(supervisor, '_command_output', lambda *args, **kwargs: '')
    monkeypatch.setattr(managed_comfy.supervisor, 'running', lambda: None)
    assert managed_comfy.supervisor.runtime_pids() is None
    with pytest.raises(ComfyUIError):
        managed_comfy.shutdown()
