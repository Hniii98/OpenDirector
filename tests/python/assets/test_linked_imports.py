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
