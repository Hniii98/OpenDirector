"""Portable .canvas archives use actual dependencies and independent upload identities."""
import json
from threading import Event
import time
from uuid import UUID, uuid4
import zipfile

import pytest

from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.canvas_archive import CanvasArchives
from test_linked_reads import published
from test_linked_registration import linked, command

pytestmark = pytest.mark.cpu


@pytest.fixture
def archive(published, tmp_path):
    assets, session, asset, source, _ = published
    archives = CanvasArchives(assets)
    name = 'assets/frame.png'
    manifest = dict(magic='opendirector-canvas', formatVersion=2, document='canvas.json',
                    assets=[dict(path=name, mimeType='image/png', byteSize=asset.metadata.size,
                                 sha256=asset.fingerprint[7:])])
    target = tmp_path / 'move.canvas'
    args = (asset.projectId, target, manifest, '{"title":"Transfer"}', {name: [dict(assetId=str(asset.id))]})
    try:
        yield archives, args, source, session, name
    finally:
        archives.release()


def test_zip64_export_restore_after_original_removed(archive, monkeypatch):
    archives, args, source, session, name = archive
    monkeypatch.setattr(zipfile, 'ZIP64_LIMIT', 42)
    data = source.read_bytes()
    archives.export(*args)
    source.unlink()
    with zipfile.ZipFile(args[1]) as file:
        assert set(file.namelist()) == {'manifest.json', 'canvas.json', name}
        assert file.getinfo(name).extract_version >= 45
        assert file.read(name) == data
        assert 'linked-assets' not in file.read('manifest.json').decode()
    result = archives.unpack(session, args[1])
    operation = result['operationId']
    token = UUID(result['media'][name]['token'])
    args[1].unlink()
    store = archives.projects
    pid = uuid4()
    store.execute(command(pid, 'project.create', name='Restored'))
    store.open(pid, session)
    with pytest.raises(ProjectError):
        archives.stage(pid, str(uuid4()), operation, token, uuid4(), 'bad.png', 'image')
    for _ in range(2):
        handle = uuid4()
        archives.stage(pid, session, operation, token, handle, 'frame.png', 'image')
        receipt = archives.assets.execute(command(pid, 'asset.import', uploadHandle=handle,
                                          expectedKind='image', name='frame.png'), session=session)
        assert receipt.status == 'applied'
    archives.release(session, operation)
    first, second = store.snapshot(pid).assets
    assert first.id != second.id and first.fingerprint == second.fingerprint
    for item in (first, second):
        stream, _ = archives.assets.open_media(pid, item.id)
        with stream:
            assert stream.read() == data
    assert not list(store.state_dir.glob('canvas-import-*'))


@pytest.mark.parametrize('failure', ['missing', 'changed', 'duplicate', 'cancel'])
def test_failure_keeps_destination_and_cleans_partial(archive, failure):
    archives, args, source, session, name = archive
    args[1].write_bytes(b'original')
    cancel = Event()
    if failure == 'missing':
        source.unlink()
    if failure == 'changed':
        source.write_bytes(b'!' * source.stat().st_size)
    if failure == 'duplicate':
        args[-1][name].append(dict(assetId=str(uuid4())))
    if failure == 'cancel':
        cancel.set()
    with pytest.raises(ProjectError):
        archives.export(*args, cancel=cancel)
    assert args[1].read_bytes() == b'original'
    assert not list(source.parent.glob('.canvas-*'))


@pytest.mark.parametrize('bad', ['../escape', 'assets/../escape', 'assets/other:file', 'digest', 'crc'])
def test_last_entry_invalid_leaves_no_import(archive, bad):
    archives, args, source, session, name = archive
    if bad == 'digest':
        args[2]['assets'][0]['sha256'] = '0' * 64
    with zipfile.ZipFile(args[1], 'w') as file:
        file.writestr('manifest.json', json.dumps(args[2]))
        file.writestr('canvas.json', args[3])
        file.writestr(name, source.read_bytes())
        if bad not in ('digest', 'crc'):
            file.writestr(bad, b'bad')
    if bad == 'crc':
        args[1].write_bytes(args[1].read_bytes().replace(b'PNG', b'XYZ'))
    with pytest.raises(ProjectError) as error:
        archives.unpack(session, args[1])
    assert error.value.code == 'canvas_archive_invalid'
    assert not archives.staged and not list(archives.projects.state_dir.glob('canvas-import-*'))


def test_native_handoff_staging_integrity_and_session_cleanup(archive):
    from fastapi.testclient import TestClient
    from opendirector_api.main import create_app

    archives, args, source, session, name = archive
    pid, target, manifest, canvas, sources = args
    profile = archives.projects.media_bindings.database.parent
    base = f'/api/creation/projects/{pid}/canvas-archives'
    headers = {'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': session}
    token = {'X-OpenDirector-Media': 'd' * 64}
    with TestClient(create_app(archives.projects.local, desktop_media=(profile, 'd' * 64)), headers=headers) as client:
        payload = dict(path=str(target), manifest=manifest, canvas=canvas, sources=sources)
        assert client.post(base + '/export', json=payload).status_code == 404
        assert not target.exists()
        saved = client.post(base + '/export', json=payload, headers=token)
        assert saved.status_code == 200, saved.text
        assert client.post(base + '/open', json=dict(path=str(target))).status_code == 404
        opened = client.post(base + '/open', json=dict(path=str(target)), headers=token)
        assert opened.status_code == 200, opened.text
        assert str(target.parent) not in opened.text
        result = opened.json()
        operation = result['operationId']
        entry = result['media'][name]['token']
        endpoint = f'{base}/{operation}/uploads/{uuid4()}'
        media = dict(token=entry, name='frame.png', kind='image')
        assert client.put(endpoint, json=media, headers={'X-OpenDirector-Session': str(uuid4())}).status_code == 422
        staged, = archives.projects.state_dir.glob('canvas-import-*')
        (staged / entry).write_bytes(b'bad')
        failed = client.put(endpoint, json=media)
        assert failed.status_code == 409, failed.text
        assert client.delete(f'{base}/{operation}').status_code == 200
        assert not staged.exists()


@pytest.mark.parametrize('entry', ['canvas', 'manifest'])
def test_control_limits_are_symmetric_before_replacing_archive(archive, monkeypatch, entry):
    from opendirector.infrastructure import canvas_archive
    archives, args, _, session, _ = archive
    pid, target, manifest, _, sources = args
    canvas = json.dumps({'title': '片' * 200}, ensure_ascii=False)
    if entry == 'manifest':
        manifest['name'] = '片' * 300
    limit = max(len(canvas.encode()), len(json.dumps(manifest, ensure_ascii=False).encode()))
    monkeypatch.setattr(canvas_archive, 'CONTROL_LIMIT', limit)
    archives.export(pid, target, manifest, canvas, sources)
    previous = target.read_bytes()
    archives.unpack(session, target)
    if entry == 'manifest':
        manifest['name'] += 'x'
    else:
        canvas += ' '
    with pytest.raises(ProjectError) as rejected:
        archives.export(pid, target, manifest, canvas, sources)
    assert rejected.value.code == 'canvas_archive_invalid'
    assert target.read_bytes() == previous


def test_unpack_cancel_and_close_prevent_staging_resurrection(archive, monkeypatch):
    import threading
    from opendirector.infrastructure import canvas_archive

    archives, args, _, session, _ = archive
    archives.export(*args)
    entered = Event()
    proceed = Event()
    real_read_control = canvas_archive.read_control

    def gated_read(zip_file, name):
        data = real_read_control(zip_file, name)
        if name == 'canvas.json':
            entered.set()
            proceed.wait(5)
        return data

    monkeypatch.setattr(canvas_archive, 'read_control', gated_read)
    outcome = {}

    def run_unpack():
        try:
            outcome['result'] = archives.unpack(session, args[1])
        except BaseException as error:
            outcome['error'] = error

    worker = threading.Thread(target=run_unpack)
    worker.start()
    assert entered.wait(5)
    assert archives.active_count() == 1
    archives.release(session)
    proceed.set()
    worker.join(5)
    assert isinstance(outcome.get('error'), ProjectError)
    assert outcome['error'].code == 'canvas_archive_cancelled'
    assert archives.active_count() == 0
    assert not archives.staged
    assert not list(archives.projects.state_dir.glob('canvas-import-*'))


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError('timed out waiting for condition')
        time.sleep(0.01)


def test_export_opens_each_asset_once(archive, monkeypatch):
    archives, args, _, _, _ = archive
    real_open = archives.assets.open_media
    opened = []

    def spy_open(pid, asset_id, **kwargs):
        opened.append(asset_id)
        return real_open(pid, asset_id, **kwargs)

    monkeypatch.setattr(archives.assets, 'open_media', spy_open)
    archives.export(*args)
    assert len(opened) == 1


def test_close_drains_inflight_unpack_and_blocks_new_operations(archive, monkeypatch):
    import threading
    from opendirector.infrastructure import canvas_archive

    archives, args, _, session, _ = archive
    archives.export(*args)
    entered = Event()
    proceed = Event()
    real_read_control = canvas_archive.read_control

    def gated_read(zip_file, name):
        data = real_read_control(zip_file, name)
        if name == 'canvas.json':
            entered.set()
            proceed.wait(5)
        return data

    monkeypatch.setattr(canvas_archive, 'read_control', gated_read)
    errors = []

    def run_unpack():
        try:
            archives.unpack(session, args[1])
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=run_unpack)
    worker.start()
    assert entered.wait(5)
    closer = threading.Thread(target=archives.close)
    closer.start()
    def close_cancelled():
        with archives.lock:
            return archives.closed and all(ev.is_set() for _, ev in archives.inflight.values())
    wait_until(close_cancelled)
    proceed.set()
    worker.join(5)
    closer.join(5)
    assert not closer.is_alive()
    assert errors and errors[0].code == 'canvas_archive_cancelled'
    assert archives.active_count() == 0
    assert not archives.staged
    assert not list(archives.projects.state_dir.glob('canvas-import-*'))
    with pytest.raises(ProjectError) as closed:
        archives.unpack(session, args[1])
    assert closed.value.code == 'canvas_archive_cancelled'


def test_stage_copy_is_interruptible_by_release(archive, monkeypatch):
    import threading
    from opendirector.infrastructure import canvas_archive

    archives, args, _, session, name = archive
    archives.export(*args)
    unpacked = archives.unpack(session, args[1])
    operation = unpacked['operationId']
    token = UUID(unpacked['media'][name]['token'])
    store = archives.projects
    pid = uuid4()
    store.execute(command(pid, 'project.create', name='Interrupted'))
    store.open(pid, session)
    entered = Event()
    proceed = Event()
    real_chunks = canvas_archive.chunks

    def gated_chunks(source, *cancels):
        for data in real_chunks(source, *cancels):
            entered.set()
            proceed.wait(5)
            yield data

    monkeypatch.setattr(canvas_archive, 'chunks', gated_chunks)
    outcome = {}

    def run_stage():
        try:
            archives.stage(pid, session, operation, token, uuid4(), 'frame.png', 'image')
        except BaseException as error:
            outcome['error'] = error

    worker = threading.Thread(target=run_stage)
    worker.start()
    assert entered.wait(5)
    staged_task = archives.staged[session, operation]
    releaser = threading.Thread(target=archives.release, args=(session,))
    releaser.start()
    def release_cancelled():
        with archives.lock:
            return staged_task.cancel.is_set() and (session, operation) not in archives.staged
    wait_until(release_cancelled)
    proceed.set()
    worker.join(5)
    releaser.join(5)
    assert isinstance(outcome.get('error'), ProjectError)
    assert outcome['error'].code == 'canvas_archive_cancelled'
    assert archives.active_count() == 0
    assert not archives.staged
    assert not list(store.state_dir.glob('canvas-import-*'))


def test_enospc_maps_to_canvas_archive_space(archive, monkeypatch):
    import errno
    from opendirector.infrastructure import canvas_archive

    archives, args, source, session, name = archive
    archives.export(*args)
    unpacked = archives.unpack(session, args[1])
    operation = unpacked['operationId']
    token = UUID(unpacked['media'][name]['token'])
    store = archives.projects
    pid = uuid4()
    store.execute(command(pid, 'project.create', name='SpaceTest'))
    store.open(pid, session)

    def full(*_a, **_kw):
        raise OSError(errno.ENOSPC, 'No space left on device')

    monkeypatch.setattr(canvas_archive, 'copy_verified_asset', full)
    with pytest.raises(ProjectError) as export_err:
        archives.export(*args)
    assert export_err.value.code == 'canvas_archive_space' and export_err.value.status == 507
    assert not list(source.parent.glob('.canvas-*'))
    with pytest.raises(ProjectError) as stage_err:
        archives.stage(pid, session, operation, token, uuid4(), 'frame.png', 'image')
    assert stage_err.value.code == 'canvas_archive_space' and stage_err.value.status == 507
    archives.release(session, operation)
    assert not list(store.state_dir.glob('canvas-import-*'))


def test_linked_imports_preparing_count_tracks_archives(archive):
    from opendirector.application.library.linked_imports import LinkedImports

    archives, args, _, session, _ = archive
    imports = LinkedImports(archives.projects, lambda _pid: None)
    imports.archives = archives
    assert imports.preparing_count() == 0
    with imports.archives._track(session):
        assert imports.preparing_count() == 1
    assert imports.preparing_count() == 0
