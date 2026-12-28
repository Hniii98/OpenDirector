from contextlib import asynccontextmanager
from io import StringIO
import json
import os
import socket
import stat
import subprocess
import sys
import threading

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from opendirector_api.desktop import (
    DEFAULT_PORT,
    Initialize,
    bind_local_listener,
    remove_server_discovery,
    resolve_preferred_port,
    runtime_check,
    write_server_discovery,
)
from opendirector_api.main import create_app
from opendirector_api.lan import LanAccess
from opendirector.infrastructure.local_projects import LocalProjects


pytestmark = pytest.mark.cpu


def test_desktop_local_api_protects_cross_origin_while_allowing_local_clients(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    check_desktop_local_api_protects_cross_origin_while_allowing_local_clients(tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    check_browser_update_requests_share_desktop_state_without_opening_links(tmp_path)
    check_desktop_bind_local_listener_steps_past_busy_ports()
    tmp_path = tmp_path_factory.mktemp('case')
    check_desktop_host_serves_local_web_and_api_with_port_stepping_end_to_end(tmp_path)


def check_desktop_local_api_protects_cross_origin_while_allowing_local_clients(tmp_path):
    with TestClient(create_app(LocalProjects(tmp_path))) as client:
        assert client.get('/api/health').status_code == 403
        assert client.get(
            '/api/health',
            headers={'X-OpenDirector-Request': '1', 'Origin': 'https://evil.example'},
        ).status_code == 403
        headers = {'X-OpenDirector-Request': '1'}
        assert client.get('/api/health', headers=headers).json() == {'status': 'ok'}
        assert client.get('/api/creation/projects', headers=headers).status_code == 200


def check_browser_update_requests_share_desktop_state_without_opening_links(tmp_path):
    calls = []

    async def updates(action, value):
        calls.append((action, value))
        return {"installation": "desktop"}

    headers = {"X-OpenDirector-Request": "1"}
    with TestClient(create_app(LocalProjects(tmp_path), desktop_updates=updates)) as client:
        assert client.get('/api/updates').status_code == 403
        client.headers.update(headers)
        assert client.post('/api/updates/check', headers={'Origin': 'https://example.org'}).status_code == 403
        assert client.post('/api/updates/open', json={'url': 'https://example.org'}).status_code == 404
        assert client.post('/api/updates/automatic', json={'enabled': 'false'}).status_code == 422
        assert client.post('/api/updates/skip', json={'version': 'v1.0.0'}).status_code == 422
        assert client.get('/api/updates').json() == {'installation': 'desktop'}
        assert client.post('/api/updates/check').status_code == 200
        assert client.post('/api/updates/automatic', json={'enabled': False}).status_code == 200
        assert client.post('/api/updates/skip', json={'version': '1.0.0'}).status_code == 200
    assert calls == [('snapshot', None), ('check', None), ('automatic', False), ('skip', '1.0.0')]
    assert not (tmp_path / '.opendirector' / 'updates-web').exists()


def test_standalone_web_preferences_survive_restart_but_dev_is_manual(tmp_path, monkeypatch):
    monkeypatch.delenv('OPENDIRECTOR_DESKTOP_EXECUTABLE', raising=False)
    for development, expected in [('0', True), ('0', False), ('1', False)]:
        monkeypatch.setenv('OPENDIRECTOR_DEVELOPMENT', development)
        with TestClient(create_app(LocalProjects(tmp_path)), headers={'X-OpenDirector-Request': '1'}) as client:
            state = client.get('/api/updates').json()
            assert state['automatic'] is expected
            assert state['canAutomate'] is (development == '0')
            assert state['installation'] != 'desktop'
            assert state['lastSuccess'] is None
            assert not client.post('/api/updates/automatic', json={'enabled': development == '1'}).json()['automatic']


def check_desktop_bind_local_listener_steps_past_busy_ports():
    occupants: list[socket.socket] = []
    try:
        first = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        first.bind(('127.0.0.1', 0))
        first.listen(1)
        occupants.append(first)
        base_port = first.getsockname()[1]

        listener = bind_local_listener(base_port, max_attempts=5)
        try:
            chosen = listener.getsockname()[1]
            assert chosen != base_port
            if base_port <= 65531:
                assert base_port < chosen < base_port + 5
            else:
                assert chosen > 0
        finally:
            listener.close()

        fallback = bind_local_listener(base_port, max_attempts=1)
        try:
            assert fallback.getsockname()[1] != base_port
            assert fallback.getsockname()[1] > 0
        finally:
            fallback.close()
    finally:
        for sock in occupants:
            sock.close()


def test_desktop_resolve_preferred_port_defaults_to_18000(monkeypatch):
    monkeypatch.delenv('OPENDIRECTOR_DESKTOP_PORT', raising=False)
    assert resolve_preferred_port() == DEFAULT_PORT == 18000
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_PORT', '18123')
    assert resolve_preferred_port() == 18123
    monkeypatch.setenv('OPENDIRECTOR_DESKTOP_PORT', 'not-a-port')
    assert resolve_preferred_port() == 18000


def test_desktop_runtime_check_returns_versions_and_rejects_missing_command(monkeypatch, tmp_path):
    import opendirector.agent.native as agent_native
    import opendirector.installation as installation
    import opendirector_api.desktop as desktop

    (tmp_path / 'index.html').write_text('<!doctype html>', encoding='utf-8')
    monkeypatch.setattr(installation, 'web_root', lambda: tmp_path)
    monkeypatch.setattr(agent_native, 'executable', lambda _name: '/fake/agent')
    monkeypatch.setattr(agent_native, 'version_command', lambda path: ([path, '--version'], {'OD_TEST': '1'}))
    monkeypatch.setattr(desktop.shutil, 'which', lambda name: f'/fake/{name}')

    outputs = {
        '/fake/agent': 'agent 1.2.3\nextra line\n',
        '/fake/ffmpeg': 'ffmpeg version 7.0\nbuilt with clang\n',
        '/fake/ffprobe': 'ffprobe version 7.0\nbuilt with clang\n',
    }

    barrier = threading.Barrier(3, timeout=2)

    def fake_run(args, *, env, capture_output, text, timeout, check):
        barrier.wait()
        assert capture_output is True
        assert text is True
        assert timeout == 20
        assert check is True
        if args[0] == '/fake/agent':
            assert args == ['/fake/agent', '--version']
            assert env == {'OD_TEST': '1'}
        else:
            assert args[1:] == ['-version']
            assert env is None
        return subprocess.CompletedProcess(args, 0, stdout=outputs[args[0]], stderr='')

    monkeypatch.setattr(desktop.subprocess, 'run', fake_run)
    assert runtime_check() == {
        'python': sys.version.split()[0],
        'agent': 'agent 1.2.3',
        'ffmpeg': 'ffmpeg version 7.0',
        'ffprobe': 'ffprobe version 7.0',
    }

    monkeypatch.setattr(desktop.shutil, 'which', lambda name: None if name == 'ffmpeg' else f'/fake/{name}')
    with pytest.raises(RuntimeError, match='ffmpeg is missing from the bundled runtime.'):
        runtime_check()


def test_desktop_server_discovery_write_and_owned_cleanup(tmp_path):
    state_dir = tmp_path / '.opendirector'
    path = write_server_discovery(state_dir, url='http://127.0.0.1:18000', port=18000, workspace=tmp_path)
    assert path == state_dir / 'server.json'
    payload = json.loads(path.read_text(encoding='utf-8'))
    assert payload == {
        'version': 1,
        'mode': 'desktop',
        'url': 'http://127.0.0.1:18000',
        'port': 18000,
        'pid': os.getpid(),
        'workspace': str(tmp_path),
    }
    if os.name != 'nt':
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    remove_server_discovery(path, pid=os.getpid() + 99999)
    assert path.exists()
    remove_server_discovery(path, pid=os.getpid())
    assert not path.exists()


def test_desktop_initialize_validates_version_and_port():
    assert Initialize.model_validate({'type': 'initialize', 'version': 1}).port is None
    assert Initialize.model_validate({'type': 'initialize', 'version': 1, 'port': 18000}).port == 18000
    for value in [
        dict(type='initialize', version=2),
        dict(type='initialize', version=1, port=-1),
        dict(type='initialize', version=1, port=70000),
        dict(type='initialize', version=1, token='a' * 64),
    ]:
        with pytest.raises(ValueError):
            Initialize.model_validate(value)


def test_desktop_rejects_bad_parent_handshake_without_starting(tmp_path):
    process = subprocess.run([sys.executable, '-m', 'opendirector_api.desktop'],
        input='{"type":"initialize","version":2}\n',
        capture_output=True, text=True, timeout=20, env={**os.environ, 'OPENDIRECTOR_ROOT': str(tmp_path)})
    assert process.returncode == 1
    assert json.loads(process.stdout)['type'] == 'fatal'
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('control', ['{"type":"shutdown","requestId":1}\n', ''], ids=['quit', 'eof'])
def test_desktop_cancels_setup_before_teardown_and_rejects_failed_cleanup(monkeypatch, capsys, control):
    from opendirector_api import desktop

    events = []

    @asynccontextmanager
    async def lifespan(app):
        yield
        events.append('teardown')
        raise RuntimeError('worker still running')

    app = FastAPI(lifespan=lifespan)
    app.state.project_store = None
    app.state.begin_comfy_shutdown = lambda: events.append('cancel')
    monkeypatch.setattr(desktop, 'create_app', lambda **kwargs: app)
    monkeypatch.setattr(desktop, 'initialize_folders', lambda: None)
    monkeypatch.setattr(desktop, 'runtime_check', lambda: {})
    monkeypatch.setattr(desktop, 'logging_config', lambda: None)
    monkeypatch.setenv('OPENDIRECTOR_API_URL', '')
    monkeypatch.setattr(sys, 'stdin', StringIO('{"type":"initialize","version":1,"port":0}\n' + control))

    with pytest.raises(SystemExit) as exit_status:
        desktop.main()
    assert exit_status.value.code == 1
    assert events == ['cancel', 'teardown']
    assert 'shutdown-complete' not in [json.loads(line)['type'] for line in capsys.readouterr().out.splitlines()]


@pytest.mark.parametrize('control', ['{"type":"shutdown","requestId":1}\n', ''], ids=['quit', 'eof'])
def test_desktop_early_quit_respects_another_hosts_model_lock(tmp_path, monkeypatch, control):
    from filelock import FileLock

    from opendirector.application.providers.local_engines import ComfyEngine
    from opendirector_api import desktop

    monkeypatch.setenv('OPENDIRECTOR_LOCAL_MODELS_ROOT', str(tmp_path / 'models'))
    monkeypatch.setenv('OPENDIRECTOR_API_URL', '')
    app = create_app(LocalProjects(tmp_path))
    engine, _ = app.state.local_engines.resolve('comfyui-h3-lite')
    stopped = []
    monkeypatch.setattr(ComfyEngine, 'shutdown', lambda self, **kwargs: stopped.append(self))
    monkeypatch.setattr(desktop, 'create_app', lambda **kwargs: app)
    monkeypatch.setattr(desktop, 'initialize_folders', lambda: None)
    monkeypatch.setattr(desktop, 'runtime_check', lambda: {})
    monkeypatch.setattr(desktop, 'logging_config', lambda: None)
    monkeypatch.setattr(sys, 'stdin', StringIO('{"type":"initialize","version":1,"port":0}\n' + control))

    with FileLock(app.state.local_models.backend.root / 'manager.lock'), pytest.raises(SystemExit) as status:
        desktop.main()
    assert status.value.code == 3
    assert not engine.manager.installer.cancel.is_set()
    assert stopped == []


def check_desktop_host_serves_local_web_and_api_with_port_stepping_end_to_end(tmp_path):
    dist = tmp_path / 'dist'
    dist.mkdir()
    (dist / 'index.html').write_text('<!doctype html><title>OpenDirector</title>', encoding='utf-8')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()

    occupant = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupant.bind(('127.0.0.1', 0))
    occupant.listen(1)
    busy_port = occupant.getsockname()[1]

    runner = (
        'import opendirector_api.desktop as desktop, opendirector_api.main as api_main, opendirector.installation as inst, pathlib\n'
        f'dist = pathlib.Path({str(dist)!r})\n'
        'inst.web_root = lambda: dist\n'
        'api_main.web_root = lambda: dist\n'
        'desktop.runtime_check = lambda: {"python": "3.12"}\n'
        'desktop.main()\n'
    )
    env = {
        **os.environ,
        'OPENDIRECTOR_ROOT': str(workspace),
        'PYTHONPATH': os.pathsep.join([
            str(os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', 'apps', 'api', 'src'))),
            str(os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', 'packages', 'core', 'src'))),
        ]),
    }
    process = subprocess.Popen(
        [sys.executable, '-c', runner],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(json.dumps({'type': 'initialize', 'version': 1, 'port': busy_port}) + '\n')
        process.stdin.flush()

        starting = json.loads(process.stdout.readline())
        assert starting == {'type': 'starting', 'version': 1}
        ready = json.loads(process.stdout.readline())
        assert ready['type'] == 'ready'
        url = ready['url']
        assert url.startswith('http://127.0.0.1:')
        chosen_port = int(url.rsplit(':', 1)[1])
        assert chosen_port != busy_port

        discovery_file = workspace / '.opendirector' / 'server.json'
        discovery = json.loads(discovery_file.read_text(encoding='utf-8'))
        assert discovery['url'] == url
        assert discovery['port'] == chosen_port
        assert discovery['mode'] == 'desktop'
        assert discovery['pid'] == process.pid

        import urllib.error
        import urllib.request

        with urllib.request.urlopen(url + '/', timeout=5) as web_resp:
            assert web_resp.status == 200
            assert 'OpenDirector' in web_resp.read().decode('utf-8')

        with pytest.raises(urllib.error.HTTPError) as missing_header:
            urllib.request.urlopen(url + '/api/health', timeout=5)
        assert missing_header.value.code == 403

        api_req = urllib.request.Request(url + '/api/health', headers={'X-OpenDirector-Request': '1'})
        with urllib.request.urlopen(api_req, timeout=5) as api_resp:
            assert api_resp.status == 200
            assert json.loads(api_resp.read().decode('utf-8')) == {'status': 'ok'}

        process.stdin.write(json.dumps({'type': 'shutdown', 'requestId': 1}) + '\n')
        process.stdin.flush()
        shutdown = json.loads(process.stdout.readline())
        assert shutdown == {'type': 'shutdown-complete'}
        assert process.wait(timeout=15) == 0
        assert not discovery_file.exists()
    finally:
        occupant.close()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_lan_workspace_requires_tls_credentials_and_exact_origin(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    check_lan_workspace_requires_tls_credentials_and_exact_origin(tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    check_ssh_listener_serves_authenticated_api_and_closes_with_workspace(tmp_path)


def check_lan_workspace_requires_tls_credentials_and_exact_origin(tmp_path):
    password = 'a' * 40
    with pytest.raises(ValueError):
        LanAccess('0.0.0.0', 18000, password.encode())
    access = LanAccess('192.168.1.5', 18000, password.encode())
    with pytest.raises(ValueError):
        LanAccess('192.168.1.5', 18000, b'short')
    origin = 'https://' + access.authority
    app = create_app(LocalProjects(tmp_path), lan_access=access)
    with TestClient(app, base_url=origin) as client:
        for path in ('/', '/api/health', '/assets/test', '/api/creation/projects'):
            assert client.get(path).status_code == 401
        client.auth = ('od', password)
        assert client.get('/api/health').status_code == 403
        client.headers['X-OpenDirector-Request'] = '1'
        for extra in ({'Host': 'localhost'}, {'Origin': origin + '1'}, {'Origin': 'null'},
                      {'Sec-Fetch-Site': 'cross-site'}, {'Origin': 'https://example.org'}):
            assert client.get('/api/health', headers=extra).status_code == 403
        assert client.get('http://' + access.authority + '/api/health').status_code == 403
        for invalid in (('od', 'wrong'), ('od', password[:-1] + 'b'), ('no', password)):
            assert client.get('/api/health', auth=invalid).status_code == 401
        assert client.get('/api/health', headers={'Origin': origin}).json() == {'status': 'ok'}


def test_ssh_browser_port_keeps_lan_and_tunnel_authorities_separate():
    from base64 import b64encode

    from fastapi import Request

    password = b'x' * 40
    lan = '192.168.1.5'
    for port in (0, 1023, 65536):
        with pytest.raises(ValueError):
            LanAccess(lan, 18000, password, ssh_browser_port=port)
    access = LanAccess(lan, 18000, password, ssh_browser_port=38000)
    auth = (b'authorization', b'Basic ' + b64encode(b'od:' + password))
    local = '127.0.0.1'

    def status(*, gate=access, server=local, peer=local, scheme='http',
               host=b'127.0.0.1:38000', origin=b'http://127.0.0.1:38000', extra=(), credentials=(auth,)):
        headers = [(b'host', host), *extra, *credentials]
        if origin is not None:
            headers.append((b'origin', origin))
        request = Request(dict(type='http', server=(server, 18000), client=(peer, 12345),
                               scheme=scheme, headers=headers))
        rejection = gate.reject(request)
        return rejection.status_code if rejection else 200

    assert status() == status(origin=None) == 200
    assert status(gate=LanAccess(lan, 18000, password)) == 403
    assert status(server=lan, scheme='https', host=b'192.168.1.5:18000', origin=b'https://192.168.1.5:18000') == 200
    assert status(server=lan, scheme='https') == status(server=lan) == 403
    assert status(scheme='https') == status(peer=lan, extra=[(b'x-forwarded-for', b'127.0.0.1')]) == 403
    assert status(host=b'127.0.0.1:18000') == status(origin=b'http://localhost:38000') == 403
    assert status(extra=[(b'host', b'evil.example')]) == status(extra=[(b'origin', b'null')]) == 403
    assert status(extra=[(b'sec-fetch-site', b'cross-site')]) == 403
    assert status(credentials=()) == status(credentials=(auth, auth)) == 401


def check_ssh_listener_serves_authenticated_api_and_closes_with_workspace(tmp_path):
    import asyncio

    import httpx
    import uvicorn

    from opendirector_api.lan import SshRemoteServer

    async def exercise():
        access = LanAccess('192.168.1.5', 18000, b'x' * 40, ssh_browser_port=38000)
        app = create_app(LocalProjects(tmp_path), lan_access=access)
        server = SshRemoteServer(uvicorn.Config(
            app, host='127.0.0.1', port=0, proxy_headers=False, ws='none', log_config=None,
        ))
        task = asyncio.create_task(server.serve())
        try:
            async with asyncio.timeout(10):
                while len(getattr(server, 'servers', ())) < 2:
                    if task.done():
                        await task
                        pytest.fail('Server exited before opening both listeners')
                    await asyncio.sleep(0.01)
            host, port = server.servers[1].sockets[0].getsockname()
            assert host == '127.0.0.1'
            async with httpx.AsyncClient(base_url=f'http://{host}:{port}', trust_env=False) as client:
                client.headers['Host'] = '127.0.0.1:38000'
                assert (await client.get('/')).status_code == 401
                client.auth = ('od', 'x' * 40)
                assert (await client.get('/api/health')).status_code == 403
                client.headers.update({'X-OpenDirector-Request': '1', 'Origin': 'http://127.0.0.1:38000'})
                assert (await client.get('/api/health')).json() == {'status': 'ok'}
                assert (await client.get('/api/health', headers={'Origin': 'null'})).status_code == 403
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 10)
        assert all(not listener.is_serving() for listener in server.servers)

    asyncio.run(exercise())


def test_desktop_media_handshake_is_private_and_separate(tmp_path):
    base = dict(type='initialize', version=1, migrationToken='a' * 64)
    fields = dict(mediaProfile=str(tmp_path), mediaToken='b' * 64)
    valid = Initialize.model_validate({**base, **fields})
    assert valid.mediaProfile == tmp_path
    assert fields['mediaToken'] not in repr(valid)
    for update in (dict(mediaToken='b' * 64), dict(mediaProfile=str(tmp_path)),
                   {**fields, 'mediaToken': base['migrationToken']},
                   {**fields, 'mediaToken': 'bad'}, {**fields, 'mediaProfile': 'relative'}):
        with pytest.raises(ValueError):
            Initialize.model_validate({**base, **update})


def test_create_app_wires_confirm_media_and_linked_routes(tmp_path, monkeypatch):
    from opendirector.infrastructure.local_projects import LocalProjects
    import opendirector_api.main as api_main

    captured = []
    original = api_main.CreationGeneration

    def capture(*args, **kwargs):
        instance = original(*args, **kwargs)
        captured.append(instance)
        return instance

    monkeypatch.setattr(api_main, 'CreationGeneration', capture)

    async def confirm(_scope):
        return True

    async def pick(_action):
        return []

    store = LocalProjects(tmp_path / 'repo')
    token = 'c' * 64
    app = api_main.create_app(store, desktop_media=(tmp_path / 'profile', token), confirm_media=confirm, pick_media=pick)
    assert len(captured) == 1
    assert captured[0].confirm_media is confirm
    routes = set(app.openapi()['paths'])
    assert '/api/creation/projects/{project_id}/linked-media/disclosure' in routes
    assert '/api/creation/projects/{project_id}/linked-media/renders/{operation_id}' in routes
    assert '/api/creation/projects/{project_id}/canvas-archives/export' in routes


def test_desktop_media_control_messages_and_pending_cancellation():
    from opendirector_api.desktop import CONTROL, MediaResult, MediaSelection

    confirm = CONTROL.validate_json(json.dumps({'type': 'media-result', 'requestId': 7, 'confirmed': True}))
    assert isinstance(confirm, MediaResult) and confirm.confirmed is True
    selection = CONTROL.validate_json(json.dumps({'type': 'media-selection', 'requestId': 8, 'files': ['a.mp4']}))
    assert isinstance(selection, MediaSelection) and selection.files == ['a.mp4']
    denied = CONTROL.validate_json(json.dumps({'type': 'media-selection', 'requestId': 9, 'files': None}))
    assert isinstance(denied, MediaSelection) and denied.files is None
    with pytest.raises(ValueError):
        CONTROL.validate_json(json.dumps({'type': 'media-result', 'requestId': 10, 'confirmed': 'yes'}))
