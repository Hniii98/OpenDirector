import asyncio
import errno
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from generation_helpers import command, new_project, prepared, tasks
from legacy_fixtures import legacy_project
from opendirector.application.creation.creation_commands import CreationCommands
from opendirector.application.creation.creation_generation import CreationGeneration
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure import local_projects as local
from opendirector.infrastructure.app_settings import AppSettings
from opendirector.infrastructure.creation_projects import CreationProjects
from opendirector.infrastructure.local_projects import LocalProjects, read_json
from opendirector.infrastructure.model_configs import ModelConfigs
from opendirector.ports.dispatch import command_dispatcher
from opendirector.ports.gateway import gateway
from opendirector.wiring import InfrastructureGateway, configure_runtime
from opendirector_api.main import create_app
from project_paths import project_dir
from test_tool_tasks import png

pytestmark = pytest.mark.cpu


@pytest.fixture(autouse=True)
def _isolate_localappdata(tmp_path_factory, isolate_host_runtime_env):
    isolate_host_runtime_env(tmp_path_factory.mktemp('appdata'), hub_cache=False)


# App settings

def test_default_and_saved_settings_survive_application_restart(tmp_path):
    headers = {'X-OpenDirector-Request': '1'}
    store = LocalProjects(tmp_path)
    with TestClient(create_app(store), headers=headers) as client:
        for engine in client.app.state.local_engines.engines:
            if hasattr(engine, 'manager'):
                assert tmp_path.resolve() in engine.manager.layout.root.resolve().parents
        assert client.get('/api/settings').json() == {'removeWatermark': True, 'generatedVideoMaxMiB': 256}
        assert not (store.state_dir / 'settings.json').exists()
        for value in (False, True, False):
            response = client.patch('/api/settings', json={'removeWatermark': value})
            assert response.status_code == 200
            assert response.json() == {'removeWatermark': value, 'generatedVideoMaxMiB': 256}
    with TestClient(create_app(LocalProjects(tmp_path)), headers=headers) as client:
        assert client.get('/api/settings').json() == {'removeWatermark': False, 'generatedVideoMaxMiB': 256}
    assert read_json(store.state_dir / 'settings.json') == {'version': 1, 'removeWatermark': False}
    assert not store.root.exists()


def test_isolated_app_shutdown_preserves_other_workspace_comfyui(tmp_path, monkeypatch):
    import subprocess
    import sys

    from opendirector import local_hardware
    from opendirector.local_comfyui import supervisor
    from opendirector.local_comfyui.models import h3_lite

    other_workspace = tmp_path / 'other-workspace'
    test_workspace = tmp_path / 'isolated-workspace'
    shared_h3_root = tmp_path / 'shared-h3-root'
    other_workspace.mkdir()
    test_workspace.mkdir()
    shared_h3_root.mkdir()
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path / 'desktop'))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(other_workspace))
    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='ARM64', memory_bytes=64 << 30,
    ))
    h3_lite.save_root(shared_h3_root)
    other_h3 = h3_lite.H3LiteManager()
    other_h3.layout.ensure()
    other_entry = (other_h3.layout.source / 'main.py').resolve()
    other_argv = [
        str(other_entry),
        '--models-directory', str(other_h3.layout.models),
        '--user-directory', str(other_h3.layout.user),
    ]

    class _Response:
        status_code = 200

        def json(self):
            return {'system': {'argv': other_argv}}

    def fake_get(url, timeout=2):
        if url == 'http://127.0.0.1:18188/system_stats':
            return _Response()
        raise supervisor.httpx.ConnectError('closed')

    monkeypatch.setattr(supervisor.httpx, 'get', fake_get)
    python_exe = Path(sys.base_prefix) / ('python.exe' if os.name == 'nt' else 'bin/python3')
    if not python_exe.is_file():
        python_exe = Path(sys.executable)
    proc = subprocess.Popen(
        [str(python_exe), '-c', 'import time; time.sleep(60)', '-s', *other_argv],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        monkeypatch.setattr(supervisor, '_pid_on_port', lambda port: proc.pid if port == 18188 else 0)
        entry_payload = json.dumps({
            'pid': proc.pid,
            'port': 18188,
            'startedAt': 1,
            'token': 'other-token',
            'models': str(other_h3.layout.models),
            'entry': str(other_entry),
        })
        other_h3.layout.runtime_state.write_text(entry_payload, encoding='utf-8')
        with TestClient(create_app(LocalProjects(test_workspace)), headers={'X-OpenDirector-Request': '1'}) as client:
            for engine in client.app.state.local_engines.engines:
                if hasattr(engine, 'manager') and engine.manager.layout.root != shared_h3_root:
                    assert test_workspace.resolve() in engine.manager.layout.root.resolve().parents
        assert proc.poll() is None
        assert other_h3.layout.runtime_state.read_text(encoding='utf-8') == entry_payload

        legacy_payload = json.dumps({
            'pid': proc.pid,
            'port': 18188,
            'startedAt': 1,
            'token': 'legacy-token',
            'models': str(other_h3.layout.models),
        })
        other_h3.layout.runtime_state.write_text(legacy_payload, encoding='utf-8')
        with TestClient(create_app(LocalProjects(test_workspace)), headers={'X-OpenDirector-Request': '1'}):
            pass
        assert proc.poll() is None
        assert other_h3.layout.runtime_state.read_text(encoding='utf-8') == legacy_payload

        for payload in (entry_payload, legacy_payload):
            other_h3.layout.runtime_state.write_text(payload, encoding='utf-8')
            with TestClient(create_app(LocalProjects(test_workspace)), headers={'X-OpenDirector-Request': '1'}) as client:
                response = client.post(
                    '/api/local-models/recipes/comfyui-h3-lite/actions',
                    json={'deploymentId': 'comfyui-h3-lite', 'action': 'remove', 'framework': True},
                )
                assert response.status_code == 200, response.text
            assert proc.poll() is None
            assert other_h3.layout.runtime_state.read_text(encoding='utf-8') == payload

        def timeout_get(url, timeout=2):
            raise supervisor.httpx.TimeoutException('slow probe')

        monkeypatch.setattr(supervisor.httpx, 'get', timeout_get)
        other_h3.layout.runtime_state.write_text(legacy_payload, encoding='utf-8')
        with TestClient(create_app(LocalProjects(test_workspace)), headers={'X-OpenDirector-Request': '1'}) as client:
            response = client.post(
                '/api/local-models/recipes/comfyui-h3-lite/actions',
                json={'deploymentId': 'comfyui-h3-lite', 'action': 'remove', 'framework': True},
            )
            assert response.status_code == 200, response.text
        assert proc.poll() is None
        assert other_h3.layout.runtime_state.read_text(encoding='utf-8') == legacy_payload
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def test_shared_root_fallback_port_registers_with_token_and_reports_ownership(tmp_path, monkeypatch):
    from opendirector import installation, local_hardware
    from opendirector.local_comfyui import supervisor
    from opendirector.local_comfyui.installer import InstallStatus
    from opendirector.local_comfyui.models import h3_lite

    other_workspace = tmp_path / 'other-workspace'
    test_workspace = tmp_path / 'isolated-workspace'
    shared_h3_root = tmp_path / 'shared-h3-root'
    other_workspace.mkdir()
    test_workspace.mkdir()
    shared_h3_root.mkdir()
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(other_workspace))
    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='ARM64', memory_bytes=64 << 30,
    ))
    monkeypatch.setattr(local_hardware, 'nvidia_gpus', lambda: ())
    h3_lite.save_root(shared_h3_root)
    other_h3 = h3_lite.H3LiteManager()
    other_h3.layout.ensure()
    other_entry = (other_h3.layout.source / 'main.py').resolve()
    other_argv = [
        str(other_entry),
        '--models-directory', str(other_h3.layout.models),
        '--user-directory', str(other_h3.layout.user),
    ]
    foreign_payload = json.dumps({
        'pid': 77,
        'port': 18188,
        'startedAt': 1,
        'token': 'foreign-token',
        'models': str(other_h3.layout.models),
        'entry': str(other_entry),
    })
    other_h3.layout.runtime_state.write_text(foreign_payload, encoding='utf-8')

    headers = {'X-OpenDirector-Request': '1'}
    app = create_app(LocalProjects(test_workspace))
    engine, _ = app.state.local_engines.resolve(h3_lite.RECIPE_ID)
    manager = engine.manager
    manager.layout.runtime.mkdir(parents=True, exist_ok=True)
    manager.layout.source.mkdir(parents=True, exist_ok=True)
    (manager.layout.source / 'main.py').touch()
    manager.layout.python.parent.mkdir(parents=True, exist_ok=True)
    manager.layout.python.touch()
    our_argv = [
        str((manager.layout.source / 'main.py').resolve()),
        '--models-directory', str(manager.layout.models),
        '--user-directory', str(manager.layout.user),
    ]
    started_18189 = {'alive': False, 'terminated': []}

    class _FakeProcess:
        pid = 8888

        def poll(self):
            return None if started_18189['alive'] else 0

        def wait(self, timeout=None):
            return 0

    class _Response:
        status_code = 200

        def __init__(self, argv):
            self._argv = argv

        def json(self):
            return {'system': {'argv': self._argv}}

    def fake_get(url, timeout=2):
        if url == 'http://127.0.0.1:18188/system_stats':
            return _Response(other_argv)
        if url == 'http://127.0.0.1:18189/system_stats' and started_18189['alive']:
            return _Response(our_argv)
        raise supervisor.httpx.ConnectError('closed')

    def fake_popen(args, **kwargs):
        started_18189['alive'] = True
        return _FakeProcess()

    def fake_terminate(pid):
        started_18189['terminated'].append(pid)
        if pid == 8888:
            started_18189['alive'] = False

    monkeypatch.setattr(supervisor.httpx, 'get', fake_get)
    monkeypatch.setattr(supervisor, '_port_available', lambda port: port != 18188)
    monkeypatch.setattr(supervisor, '_pid_on_port', lambda port: 77 if port == 18188 else (8888 if port == 18189 and started_18189['alive'] else 0))
    monkeypatch.setattr(supervisor, '_guard_child', lambda _proc: None)
    monkeypatch.setattr(supervisor.subprocess, 'Popen', fake_popen)
    monkeypatch.setattr(supervisor, '_terminate', fake_terminate)
    monkeypatch.setattr(manager.supervisor, '_watch_exit', lambda _proc: None)
    monkeypatch.setattr(manager.supervisor, 'runtime_pids', lambda: [8888] if started_18189['alive'] else [])
    monkeypatch.setattr(manager.installer, 'status', lambda *a, **kw: InstallStatus(
        installed=True, root=str(manager.layout.root), platform_ok=True,
        source_version='0.49.0', env_ready=True, weights_ready=True, weights_bytes=1,
        capabilities={'t2v': True}, running=kw.get('running', False),
        port=kw.get('port'), pid=kw.get('pid'),
    ))

    with TestClient(app, headers=headers) as client:
        saved = app.state.local_models.configs.save(
            'video', 'http://127.0.0.1:18188', h3_lite.MODEL_ID, '',
            protocol='comfyui', connection_type='self_hosted', local_capabilities=['t2v'],
        )
        setup_before = client.get(f'/api/local-models/recipes/{h3_lite.RECIPE_ID}/setup').json()
        assert setup_before['status']['running'] is False
        configs_before = client.get('/api/model-configs').json()
        assert next(item for item in configs_before if item['id'] == saved['id'])['localRuntimeRunning'] is False

        direct_started = manager.start()
        assert direct_started.port == 18189
        configs_direct = client.get('/api/model-configs').json()
        direct_row = next(item for item in configs_direct if item['id'] == saved['id'])
        assert direct_row['localRuntimeRunning'] is True and direct_row['url'] == 'http://127.0.0.1:18189'
        assert manager.stop() is True
        started_18189['terminated'].clear()
        manager.supervisor.port = 18188

        start_response = client.post(
            f'/api/local-models/recipes/{h3_lite.RECIPE_ID}/actions',
            json={'deploymentId': h3_lite.RECIPE_ID, 'action': 'start'},
        )
        assert start_response.status_code == 200, start_response.text
        setup_after = client.get(f'/api/local-models/recipes/{h3_lite.RECIPE_ID}/setup').json()
        assert setup_after['status']['running'] is True and setup_after['status']['port'] == 18189
        configs_after = client.get('/api/model-configs').json()
        comfy_row = next(item for item in configs_after if item.get('url') == 'http://127.0.0.1:18189')
        assert comfy_row['localRuntimeRunning'] is True
        client_obj = manager.client()
        assert client_obj.base_url == 'http://127.0.0.1:18189' and client_obj.token
        assert other_h3.layout.runtime_state.read_text(encoding='utf-8') == foreign_payload
        assert manager.supervisor._owned_state_path().is_file()

        monkeypatch.setenv('OPENDIRECTOR_ROOT', str(test_workspace))
        installation._host_folders = None
        installation.startup_choice.cache_clear()
        reopened = h3_lite.H3LiteManager()
        reopened_running = reopened.supervisor.running()
        assert reopened_running is not None and reopened_running.port == 18189 and reopened_running.token == client_obj.token

        stop_response = client.post(
            f'/api/local-models/recipes/{h3_lite.RECIPE_ID}/actions',
            json={'deploymentId': h3_lite.RECIPE_ID, 'action': 'stop'},
        )
        assert stop_response.status_code == 200, stop_response.text
        assert started_18189['terminated'] == [8888]
        assert not manager.supervisor._owned_state_path().exists()
        assert other_h3.layout.runtime_state.read_text(encoding='utf-8') == foreign_payload


def test_relocate_rejects_shared_root_with_active_foreign_comfyui(tmp_path, monkeypatch):
    from opendirector import local_hardware
    from opendirector.local_comfyui import supervisor
    from opendirector.local_comfyui.models import h3_lite

    other_workspace = tmp_path / 'other-workspace'
    test_workspace = tmp_path / 'isolated-workspace'
    shared_h3_root = tmp_path / 'shared-h3-root'
    target_dir = tmp_path / 'relocated-h3'
    other_workspace.mkdir()
    test_workspace.mkdir()
    shared_h3_root.mkdir()
    target_dir.mkdir()
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(other_workspace))
    monkeypatch.setattr(local_hardware, 'host', lambda: local_hardware.Host(
        system='Windows', arch='ARM64', memory_bytes=64 << 30,
    ))
    monkeypatch.setattr(local_hardware, 'nvidia_gpus', lambda: ())
    h3_lite.save_root(shared_h3_root)
    other_h3 = h3_lite.H3LiteManager()
    other_h3.layout.ensure()
    sentinel = shared_h3_root / 'sentinel.txt'
    sentinel.write_text('keep-me', encoding='utf-8')
    other_entry = (other_h3.layout.source / 'main.py').resolve()
    other_argv = [
        str(other_entry),
        '--models-directory', str(other_h3.layout.models),
        '--user-directory', str(other_h3.layout.user),
    ]
    foreign_payload = json.dumps({
        'pid': 77,
        'port': 18188,
        'startedAt': 1,
        'token': 'foreign-token',
        'models': str(other_h3.layout.models),
        'entry': str(other_entry),
    })
    other_h3.layout.runtime_state.write_text(foreign_payload, encoding='utf-8')

    class _Response:
        status_code = 200

        def json(self):
            return {'system': {'argv': other_argv}}

    def fake_get(url, timeout=2):
        if url == 'http://127.0.0.1:18188/system_stats':
            return _Response()
        raise supervisor.httpx.ConnectError('closed')

    monkeypatch.setattr(supervisor.httpx, 'get', fake_get)
    monkeypatch.setattr(supervisor, '_pid_on_port', lambda port: 77 if port == 18188 else 0)
    monkeypatch.setattr(supervisor.Supervisor, 'pids_in', staticmethod(lambda root: []))
    monkeypatch.setattr(supervisor.Supervisor, 'runtime_pids', lambda self: [])

    with TestClient(create_app(LocalProjects(test_workspace)), headers={'X-OpenDirector-Request': '1'}) as client:
        response = client.put(
            f'/api/local-models/recipes/{h3_lite.RECIPE_ID}/root',
            json={'path': str(target_dir), 'move': True},
        )
        assert response.status_code == 409, response.text
        assert response.json()['code'] == 'local_model_busy'

    assert sentinel.read_text(encoding='utf-8') == 'keep-me'
    assert other_h3.layout.runtime_state.read_text(encoding='utf-8') == foreign_payload
    assert h3_lite.saved_root() == shared_h3_root
    assert list(target_dir.iterdir()) == []


def test_invalid_requests_do_not_change_saved_settings(tmp_path_factory):
    for invalid in [None, {}, {'removeWatermark': None}, {'removeWatermark': 1},
                                        {'removeWatermark': 'false'}, {'removeWatermark': True, 'unknown': 1}]:
        tmp_path = tmp_path_factory.mktemp('case')
        settings = AppSettings(tmp_path)
        settings.update({'removeWatermark': False})
        before = settings.path.read_bytes()
        with TestClient(create_app(LocalProjects(tmp_path)), headers={'X-OpenDirector-Request': '1'}) as client:
            assert client.patch('/api/settings', json=invalid).status_code == 422
            assert settings.path.read_bytes() == before
            assert client.get('/api/settings').json() == {'removeWatermark': False, 'generatedVideoMaxMiB': 256}


def test_folders_switch_live_and_clear_to_environment(tmp_path, monkeypatch):
    from opendirector.installation import startup_choice, data_root
    from opendirector.local_model_paths import huggingface_paths

    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'current'))
    monkeypatch.setenv('HF_HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('HF_HUB_CACHE', str(tmp_path / 'weights'))
    from opendirector.local_comfyui.image_runtime import MossManager
    from opendirector.local_download_sources import config_root
    monkeypatch.delenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', raising=False)
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_USER_DATA', str(tmp_path / 'desktop'))
    current = (tmp_path / 'current' / '.opendirector' / 'local-inference').resolve()
    (tmp_path / '.opendirector-comfy-runtime.json').write_text('"missing"')
    original_weight = tmp_path / 'weights' / 'old.bin'
    original_weight.parent.mkdir()
    original_weight.write_bytes(b'old')
    projects = tmp_path / 'new projects'
    models = tmp_path / 'new models'
    projects.mkdir()
    models.mkdir()
    headers = {'X-OpenDirector-Request': '1'}
    url = '/api/settings/folders'
    with TestClient(create_app(), headers=headers) as client:
        assert client.patch('/api/settings', json={'removeWatermark': False}).is_success
        original = client.get(url).json()
        assert original['OPENDIRECTOR_ROOT']['source'] == 'OPENDIRECTOR_ROOT'
        assert original['HF_HOME']['cacheSource'] == 'HF_HUB_CACHE'
        assert original['HF_HOME']['source'] == 'HF_HOME'
        assert original['HF_HOME']['disk'] is None
        assert client.put(url, json={'key': 'OPENDIRECTOR_ROOT', 'path': str(projects)}).is_success
        saved = client.put(url, json={'key': 'HF_HOME', 'path': str(models)}).json()
        assert saved['OPENDIRECTOR_ROOT']['next'] == str(projects.resolve())
        assert saved['HF_HOME']['nextCache'] == str(models.resolve() / 'hub')
        assert saved['HF_HOME']['nextSource'] == 'user'
        for key in ('OPENDIRECTOR_ROOT', 'HF_HOME'):
            space = saved[key]['disk']
            assert 0 <= space['freeBytes'] <= space['totalBytes']
            assert space['totalBytes'] > 0
        assert set(saved) == {'OPENDIRECTOR_ROOT', 'HF_HOME'}
        assert client.put(url, json={'key': 'COMFY_RUNTIME_ROOT', 'path': str(models)}).status_code == 422
        assert not any(item['restartRequired'] for item in saved.values())
        assert saved['HF_HOME']['cache'] == str(models.resolve() / 'hub')
        assert saved['OPENDIRECTOR_ROOT']['current'] == str(projects.resolve())
        assert client.app.state.local_models.backend.cache == models.resolve() / 'hub'
        assert client.app.state.project_store.root == projects.resolve() / 'projects'
        for engine in client.app.state.local_engines.engines:
            if hasattr(engine, 'manager'):
                assert engine.manager.layout.models == models.resolve() / 'hub'
                assert projects.resolve() in engine.manager.layout.root.parents
        assert data_root() == (tmp_path / 'current').resolve()
    startup_choice.cache_clear()
    with TestClient(create_app(), headers=headers) as client:
        assert client.get('/api/settings').json()['removeWatermark'] is False
        assert not (projects / '.opendirector' / 'settings.json').exists()
        assert client.app.state.project_store.root == projects.resolve() / 'projects'
        assert client.app.state.project_store.database.is_file()
        assert huggingface_paths() == (models.resolve(), models.resolve() / 'hub')
        runtime = projects.resolve() / '.opendirector' / 'local-inference'
        assert config_root() == runtime
        assert client.app.state.local_models.backend.root == runtime
        assert MossManager().layout.root == runtime / 'local-moss-sft'
        layout = MossManager().layout
        assert layout.models == models.resolve() / 'hub'
        layout.ensure()
        assert (runtime / 'local-moss-sft' / 'logs').is_dir()
        assert original_weight.read_bytes() == b'old'
        assert not (models / 'hub' / 'old.bin').exists()
        active = client.get(url).json()
        assert active['OPENDIRECTOR_ROOT']['source'] == active['HF_HOME']['cacheSource'] == 'user'
        assert client.put(url, json={'key': 'OPENDIRECTOR_ROOT', 'path': None}).is_success
        cleared = client.put(url, json={'key': 'HF_HOME', 'path': None}).json()
        assert cleared['HF_HOME']['current'] == str(tmp_path / 'home')
        assert client.app.state.local_models.backend.cache == tmp_path / 'weights'
        assert client.app.state.local_models.backend.root == current
        assert client.app.state.project_store.root == (tmp_path / 'current/projects').resolve()
        assert cleared['HF_HOME']['nextCacheSource'] == 'HF_HUB_CACHE'
        assert cleared['OPENDIRECTOR_ROOT']['nextSource'] == 'OPENDIRECTOR_ROOT'
        assert not any(item['restartRequired'] for item in cleared.values())
    startup_choice.cache_clear()
    assert data_root() == (tmp_path / 'current').resolve()
    assert huggingface_paths() == (tmp_path / 'home', tmp_path / 'weights')
    assert MossManager().layout.root == current / 'local-moss-sft'


def test_switch_waits_for_inflight_folder_browse(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'old'))
    monkeypatch.delenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', raising=False)
    models = tmp_path / 'models'
    models.mkdir()
    url = '/api/settings/folders'
    with TestClient(create_app(), headers={'X-OpenDirector-Request': '1'}) as client, ThreadPoolExecutor() as pool:
        entered, release = Event(), Event()
        settings = client.app.state.folder_settings
        browse = settings.browse

        def pending(value):
            entered.set()
            assert release.wait(5)
            return browse(value)

        monkeypatch.setattr(settings, 'browse', pending)
        read = pool.submit(client.post, url + '/browse', json={'key': 'HF_HOME', 'path': str(models)})
        assert entered.wait(3)
        change = pool.submit(client.put, url, json={'key': 'HF_HOME', 'path': str(models)})
        try:
            with pytest.raises(TimeoutError):
                change.result(timeout=.2)
        finally:
            release.set()
        assert read.result().is_success
        assert change.result().json()['HF_HOME']['current'] == str(models.resolve())


def test_live_workspace_switch_guards_leases_tasks_and_rollback(tmp_path, monkeypatch):
    from filelock import FileLock
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'old'))
    monkeypatch.delenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', raising=False)
    new = tmp_path / 'new'
    lock = new / '.opendirector/local-inference/manager.lock'
    lock.parent.mkdir(parents=True)
    change = {'key': 'OPENDIRECTOR_ROOT', 'path': str(new)}
    url = '/api/settings/folders'
    sid, pid, page = (str(uuid4()) for _ in range(3))
    headers = {'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': sid, 'X-OpenDirector-Page': page}
    with TestClient(create_app(), headers=headers) as client:
        previous = client.app.state.project_store
        models = client.app.state.local_models
        initial = stable_folders(client.get(url).json())
        with previous.lease_db_write() as db:
            previous.acquire_edit_lease(db, {'id': pid, 'path': 'work'}, sid, page_id=page)
        assert client.put(url, json=change, headers={'X-OpenDirector-Session': str(uuid4())}).status_code == 409
        with FileLock(str(lock)):
            assert client.put(url, json=change).json()['code'] == 'local_model_locked'
        assert client.app.state.project_store is previous
        assert stable_folders(client.get(url).json()) == initial
        assert not (tmp_path / 'project-location.json').exists()
        with previous.lease_db_read() as db:
            assert previous.editor(db, pid)['id'] == sid
        with monkeypatch.context() as patch:
            patch.setitem(models.tasks, 'busy', object())
            for key in ('OPENDIRECTOR_ROOT', 'HF_HOME'):
                assert client.put(url, json={**change, 'key': key}).json()['code'] == 'folder_busy'
        assert stable_folders(client.get(url).json()) == initial
        assert client.put(url, json=change).is_success
        assert client.app.state.project_store.database == new.resolve() / '.opendirector/catalog.sqlite3'
        assert not models.backend.lock.is_locked
        with previous.lease_db_read() as db:
            assert previous.editor(db, pid) is None
        assert client.put(url, json={**change, 'path': None}).json()['code'] == 'folder_switching'
        assert client.get(url, headers={'X-OpenDirector-Page': str(uuid4())}).json()['OPENDIRECTOR_ROOT']['current'] == str(new.resolve())


def stable_folders(snapshot):
    for folder in snapshot.values():
        if folder.get('disk'):
            folder['disk'].pop('freeBytes')
    return snapshot


def test_web_picker_lists_only_folders_and_navigation_does_not_save(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'projects-root'))
    parent = tmp_path / 'model folders'
    monkeypatch.setenv('HF_HOME', str(parent / 'missing'))
    selected = parent / '模型 A'
    selected.mkdir(parents=True)
    (parent / 'not a folder.txt').write_text('private')
    url = '/api/settings/folders'
    query = {'key': 'HF_HOME'}
    with TestClient(create_app(), headers={'X-OpenDirector-Request': '1'}) as client:
        before = stable_folders(client.get(url).json())
        browse = url + '/browse'
        assert client.post(browse, json=query, headers={'Origin': 'https://untrusted.example'}).status_code == 403
        assert client.post(browse, json=query, headers={'X-OpenDirector-Request': ''}).status_code == 403
        initial = client.post(browse, json=query).json()
        assert initial['path'] == str(parent.resolve())
        assert initial['children'] == [{'name': '模型 A', 'path': str(selected.resolve())}]
        choice = {**query, 'path': initial['children'][0]['path']}
        listing = client.post(browse, json=choice).json()
        assert listing['trail'][:-1] == initial['trail']
        assert listing['trail'][-1] == {'kind': 'folder', 'name': '模型 A', 'path': str(selected.resolve())}
        assert listing['places'][0]['kind'] == 'home'
        assert client.post(browse, json={**query, 'path': listing['trail'][-2]['path']}).json() == initial
        assert listing['children'] == []
        assert client.post(browse, json={**query, 'path': 'relative'}).status_code == 422
        assert stable_folders(client.get(url).json()) == before
        assert not (parent / 'missing').exists()
        saved = stable_folders(client.put(url, json=choice).json())
        assert saved['HF_HOME']['next'] == str(selected.resolve())
        assert saved['OPENDIRECTOR_ROOT'] == before['OPENDIRECTOR_ROOT']
        assert client.post(browse, json=query).json()['path'] == str(selected.resolve())


def test_invalid_folder_changes_do_not_replace_saved_choice(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'current'))
    url = '/api/settings/folders'
    valid = {'key': 'HF_HOME', 'path': str(tmp_path)}
    with TestClient(create_app(), headers={'X-OpenDirector-Request': '1'}) as client:
        saved = stable_folders(client.put(url, json=valid).json())
        assert client.put(url, json=valid, headers={'Origin': 'https://untrusted.example'}).status_code == 403
        assert client.put(url, json=valid, headers={'X-OpenDirector-Request': ''}).status_code == 403
        assert client.put(url, json={'key': 'PATH', 'path': None}).status_code == 422
        assert client.put(url, json={'key': 'HF_HOME'}).status_code == 422
        assert client.put(url, json={**valid, 'path': 'relative'}).status_code == 422
        assert client.put(url, json={**valid, 'path': str(tmp_path / 'missing')}).status_code == 422
        (tmp_path / 'hub').write_text('keep')
        assert client.put(url, json=valid).status_code == 422
        assert stable_folders(client.get(url).json()) == saved
        assert (tmp_path / 'hub').read_text() == 'keep'


def test_settings_routes_keep_local_request_protection(tmp_path):
    with TestClient(create_app(LocalProjects(tmp_path)), headers={'X-OpenDirector-Request': '1'}) as client:
        assert client.get('/api/settings', headers={'Origin': 'https://untrusted.example'}).status_code == 403
        assert client.get('/api/settings', headers={'Host': 'untrusted.example'}).status_code == 403
        assert client.patch('/api/settings', json={'removeWatermark': False}, headers={'X-OpenDirector-Request': ''}).status_code == 403
        assert client.get('/api/settings').json() == {'removeWatermark': True, 'generatedVideoMaxMiB': 256}


def test_corrupt_settings_are_reported_and_preserved(tmp_path_factory):
    for contents in ['{broken', '[]', '{"version":2,"removeWatermark":true}',
                                          '{"version":1}', '{"version":1,"removeWatermark":"true"}',
                                          '{"version":1,"removeWatermark":false,"unknown":1}']:
        tmp_path = tmp_path_factory.mktemp('case')
        check_corrupt_settings_are_reported_and_preserved(tmp_path, contents)


def check_corrupt_settings_are_reported_and_preserved(tmp_path, contents):
    settings = AppSettings(tmp_path)
    settings.path.write_text(contents)
    for operation in (settings.get, lambda: settings.update({'removeWatermark': True})):
        with pytest.raises(ProjectError, match='原文件未覆盖'):
            operation()
        assert settings.path.read_text() == contents


def test_failed_atomic_replace_preserves_settings_and_removes_temporary_file(tmp_path, monkeypatch):
    from opendirector.infrastructure import local_projects

    settings = AppSettings(tmp_path)
    settings.update({'removeWatermark': False})
    before = settings.path.read_bytes()
    def fail(*args):
        raise OSError('simulated disk failure')
    with TestClient(create_app(LocalProjects(tmp_path)), headers={'X-OpenDirector-Request': '1'}) as client:
        monkeypatch.setattr(local_projects.os, 'replace', fail)
        assert client.patch('/api/settings', json={'removeWatermark': True}).status_code == 503
        assert settings.path.read_bytes() == before
        assert client.get('/api/settings').json() == {'removeWatermark': False, 'generatedVideoMaxMiB': 256}
        assert not list(settings.path.parent.glob('.opendirector-*.tmp'))


def test_task_snapshots_settings_and_duplicate_submission_keeps_original(tmp_path_factory):
    for remove in [False, True]:
        for kind in ['image', 'video', 'audio', 'text']:
            tmp_path = tmp_path_factory.mktemp('case')
            project = new_project(tmp_path)
            store, pid, session = project
            configs = ModelConfigs(tmp_path)
            generation = CreationGeneration(store, configs)
            config = configs.save('agent' if kind == 'text' else kind, 'https://ark.test', 'seed-tts-2.0' if kind == 'audio' else kind, 'private')
            generation.settings.update({'removeWatermark': remove})
            request = command(project, config)
            receipt = generation.prepare(request, session=session)
            assert receipt.status == 'accepted', receipt
            task = tasks(generation, pid)[0]
            if kind in {'image', 'video'}: assert task['parameters']['watermark'] is not remove
            else: assert 'watermark' not in task['parameters']
            before = store.snapshot(pid)
            generation.settings.update({'removeWatermark': not remove})
            assert generation.prepare(request, session=session) == receipt
            assert store.snapshot(pid) == before
            new_task, _, _ = prepared(generation, project, config)
            if kind in {'image', 'video'}: assert new_task['parameters']['watermark'] is remove


def test_queued_task_recovery_uses_saved_parameters_after_restart(tmp_path):
    project = new_project(tmp_path)
    store, pid, session = project
    configs = ModelConfigs(tmp_path)
    config = configs.save('image', 'https://ark.test', 'image', 'private')
    generation = CreationGeneration(store, configs)
    task, _, _ = prepared(generation, project, config)
    assert task['parameters']['watermark'] is False
    generation.settings.update({'removeWatermark': False})
    calls = []
    class Provider:
        def validate(self, *args): pass
        async def generate(self, config, task, submitted):
            calls.append(deepcopy(task))
            return 'png', png()
    async def run():
        restarted = CreationGeneration(store, configs, Provider())
        await restarted.recover(pid, task['id'])
        await asyncio.gather(*(job.future for job in list(restarted.jobs.values())))
        assert len(calls) == 1 and calls[0]['parameters']['watermark'] is False
        snapshot = store.snapshot(pid)
        assert snapshot.jobs[0].status == 'succeeded'
        saved = restarted.store.asset(pid, snapshot.assets[0].id)[0]
        restarted.settings.update({'removeWatermark': True})
        assert restarted.store.asset(pid, snapshot.assets[0].id)[0] == saved
        await restarted.close()
    asyncio.run(run())


def test_invalid_video_limits_leave_saved_settings_unchanged(tmp_path_factory):
    for invalid in [None, True, 0, 1025, "512"]:
        tmp_path = tmp_path_factory.mktemp('case')
        with TestClient(create_app(LocalProjects(tmp_path)), headers={'X-OpenDirector-Request': '1'}) as client:
            assert client.patch('/api/settings', json={'generatedVideoMaxMiB': 512}).status_code == 200
            assert client.patch('/api/settings', json={'generatedVideoMaxMiB': invalid}).status_code == 422
            assert client.get('/api/settings').json()['generatedVideoMaxMiB'] == 512


def test_timeline_package_import_ttl_defaults_and_environment_override(tmp_path, monkeypatch):
    monkeypatch.delenv('OPENDIRECTOR_TIMELINE_PACKAGE_IMPORT_TTL_DAYS', raising=False)
    assert AppSettings(tmp_path).timeline_package_import_ttl_days() == 7
    for value, expected in [('3', 3), ('3650', 3650), ('0', 7), ('3651', 7), ('-1', 7), (' 2 ', 7), ('abc', 7)]:
        monkeypatch.setenv('OPENDIRECTOR_TIMELINE_PACKAGE_IMPORT_TTL_DAYS', value)
        assert AppSettings(tmp_path).timeline_package_import_ttl_days() == expected


def test_video_limit_patch_preserves_watermark_and_overrides_deployment_default(tmp_path, monkeypatch):
    settings = AppSettings(tmp_path)
    settings.path.write_text('{"version": 1, "removeWatermark": false}')
    monkeypatch.setenv('OPENDIRECTOR_GENERATED_VIDEO_MAX_MIB', '768')
    with TestClient(create_app(LocalProjects(tmp_path)), headers={'X-OpenDirector-Request': '1'}) as client:
        assert client.get('/api/settings').json() == {'removeWatermark': False, 'generatedVideoMaxMiB': 768}
        assert client.patch('/api/settings', json={'generatedVideoMaxMiB': 1024}).json() == {
            'removeWatermark': False, 'generatedVideoMaxMiB': 1024,
        }
        assert client.patch('/api/settings', json={'removeWatermark': True}).json() == {
            'removeWatermark': True, 'generatedVideoMaxMiB': 1024,
        }
    assert AppSettings(tmp_path).generated_video_limit_mib() == 1024


# Local json

# Atomic metadata publication under readers and Windows sharing conflicts.


def test_atomic_json_publication_preserves_open_reader_and_publishes_after_close(tmp_path, monkeypatch):
    path = tmp_path / 'state.json'
    before, after = {'revision': 1}, {'revision': 2, 'text': '中文'}
    local.write_json(path, before)
    original = os.replace
    attempted, blocked = Event(), Event()
    def replacing(source, target):
        attempted.set()
        try:
            return original(source, target)
        except PermissionError as error:
            assert os.name == 'nt' and error.winerror in {5, 32, 33}
            blocked.set()
            raise
    monkeypatch.setattr(local.os, 'replace', replacing)
    with ThreadPoolExecutor(max_workers=1) as pool:
        reader = path.open('rb')
        try:
            published = pool.submit(local.write_json, path, after)
            assert attempted.wait(3)
            if os.name == 'nt':
                assert blocked.wait(3), 'Real Windows reader must exercise sharing failure'
                assert not published.done()
                assert json.loads(path.read_text()) == before
            assert json.load(reader) == before
        finally:
            reader.close()
        published.result(timeout=3)
    assert local.read_json(path) == after
    assert list(tmp_path.glob('.opendirector-*.tmp')) == []


def test_atomic_json_persistent_and_unrelated_errors_keep_old_bytes(tmp_path_factory):
    for winerror in [5, 32, 33, 2, 112]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp('case')
            check_atomic_json_persistent_and_unrelated_errors_keep_old_bytes(tmp_path, monkeypatch, winerror)


def check_atomic_json_persistent_and_unrelated_errors_keep_old_bytes(tmp_path, monkeypatch, winerror):
    path = tmp_path / 'state.json'
    local.write_json(path, {'revision': 1})
    original = path.read_bytes()
    failure = OSError(errno.EACCES, 'blocked')
    failure.winerror = winerror
    calls, delays = [], []
    clock = [0.0]
    def replacing(*args):
        calls.append(args)
        raise failure
    def sleeping(seconds):
        delays.append(seconds)
        clock[0] += seconds
    proxy = SimpleNamespace(**{name: getattr(os, name) for name in dir(os) if not name.startswith('__')})
    proxy.name, proxy.replace = 'nt', replacing
    monkeypatch.setattr(local, 'os', proxy)
    monkeypatch.setattr(local, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=sleeping))
    with pytest.raises(OSError) as caught:
        local.write_json(path, {'revision': 2})
    assert caught.value is failure
    assert path.read_bytes() == original
    assert list(tmp_path.glob('.opendirector-*.tmp')) == []
    if winerror in {5, 32, 33}:
        assert len(calls) > 1 and 0 < sum(delays) <= 1
    else:
        assert len(calls) == 1 and delays == []


def test_atomic_json_rechecks_link_rejection_before_retry(tmp_path, monkeypatch):
    path = tmp_path / 'state.json'
    local.write_json(path, {'revision': 1})
    original = path.read_bytes()
    state = dict(link=False, attempts=0)
    is_symlink = type(path).is_symlink
    monkeypatch.setattr(type(path), 'is_symlink',
        lambda entry: state['link'] if local._json_path(entry) == local._json_path(path) else is_symlink(entry))
    failure = PermissionError(errno.EACCES, 'reader holds target')
    failure.winerror = 5
    def replacing(*args):
        state['attempts'] += 1
        raise failure
    def sleeping(seconds):
        state['link'] = True
    proxy = SimpleNamespace(**{name: getattr(os, name) for name in dir(os) if not name.startswith('__')})
    proxy.name, proxy.replace = 'nt', replacing
    monkeypatch.setattr(local, 'os', proxy)
    monkeypatch.setattr(local, 'time', SimpleNamespace(monotonic=lambda: 0.0, sleep=sleeping))
    with pytest.raises(ProjectError, match='不能覆盖符号链接'):
        local.write_json(path, {'revision': 2})
    assert state['attempts'] == 1
    assert path.read_bytes() == original
    assert list(tmp_path.glob('.opendirector-*.tmp')) == []


def test_project_commit_and_reopen_with_metadata_path_beyond_max_path(tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        check_project_commit_and_reopen_with_metadata_path_beyond_max_path(tmp_path, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    check_long_metadata_read_and_replace_use_the_same_checked_path(tmp_path)


def check_project_commit_and_reopen_with_metadata_path_beyond_max_path(tmp_path, monkeypatch):
    # The project directory itself fits MAX_PATH; immutable commit paths do not.
    repository = tmp_path / ('p' * max(1, 140 - len(str(tmp_path.resolve()))))
    store = CreationProjects(local.LocalProjects(repository))
    targets = []
    original = os.replace
    def replacing(source, target):
        targets.append(str(target).removeprefix('\\\\?\\'))
        return original(source, target)
    monkeypatch.setattr(local.os, 'replace', replacing)
    command = parse_command(dict(type='project.create', projectId=uuid4(), commandId=uuid4(),
        payload={'name': '中文 metadata'}))
    assert store.execute(command).status == 'applied'
    directory = project_dir(store.local, command.projectId)
    commit = directory / 'commits' / (str(command.commandId) + '.json')
    assert any(len(target) > 260 for target in targets)
    assert local.read_json(commit)['command']['commandId'] == str(command.commandId)
    restarted = CreationProjects(local.LocalProjects(repository))
    assert restarted.snapshot(command.projectId).project.name == '中文 metadata'
    assert list(directory.rglob('.opendirector-*.tmp')) == []


def check_long_metadata_read_and_replace_use_the_same_checked_path(tmp_path):
    directory = tmp_path / ('d' * 80) / ('n' * 80)
    type(directory)(local._json_path(directory)).mkdir(parents=True)
    path = directory / ('s' * 80 + '.json')
    assert len(str(path)) > 260
    local.write_json(path, {'revision': 1, 'text': '中文'})
    assert local.read_json(path) == {'revision': 1, 'text': '中文'}
    local.write_json(path, {'revision': 2})
    assert local.read_json(path) == {'revision': 2}
    assert list(type(directory)(local._json_path(directory)).glob('.opendirector-*.tmp')) == []


def test_project_internal_child_names_cannot_leave_the_directory(tmp_path):
    # File names arrive from requests: a separator, a parent reference or a link
    # must not hand back anything that resolves to a sibling of the directory.
    assert local.child(tmp_path, 'state.json') == tmp_path / 'state.json'
    for name in ('../sibling.json', 'nested/state.json', '..', '.', ''):
        with pytest.raises(ProjectError):
            local.child(tmp_path, name)
    try:
        (tmp_path / 'link').symlink_to(tmp_path.parent / 'outside.json')
    except OSError:
        pytest.skip('the platform does not create symbolic links for this user')
    with pytest.raises(ProjectError):
        local.child(tmp_path, 'link')


def test_append_jsonl_completes_partial_writes_fsyncs_and_rejects_links(tmp_path, monkeypatch):
    path = tmp_path / 'events.jsonl'
    path.write_text('{"existing":true}\n', encoding='utf-8')
    original_write, original_fsync = os.write, os.fsync
    writes, synced = [], []

    def chunked_write(fd, data):
        chunk = bytes(data)[:3]
        writes.append(len(chunk))
        return original_write(fd, chunk)

    def recording_fsync(fd):
        synced.append(fd)
        return original_fsync(fd)

    monkeypatch.setattr(local.os, 'write', chunked_write)
    monkeypatch.setattr(local.os, 'fsync', recording_fsync)
    local.append_jsonl(path, {'text': '中文', 'n': 1})
    local.append_jsonl(path, {'text': 'two', 'n': 2})
    assert len(writes) > 2 and len(synced) == 2
    assert [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] == [
        {'existing': True}, {'text': '中文', 'n': 1}, {'text': 'two', 'n': 2},
    ]
    target = tmp_path / 'target.jsonl'
    target.write_text('{}\n', encoding='utf-8')
    link = tmp_path / 'link.jsonl'
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip('the platform does not create symbolic links for this user')
    with pytest.raises(ProjectError):
        local.append_jsonl(link, {'n': 3})
    assert target.read_text(encoding='utf-8') == '{}\n'
    folder = tmp_path / 'folder.jsonl'
    folder.mkdir()
    with pytest.raises(ProjectError):
        local.append_jsonl(folder, {'n': 4})
    assert list(folder.iterdir()) == []
    created = tmp_path / 'created.jsonl'
    local.append_jsonl(created, {'n': 5})
    if os.name != 'nt':
        assert stat.S_IMODE(created.stat().st_mode) == 0o600


def test_append_jsonl_adds_a_line_boundary_after_a_complete_line_without_newline(tmp_path):
    path = tmp_path / 'events.jsonl'
    path.write_text('{"existing":true}', encoding='utf-8')
    local.append_jsonl(path, {'n': 1})
    assert [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] == [
        {'existing': True}, {'n': 1},
    ]


def test_write_jsonl_replaces_atomically_and_cleans_temp_on_failure(tmp_path, monkeypatch):
    path = tmp_path / 'records.jsonl'
    local.write_jsonl(path, [{'n': 1}])
    original = path.read_bytes()

    def failing_replace(source, target):
        raise OSError(errno.EIO, 'replace failed')

    with monkeypatch.context() as patch:
        patch.setattr(local, '_replace_json', failing_replace)
        with pytest.raises(OSError):
            local.write_jsonl(path, [{'n': 2}])
    assert path.read_bytes() == original
    assert list(tmp_path.glob('.opendirector-*.tmp')) == []
    local.write_jsonl(path, [{'n': 2, 'text': '中文'}, {'n': 3}])
    assert [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] == [
        {'n': 2, 'text': '中文'}, {'n': 3},
    ]
    assert list(tmp_path.glob('.opendirector-*.tmp')) == []
    target = tmp_path / 'target.jsonl'
    target.write_text('{}\n', encoding='utf-8')
    link = tmp_path / 'link.jsonl'
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip('the platform does not create symbolic links for this user')
    with pytest.raises(ProjectError):
        local.write_jsonl(link, [{'n': 4}])
    assert target.read_text(encoding='utf-8') == '{}\n'


# Layer boundary

# The composition root binds dispatch without an application/infrastructure import cycle.


def test_runtime_binding_uses_application_dispatch():
    ports = configure_runtime()
    assert isinstance(ports, InfrastructureGateway)
    assert gateway() is ports
    assert isinstance(command_dispatcher(), CreationCommands)


# Retired entry

# Retired endpoints and startup cannot read, execute or repair historical data.


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}


def test_retired_routes_are_absent_and_startup_preserves_old_data(tmp_path):
    local = LocalProjects(tmp_path)
    old = legacy_project(local)
    pid, sid = old['id'], str(uuid4())
    task_id = str(uuid4())
    directory = local.root / old['name']
    (directory / 'tasks').mkdir()
    (directory / 'tasks' / (task_id + '.json')).write_text(json.dumps(dict(
        id=task_id, projectId=pid, status='queued', phase='queued', kind='image', prompt='must not execute')))
    (directory / 'agent-runs').mkdir()
    (directory / 'agent-runs' / 'run.json').write_text('{"status":"running","private":"keep"}')
    scratch = local.state_dir / 'scratch'
    scratch.mkdir()
    (scratch / 'conversation.json').write_text('{"draft":"never delete"}')
    config = ModelConfigs(tmp_path).save('image', 'http://fixture.invalid/v1', 'fixture', 'test-secret', protocol='openai')
    credentials = (local.state_dir / 'models.json').read_bytes()
    operation = json.dumps(dict(id=pid, old='Legacy', new='Do not replay', before={'name': 'Legacy'}))
    with local.transaction() as db:
        db.execute('CREATE TABLE renames (id TEXT PRIMARY KEY, operation TEXT NOT NULL)')
        db.execute('INSERT INTO renames VALUES (?,?)', (pid, operation))
        db.execute('CREATE TABLE projects (id TEXT PRIMARY KEY)')
        db.execute('INSERT INTO projects VALUES (?)', (pid,))
    before = files(directory)
    class Provider:
        def validate(self, *args): raise AssertionError('Old tasks are not active')
        async def generate(self, *args): raise AssertionError('Old tasks must not resume')
    headers = {'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': sid}
    for _ in range(2):
        restarted = LocalProjects(tmp_path)
        app = create_app(restarted, generation_provider=Provider())
        with TestClient(app, headers=headers) as client:
            routes = client.get('/openapi.json').json()['paths']
            assert not any(path.startswith(('/api/projects', '/api/data', '/api/sessions')) for path in routes)
            for path in [f'/api/projects/{pid}', '/api/projects', f'/api/projects/{pid}/canvas',
                         f'/api/projects/{pid}/workspace', f'/api/projects/{pid}/tasks/{task_id}/recover',
                         f'/api/projects/{pid}/tool-tasks', f'/api/projects/{pid}/image-selections',
                         f'/api/data/{pid}/conversation', f'/api/data/{pid}/chat', f'/api/sessions/{sid}']:
                for method in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE'):
                    assert client.request(method, path, json={}).status_code == 404, (method, path)
            assert client.get('/api/creation/projects').json()['projects'] == []
            response = client.post(f'/api/creation/projects/{pid}/open')
            assert response.status_code == 409 and response.json()['code'] == 'unsupported_format'
            assert client.get(f'/api/library/canvases/{pid}/sources').status_code == 409
            assert client.get('/api/model-configs').json()[0]['id'] == config['id']
        assert files(directory) == before
        assert (scratch / 'conversation.json').read_text() == '{"draft":"never delete"}'
        assert (local.state_dir / 'models.json').read_bytes() == credentials
        assert not (local.root / 'Do not replay').exists()
        with restarted.transaction() as db:
            assert db.execute('SELECT operation FROM renames WHERE id=?', (pid,)).fetchone()[0] == operation
            assert db.execute('SELECT id FROM projects').fetchone()[0] == pid


def test_folder_recovery_requires_matching_preference_and_leaves_other_folders_alone(tmp_path, monkeypatch):
    from opendirector.installation import startup_choice

    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    project = tmp_path / 'selected'
    project.mkdir()
    workspace = tmp_path / 'project-location.json'
    workspace.write_text(json.dumps({'initialize': str(project)}))
    models = tmp_path / '.opendirector-hf-home.json'
    models.write_text(json.dumps({'root': str(tmp_path / 'unplugged')}))
    url = '/api/settings/folders/unavailable'
    headers = {'X-OpenDirector-Request': '1'}
    with TestClient(create_app()) as client:
        assert client.get(url).status_code == 403
        assert client.get('/api/health', headers=headers).json()['status'] == 'folder_recovery'
        assert client.get('/api/creation/projects', headers=headers).status_code == 404
        issues = client.get(url, headers=headers).json()
        assert list(issues) == ['HF_HOME']
        assert models.exists() and not list(project.iterdir())
        models.write_text('invalid')
        assert client.put('/api/settings/folders', json={'key': 'HF_HOME', 'path': None}, headers={**headers, 'If-Match': issues['HF_HOME']}).status_code == 409
        assert models.read_text() == 'invalid'
    startup_choice.cache_clear()
    with TestClient(create_app(), headers=headers) as client:
        token = client.get(url).json()['HF_HOME']
        assert client.put('/api/settings/folders', json={'key': 'HF_HOME', 'path': None}, headers={'If-Match': token}).is_success
        assert not models.exists()
        assert json.loads(workspace.read_text()) == {'initialize': str(project)}
    startup_choice.cache_clear()
    with TestClient(create_app(), headers=headers) as client:
        assert client.get('/api/settings/folders').json()['OPENDIRECTOR_ROOT']['current'] == str(project.resolve())


def test_existing_project_catalog_must_survive_reopen(tmp_path, monkeypatch):
    from opendirector.installation import startup_choice

    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    project = tmp_path / 'studio'
    project.mkdir()
    location = tmp_path / 'project-location.json'
    location.write_text(json.dumps({'initialize': str(project)}))
    headers = {'X-OpenDirector-Request': '1'}
    with TestClient(create_app(), headers=headers) as client:
        assert client.app.state.project_store.root == project.resolve() / 'projects'
    assert json.loads(location.read_text()) == str(project.resolve())
    state = project / '.opendirector'
    state.rename(project / 'offline')
    startup_choice.cache_clear()
    with TestClient(create_app(), headers=headers) as client:
        assert list(client.get('/api/settings/folders/unavailable').json()) == ['OPENDIRECTOR_ROOT']
        assert not state.exists()
        token = client.get('/api/settings/folders/unavailable').json()['OPENDIRECTOR_ROOT']
        assert client.post('/api/settings/folders/browse', json={'key': 'OPENDIRECTOR_ROOT'}).is_success
        other = tmp_path / 'other'
        other.mkdir()
        assert client.put('/api/settings/folders', json={'key': 'OPENDIRECTOR_ROOT', 'path': str(other)},
                          headers={'If-Match': token}).is_success
        assert json.loads(location.read_text()) == {'initialize': str(other.resolve())}
    location.write_text(json.dumps(str(project.resolve())))
    (project / 'offline').rename(state)
    startup_choice.cache_clear()
    with TestClient(create_app(), headers=headers) as client:
        assert client.app.state.project_store.database == project.resolve() / '.opendirector/catalog.sqlite3'


def test_live_shared_manager(tmp_path, monkeypatch):
    from filelock import FileLock, Timeout
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'old'))
    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path / 'shared'))
    new = tmp_path / 'new'
    new.mkdir()
    lock = FileLock(tmp_path / 'shared/manager.lock', timeout=0)
    with TestClient(create_app(), headers={'X-OpenDirector-Request': '1'}) as client:
        for path in (str(new), None):
            result = client.put('/api/settings/folders', json={'key': 'OPENDIRECTOR_ROOT', 'path': path})
            assert result.is_success, result.text
            assert client.app.state.project_store.root == (new if path else tmp_path / 'old').resolve() / 'projects'
            with pytest.raises(Timeout):
                lock.acquire()
    with lock:
        assert lock.is_locked


def populate_weights(backend, recipe, target):
    for artifact in (recipe, *recipe.get('dependencies', [])):
        folder = target / 'hub' / backend.snapshot_directory(artifact).relative_to(backend.cache)
        for name in artifact['requiredFiles']:
            file = folder / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b'model')


@pytest.mark.parametrize('platform', ['Metal', 'Cuda'])
def test_live_cache_rebinds_stopped_deployment(tmp_path, monkeypatch, platform):
    from unittest.mock import AsyncMock
    from opendirector import local_hardware
    from opendirector.infrastructure.cuda_inference import CudaInferenceBackend, MetalInferenceBackend
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'work'))
    monkeypatch.setenv('HF_HOME', str(tmp_path / 'A'))
    monkeypatch.delenv('HF_HUB_CACHE', raising=False)
    backend = (MetalInferenceBackend if platform == 'Metal' else CudaInferenceBackend)(tmp_path / 'work')
    recipe = next(r for r in backend.catalog['models'] if r.get('requiredFiles'))
    original = backend.snapshot_directory(recipe)
    free = {'empty': 100, 'A': 200, 'B': 300}
    monkeypatch.setattr(local_hardware, 'disk_free_bytes', lambda path: free.get(path.parent.name, 0))
    identifier = str(uuid4())

    populate_weights(backend, recipe, tmp_path / 'A')
    backend.root.mkdir(parents=True, exist_ok=True)
    backend.save([dict(id=identifier, recipeId=recipe['id'], snapshot=str(original), installed=True,
                       revision=recipe['revision'], totalBytes=recipe['downloadBytes'])])
    with TestClient(create_app(local_inference_backend=backend), headers={'X-OpenDirector-Request': '1'}) as client:
        models = client.app.state.local_models
        models.device['supported'] = True
        monkeypatch.setattr(backend, 'prepare', AsyncMock())
        launch = AsyncMock(side_effect=RuntimeError('stop before GPU launch'))
        monkeypatch.setattr(backend, 'launch', launch)

        def switch(path):
            result = client.put('/api/settings/folders', json={'key': 'HF_HOME', 'path': str(path) if path else None})
            assert result.is_success, result.text
            status = models.status()
            assert status['modelCacheDirectory'] == str((path or tmp_path / 'A').resolve() / 'hub')
            assert status['device']['weightsFreeBytes'] == free[path.name if path else 'A']
            return models.record(identifier)

        empty = tmp_path / 'empty'
        empty.mkdir()
        record = switch(empty)
        assert not record['installed'] and record['snapshot'] is record['revision'] is record['totalBytes'] is None
        other = tmp_path / 'B'
        target = other.resolve() / 'hub' / original.relative_to(tmp_path.resolve() / 'A/hub')
        populate_weights(backend, recipe, other)
        for path, expected in ((other, target), (None, original)):
            record = switch(path)
            assert record['installed'] and record['snapshot'] == str(expected)
            assert record['revision'] == recipe['revision'] and record['totalBytes'] == recipe['downloadBytes']
            client.portal.call(models._deploy, record)
            launch.assert_awaited_once_with(recipe, str(expected))
            launch.reset_mock()
            assert (original / recipe['requiredFiles'][0]).read_bytes() == b'model'

        switch(empty)
        client.portal.call(models.stop, identifier)
        assert not json.loads(backend.state_file.read_text())['deployments'][0]['installed']
        switch(other)
    reopened = type(backend)(tmp_path / 'work')
    with TestClient(create_app(local_inference_backend=reopened)) as client:
        restored = client.app.state.local_models.record(identifier)
        assert restored['installed'] and restored['snapshot'] == str(target)


def test_cache_switch_survives_abrupt_host_exit(tmp_path, monkeypatch):
    import subprocess
    import sys
    from opendirector.infrastructure.cuda_inference import inference_backend
    from opendirector.installation import startup_choice

    work = tmp_path / 'work'
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(work))
    monkeypatch.setenv('HF_HOME', str(tmp_path / 'empty'))
    monkeypatch.delenv('HF_HUB_CACHE', raising=False)
    monkeypatch.delenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', raising=False)
    backend = inference_backend(work)
    recipe = next(r for r in backend.catalog['models'] if r.get('requiredFiles'))
    target = tmp_path / 'full'
    populate_weights(backend, recipe, target)
    identifier = str(uuid4())
    backend.root.mkdir(parents=True)
    backend.save([dict(id=identifier, recipeId=recipe['id'], installed=False)])
    subprocess.run([sys.executable, '-c', """
import os
import sys
from fastapi.testclient import TestClient
from opendirector_api.main import create_app

with TestClient(create_app(), headers={'X-OpenDirector-Request': '1'}) as client:
    result = client.put('/api/settings/folders', json={'key': 'HF_HOME', 'path': sys.argv[1]})
    assert result.is_success, result.text
    assert client.app.state.local_models.record(sys.argv[2])['installed']
    os._exit(0)
""", str(target), identifier], check=True, timeout=45)
    startup_choice.cache_clear()
    with TestClient(create_app()) as client:
        service = client.app.state.local_models
        assert service.backend.cache == target.resolve() / 'hub'
        restored = service.record(identifier)
        assert restored['installed'] and restored['revision'] == recipe['revision']
        assert restored['snapshot'] == str(service.backend.snapshot_directory(recipe))


def test_unusable_default_inference_logs_allow_explicit_recovery(tmp_path, monkeypatch):
    from opendirector.installation import startup_choice

    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    for key in ('OPENDIRECTOR_ROOT', 'OPENDIRECTOR_PROJECT_HOME', 'OPENDIRECTOR_LOCAL_MODELS_ROOT'):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / 'workspace'
    logs = root / '.opendirector/local-inference/logs'
    logs.parent.mkdir(parents=True)
    logs.write_text('preserve')
    other = tmp_path / 'other'
    other.mkdir()
    url = '/api/settings/folders'
    key = 'OPENDIRECTOR_ROOT'
    headers = {'X-OpenDirector-Request': '1'}
    with TestClient(create_app(), headers=headers) as client:
        token = client.get(url + '/unavailable').json()[key]
        match = {'If-Match': token}
        for path in (None, str(root)):
            assert client.put(url, json={'key': key, 'path': path}, headers=match).status_code == 422
        choice = {'key': key, 'path': str(other)}
        assert client.put(url, json=choice, headers=match).is_success
        assert client.put(url, json=choice, headers=match).status_code == 409
    startup_choice.cache_clear()
    with TestClient(create_app(), headers=headers) as client:
        assert client.app.state.project_store.root == other.resolve() / 'projects'
    assert logs.read_text() == 'preserve'


@pytest.mark.parametrize('launcher', [False, True], ids=['desktop', 'launcher'])
def test_inaccessible_configuration_cannot_be_fixed_by_switching_projects(tmp_path, monkeypatch, launcher):
    from opendirector import installation

    monkeypatch.setattr(installation, '_host_folders', None)
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_DATA', str(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'fixed'))
    state = tmp_path / 'fixed' / '.opendirector'
    state.parent.mkdir()
    state.write_text('preserve')
    project = tmp_path / 'project'
    project.mkdir()
    choice = tmp_path / 'project-location.json'
    saved = json.dumps({'initialize': str(project)})
    choice.write_text(saved)
    installation.initialize_folders(installation.folders().serialize() if launcher else None)
    with TestClient(create_app(), headers={'X-OpenDirector-Request': '1'}) as client:
        issues = client.get('/api/settings/folders/unavailable').json()
        assert issues == {'APP_CONFIG': str(state.resolve())}
        assert not (project / '.opendirector').exists()
    assert choice.read_text() == saved
    assert state.read_text() == 'preserve'
