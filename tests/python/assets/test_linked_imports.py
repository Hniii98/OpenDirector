"""Host-only import authorization, progress, cancellation and temporary playback."""
import shutil
import subprocess
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from opendirector_api.main import create_app
from test_linked_registration import linked


pytestmark = pytest.mark.cpu


def wait_for(client, url, state):
    deadline = monotonic() + 12
    while monotonic() < deadline:
        result = client.get(url)
        assert result.status_code == 200, result.text
        task = result.json()
        if task['status'] == state:
            return task
        if task['status'] in ('failed', 'completed', 'cancelled'):
            pytest.fail(str(task))
        sleep(.02)
    pytest.fail('timed out waiting for ' + state)


def test_only_desktop_can_authorize_and_failures_are_per_file(linked, tmp_path):
    store, session, cmd, _, side = linked
    pid = cmd.projectId
    base = f'/api/creation/projects/{pid}/linked-imports'
    source = tmp_path / 'frame.png'
    headers = {'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': session}
    token = {'X-OpenDirector-Media': 'b' * 64}
    directory = tmp_path / 'dropped-folder'
    directory.mkdir()
    payload = {'files': [str(source), str(tmp_path / 'missing.mp4'), str(directory), '']}
    with TestClient(create_app(store.local), headers=headers) as web:
        assert web.post(base, json=payload, headers=token).status_code == 404
    profile = tmp_path / 'profile'
    with TestClient(create_app(store.local, desktop_media=(profile, 'b' * 64)), headers=headers) as client:
        assert client.post(base, json=payload).status_code == 404
        assert client.post(base, json=payload, headers={'X-OpenDirector-Media': 'c' * 64}).status_code == 404
        assert not side.exists()
        response = client.post(base, json=payload, headers=token)
        assert response.status_code == 200, response.text
        assert str(tmp_path.name) not in response.text
        good, missing, folder, empty = response.json()
        assert [good['name'], folder['name']] == ['frame.png', 'dropped-folder']
        status = wait_for(client, base + '/' + good['importId'], 'completed')
        assert status['assetId'] == good['assetId']
        assert status['bytesRead'] == source.stat().st_size
        for failed in (missing, folder, empty):
            assert wait_for(client, base + '/' + failed['importId'], 'failed')['errorCode']
        assert len(store.snapshot(pid).assets) == 1
        assert not (side.parent / 'assets' / good['assetId']).exists()
        assert client.get(base + '/' + good['importId'] + '/content').status_code == 409


def test_cancelled_hash_cannot_publish_or_reopen_a_preview(linked, tmp_path, monkeypatch):
    from opendirector.application.library.linked_imports import LinkedImports

    store, session, cmd, _, side = linked
    pid = cmd.projectId
    base = f'/api/creation/projects/{pid}/linked-imports'
    blocked, release = Event(), Event()
    original = LinkedImports._hash

    def hold(self, task):
        blocked.set()
        assert release.wait(10)
        return original(self, task)

    monkeypatch.setattr(LinkedImports, '_hash', hold)
    app = create_app(store.local, desktop_media=(tmp_path / 'profile', 'a' * 64))
    headers = {'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': session}
    with TestClient(app, headers=headers) as client:
        source = tmp_path / 'frame.png'
        try:
            task, = client.post(base, json={'files': [str(source)]}, headers={'X-OpenDirector-Media': 'a' * 64}).json()
            assert blocked.wait(5)
            url = base + '/' + task['importId']
            assert client.get(url, headers={'X-OpenDirector-Session': str(uuid4())}).status_code in (403, 404, 409)
            response = client.get(url + '/content', headers={'Range': 'bytes=1-4'})
            assert response.status_code == 206 and response.content == source.read_bytes()[1:5]
            assert client.get(url + '/content', headers={'Range': 'bytes=9999-'}).status_code == 416
            assert client.delete(url).json()['status'] == 'cancelled'
            assert client.get(url + '/content').status_code == 409
            assert client.post(url + '/retry').status_code == 409
        finally:
            release.set()
    assert not store.snapshot(pid).assets and not side.exists()


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires FFmpeg')
def test_mixed_import_and_restart_seek_real_originals(linked, tmp_path, monkeypatch):
    store, session, cmd, _, side = linked
    pid = cmd.projectId
    base = f'/api/creation/projects/{pid}'
    headers = {'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': session}
    profile = tmp_path / 'profile'
    sources = [tmp_path / name for name in ('external.mkv', 'external.mp4', 'sound.wav', 'frame.png')]
    for source in sources[:3]:
        signal = 'sine=frequency=300' if source.suffix == '.wav' else 'color=c=blue:s=64x48:r=10'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', signal, '-t', '0.5', str(source)],
                       check=True, timeout=20)

    def desktop():
        return TestClient(create_app(store.local, desktop_media=(profile, 'd' * 64)), headers=headers)

    with desktop() as client:
        response = client.post(base + '/linked-imports', json={'files': list(map(str, sources))},
                               headers={'X-OpenDirector-Media': 'd' * 64})
        assert response.status_code == 200, response.text
        tasks = [wait_for(client, base + '/linked-imports/' + task['importId'], 'completed')
                 for task in response.json()]
        assert [task['kind'] for task in tasks] == ['video', 'video', 'audio', 'image']
        assert tasks[0]['metadata']['mimeType'] == 'video/x-matroska'
        assert not list((side.parent / 'assets').glob('*'))

    from opendirector.infrastructure import linked_bindings
    monkeypatch.setattr(linked_bindings, 'stream_identity', lambda stream: pytest.fail('unexpected full reread'))
    with desktop() as client:
        for task, source in zip(tasks, sources):
            url = base + '/assets/' + task['assetId'] + '/content?revision=1'
            data = source.read_bytes()
            for start in (0, len(data) // 2, len(data) - 9):
                response = client.get(url, headers={'Range': f'bytes={start}-{start+8}'})
                assert response.status_code == 206, response.text[:180]
                assert response.content == data[start:start+9]
            assert client.get(url, headers={'If-None-Match': response.headers['etag']}).status_code == 304
        sources[-1].unlink()
        assert client.get(url).status_code == 409
    with TestClient(create_app(store.local), headers=headers) as web:
        url = base + '/assets/' + tasks[0]['assetId'] + '/content'
        assert web.get(url).status_code == 409


def test_explicit_activation_retry_never_resubmits(linked, tmp_path, monkeypatch):
    from opendirector.application.library.linked_imports import LinkedImports
    from opendirector.infrastructure.linked_bindings import MediaBindings

    store, session, cmd, _, _ = linked
    pid = cmd.projectId
    bindings = store.media_bindings = MediaBindings(store, tmp_path / 'profile')
    imports = LinkedImports(store, lambda pid: None)
    activate = bindings.activate
    calls = []

    def interrupted(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise OSError()
        return activate(*args, **kwargs)

    monkeypatch.setattr(bindings, 'activate', interrupted)
    try:
        task, = imports.start(pid, session, [tmp_path / 'frame.png'])
        args = (pid, session, task['importId'])
        deadline = monotonic() + 5
        while not imports.status(*args)['errorCode'] and monotonic() < deadline:
            sleep(.01)
        assert imports.status(*args)['status'] == 'registered'
        assert imports.status(*args)['retryable']
        assert len(calls) == 1
        before = store.snapshot(pid)
        store.local.release(session)
        imports.retry(*args)
        deadline = monotonic() + 5
        while imports.status(*args)['status'] != 'completed' and monotonic() < deadline:
            sleep(.01)
        assert imports.status(*args)['status'] == 'completed'
        assert not imports.status(*args)['retryable']
        assert store.snapshot(pid) == before
        assert len(calls) == 2
        assert bindings.binding(pid, task['assetId']).command_id == task['commandId']
    finally:
        imports.close()


def test_cli_linked_selection_uses_desktop_grant_and_rejects_raw_paths(linked, tmp_path, monkeypatch):
    import httpx
    import json
    from opendirector import cli
    from typer.testing import CliRunner
    store, session, cmd, _, _ = linked
    pid = cmd.projectId
    source = tmp_path / 'frame.png'
    calls = []

    async def pick(action):
        calls.append(action)
        return [str(source)]

    monkeypatch.setenv('OPENDIRECTOR_API_URL', 'http://testserver')
    headers = {'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': session}
    desktop = create_app(store.local, desktop_media=(tmp_path / 'profile', 'a' * 64), pick_media=pick)
    with TestClient(desktop, headers=headers) as api:
        base = f'/api/creation/projects/{pid}'
        assert api.post(base + '/linked-media/actions', json=dict(action='select', files=[str(source)])).status_code == 422
        assert not calls
        original_client = httpx.Client

        def forward(request):
            response = api.request(request.method, str(request.url), headers=dict(request.headers), content=request.read())
            return httpx.Response(response.status_code, headers=response.headers, content=response.content)

        monkeypatch.setattr(cli.httpx, 'Client', lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(forward)))
        prefix = ['--project', str(pid), '--session', session, 'asset', 'linked']
        selected = CliRunner().invoke(cli.app, prefix + ['select'])
        assert selected.exit_code == 0, (selected.exception, selected.output)
        task, = json.loads(selected.output)['tasks']
        assert calls == ['select'] and str(tmp_path) not in selected.output
        wait_for(api, base + '/linked-imports/' + task['importId'], 'completed')
        status = CliRunner().invoke(cli.app, prefix + ['status'])
        assert status.exit_code == 0, status.exception
        assert json.loads(status.output)['links'][0]['assetId'] == task['assetId']
        # An invocation-owned lease must remain CLI while polling. The browser
        # heartbeat tries to change its kind and the session store rejects it.
        own = CliRunner().invoke(cli.app, ['--project', str(pid), 'asset', 'linked', 'select'])
        assert own.exit_code == 0, (own.exception, own.output)
        assert json.loads(own.output)['tasks'][0]['status'] == 'completed'


def test_relink_needs_native_grant_and_consolidation_uses_existing_binding(linked, tmp_path):
    store, session, cmd, _, side = linked
    pid = cmd.projectId
    base = f'/api/creation/projects/{pid}'
    headers = {'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': session}
    native = {'X-OpenDirector-Media': 'e' * 64}
    source = tmp_path / 'frame.png'
    app = create_app(store.local, desktop_media=(tmp_path / 'profile', 'e' * 64))
    with TestClient(app, headers=headers) as client:
        task, = client.post(base + '/linked-imports', json={'files': [str(source)]}, headers=native).json()
        wait_for(client, base + '/linked-imports/' + task['importId'], 'completed')
        url = base + '/linked-media'
        moved = source.rename(source.with_name('moved.png'))
        state, = client.get(url).json()
        assert state.pop('status') == 'offline'
        payload = {**state, 'operationId': str(uuid4()), 'candidate': str(moved)}
        assert client.post(url + '/relink', json=payload).status_code == 404
        response = client.post(url + '/relink', json=payload, headers=native)
        assert response.status_code == 200 and str(moved.name) not in response.text
        result = wait_for(client, url + '/operations/' + payload['operationId'], 'succeeded')
        assert result['receipt']['bindingVersion'] == 2
        state, = client.get(url).json()
        assert state.pop('status') == 'online'
        payload = {**state, 'operationId': str(uuid4())}
        assert client.post(url + '/consolidate', json=payload).status_code == 200
        result = wait_for(client, url + '/operations/' + payload['operationId'], 'succeeded')
        assert result['receipt']['storage'] == 'managed'
        assert client.get(url).json() == []
        assert not side.exists()
        assert (side.parent / 'assets' / task['assetId']).read_bytes() == moved.read_bytes()


def test_closing_temporary_range_stops_cleanly_without_truncating_fixed_length():
    import asyncio
    from io import BytesIO
    from types import SimpleNamespace
    from opendirector_api.creation import media_response
    from opendirector.domain.projects import ProjectError

    stream = BytesIO(b'x' * (2 * 1024 * 1024))
    metadata = SimpleNamespace(size=2 * 1024 * 1024, mimeType='video/mp4')
    closed = False

    def check():
        if closed:
            raise ProjectError('closed', 409, code='import_closed')

    async def consume():
        nonlocal closed
        response = media_response(stream, metadata, {}, 'bytes=0-', close=stream.close, check=check)
        assert response.status_code == 206 and 'content-length' not in response.headers
        assert response.headers['x-opendirector-preview-length'] == str(metadata.size)
        assert response.headers['content-range'] == 'bytes 0-2097151/2097152'
        assert len(await anext(response.body_iterator)) == 1024 * 1024
        closed = True
        with pytest.raises(StopAsyncIteration):
            await anext(response.body_iterator)
        assert stream.closed
        normal = media_response(BytesIO(), metadata, {}, 'bytes=3-7', close=lambda: None)
        assert normal.headers['content-length'] == '5'

    asyncio.run(consume())


def test_agent_requests_native_picker_and_reuses_storage_operations(linked, tmp_path):
    import asyncio
    import json
    from types import SimpleNamespace
    from opendirector.agent.tools import AgentTools
    from opendirector.application.library.linked_imports import LinkedImports
    from opendirector.infrastructure.model_configs import ModelConfigs
    from opendirector.infrastructure.linked_bindings import MediaBindings
    from pydantic import ValidationError

    store, session, cmd, _, side = linked
    pid = cmd.projectId
    store.media_bindings = MediaBindings(store, tmp_path / 'profile')
    source = tmp_path / 'frame.png'
    selections = []

    async def pick(action):
        selections.append(action)
        return [str(source)]

    imports = LinkedImports(store, lambda _: None, pick=pick)
    tools = AgentTools(store, SimpleNamespace(linked_imports=imports), ModelConfigs(tmp_path))
    turn = uuid4()

    async def call(action, **kwargs):
        return await tools.execute(pid, turn, session, str(uuid4()), 'linked_media', dict(action=action, **kwargs), [], None)

    async def exercise():
        with pytest.raises(ValidationError):
            await call('select', path=str(source))
        assert not selections
        selected = await call('select')
        assert str(tmp_path) not in json.dumps(selected)
        task, = selected['tasks']
        for _ in range(100):
            state = await call('status')
            if state['tasks'][0]['status'] == 'completed':
                break
            await asyncio.sleep(.05)
        item, = state['links']
        assert item.pop('status') == 'online' and item['assetId'] == task['assetId']
        for action in ('relink', 'consolidate'):
            operation = str(uuid4())
            await call(action, targets=[dict(item, operationId=operation)])
            for _ in range(100):
                result = await call('operation', operationId=operation)
                if result['status'] == 'succeeded':
                    break
                await asyncio.sleep(.05)
            assert result['status'] == 'succeeded'
            item['bindingVersion'] = 2
        assert not (await call('status'))['links']
        assert selections == ['select', 'relink']
        assert (side.parent / 'assets' / task['assetId']).read_bytes() == source.read_bytes()

    try:
        asyncio.run(exercise())
    finally:
        imports.close()
