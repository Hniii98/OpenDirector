"""Global library: backup semantics, dedupe and the trash lifecycle.

Every test names the invariant it defends (docs/ASSET-LIBRARY-DESIGN.md §5).
"""
from io import BytesIO
import json
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

from fastapi.testclient import TestClient
from filelock import FileLock
from PIL import Image
import pytest

from opendirector.application.library.creation_assets import CreationAssets
from opendirector.application.library.library import Library
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.creation.library import LibraryIndex, LibraryMediaMetadata, LibraryOrigin
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure import library_store as library_store_module
from opendirector.infrastructure.creation_projects import CreationProjects
from opendirector.infrastructure.creation_uploads import CreationUploads
from opendirector.infrastructure.library_store import LibraryStore, digest
from opendirector.infrastructure.local_projects import LocalProjects
from opendirector_api.main import create_app
from process_helpers import held_file_lock
from project_paths import project_dir


pytestmark = pytest.mark.cpu


def png(color='purple', size=(13, 7)):
    buffer = BytesIO()
    Image.new('RGB', size, color).save(buffer, format='PNG')
    return buffer.getvalue()


def command(project_id, kind='project.create', **payload):
    return parse_command(dict(projectId=project_id, commandId=uuid4(), type=kind, payload=payload))


def make_store_case(tmp_path):
    return LocalProjects(tmp_path)


@pytest.fixture
def store(tmp_path):
    return make_store_case(tmp_path)


def make_app_case(tmp_path, store):
    return tmp_path, create_app(store)


@pytest.fixture
def app(tmp_path, store):
    return make_app_case(tmp_path, store)


def make_client_case(app):
    _, application = app
    return TestClient(application, headers={'X-OpenDirector-Request': '1'})


@pytest.fixture
def client(app):
    return make_client_case(app)


def upload(client, data=None, name='frame.png', mime='image/png'):
    return client.post(f'/api/library/items/upload?name={name}',
                       content=data if data is not None else png(),
                       headers={'content-type': mime})


def seed_canvas_asset(store, data=None):
    """Create a real project asset so canvas-origin imports have a source."""
    projects = CreationProjects(store)
    project_id, session = uuid4(), str(uuid4())
    projects.execute(command(project_id, name='Library source'))
    projects.open(project_id, session)
    handle = uuid4()
    writer = CreationUploads(projects).begin(project_id, handle, session, 'hero.png')
    try:
        writer.write(png() if data is None else data)
        info = writer.finish()
    finally:
        writer.abort()
    receipt = projects.execute(
        command(project_id, 'asset.import', uploadHandle=info.id,
                name=info.name, expectedKind=info.kind), session=session)
    asset_id = next((change.id for change in receipt.changed
                     if change.objectType == 'asset'), None)
    assert asset_id is not None, f'asset.import changed no asset: {receipt!r}'
    return project_id, asset_id


def test_upload_lists_and_serves_content(client):
    response = upload(client, name='cat.png')
    assert response.status_code == 200, response.text
    item = response.json()
    assert item['kind'] == 'asset' and item['state'] == 'active'
    assert item['mediaKind'] == 'image'
    assert item['origin']['type'] == 'upload'

    listing = client.get('/api/library/items').json()
    assert [row['id'] for row in listing] == [item['id']]

    content = client.get(f"/api/library/items/{item['id']}/content")
    assert content.status_code == 200
    assert content.headers['content-type'].startswith('image/png')
    assert Image.open(BytesIO(content.content)).size == (13, 7)


def test_media_kind_filters_and_search(client):
    upload(client, png('red'), 'red.png')
    upload(client, png('blue'), 'blue.png')
    upload(client, b'%PDF-1.4 hello', 'brief.pdf', mime='application/pdf')

    images = client.get('/api/library/items?mediaKind=image').json()
    files = client.get('/api/library/items?mediaKind=file').json()
    assert len(images) == 2 and len(files) == 1
    assert [row['name'] for row in client.get('/api/library/items?query=blue').json()] == ['blue.png']


def test_identical_bytes_are_stored_once(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    store = make_store_case(tmp_path)
    app = make_app_case(tmp_path, store)
    client = make_client_case(app)
    check_identical_bytes_are_stored_once(client, tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    store = make_store_case(tmp_path)
    app = make_app_case(tmp_path, store)
    client = make_client_case(app)
    check_trash_hides_item_but_keeps_bytes(client, tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    store = make_store_case(tmp_path)
    app = make_app_case(tmp_path, store)
    client = make_client_case(app)
    check_purge_keeps_blobs_still_referenced(client, tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    store = make_store_case(tmp_path)
    app = make_app_case(tmp_path, store)
    client = make_client_case(app)
    check_purge_rejects_active_items(client)


def check_identical_bytes_are_stored_once(client, tmp_path):
    """L6: content addressing keeps one blob for equal payloads."""
    payload = png('green')
    first = upload(client, payload, 'a.png').json()
    second = upload(client, payload, 'b.png').json()
    assert first['blob'] == second['blob']

    blobs = list((tmp_path / '.opendirector' / 'library' / 'blobs').iterdir())
    assert len(blobs) == 1


def check_trash_hides_item_but_keeps_bytes(client, tmp_path):
    """L4/L5: deleting only flips state; bytes stay until purged."""
    item = upload(client).json()
    trashed = client.post('/api/library/items/trash', json={'itemIds': [item['id']]})
    assert trashed.status_code == 200
    assert trashed.json()[0]['state'] == 'trashed'
    assert trashed.json()[0]['trashedAt']

    assert client.get('/api/library/items').json() == []
    assert len(client.get('/api/library/items?state=trashed').json()) == 1
    assert len(list((tmp_path / '.opendirector' / 'library' / 'blobs').iterdir())) == 1

    restored = client.post('/api/library/trash/restore', json={'itemIds': [item['id']]})
    assert restored.json()[0]['state'] == 'active'
    assert len(client.get('/api/library/items').json()) == 1


def check_purge_keeps_blobs_still_referenced(client, tmp_path):
    """L5: identical payloads survive until the last item is purged."""
    payload = png('orange')
    first = upload(client, payload, 'keep.png').json()
    second = upload(client, payload, 'drop.png').json()
    assert first['blob'] == second['blob']

    client.post('/api/library/items/trash', json={'itemIds': [second['id']]})
    purged = client.delete(f"/api/library/trash/{second['id']}")
    assert purged.status_code == 200
    assert len(list((tmp_path / '.opendirector' / 'library' / 'blobs').iterdir())) == 1

    client.post('/api/library/items/trash', json={'itemIds': [first['id']]})
    client.delete(f"/api/library/trash/{first['id']}")
    assert list((tmp_path / '.opendirector' / 'library' / 'blobs').iterdir()) == []


def check_purge_rejects_active_items(client):
    item = upload(client).json()
    assert client.delete(f"/api/library/trash/{item['id']}").status_code == 422
    assert client.get('/api/library/items').json()[0]['id'] == item['id']


def test_inline_canvas_media_is_backed_up_as_a_copy(client, tmp_path):
    """L1: media embedded in a canvas document (no asset id) still backs up."""
    payload = png('teal', (17, 11))
    project_id = uuid4()
    created = client.post(
        f'/api/library/items/from-canvas-inline?name=inline.png&project_id={project_id}',
        content=payload,
        headers={'content-type': 'image/png'},
    )
    assert created.status_code == 200, created.text
    item = created.json()
    assert item['origin']['type'] == 'canvas'
    assert item['origin']['projectId'] == str(project_id)
    assert item['mediaKind'] == 'image'
    assert item['metadata']['size'] == len(payload)

    served = client.get(f"/api/library/items/{item['id']}/content")
    assert served.status_code == 200
    assert served.content == payload

    # The bytes live in the library, not inside the project directory.
    assert (tmp_path / '.opendirector' / 'library' / 'blobs' / item['blob']).exists()


def test_inline_backup_rejects_an_empty_body(client):
    rejected = client.post(
        '/api/library/items/from-canvas-inline?name=empty.png',
        content=b'',
        headers={'content-type': 'image/png'},
    )
    assert rejected.status_code == 422


def test_canvas_import_is_a_backup_not_a_reference(app, client, store):
    """L1/L4: deleting the canvas copy must not disturb the library."""
    tmp_path, _ = app
    project_id, asset_id = seed_canvas_asset(store)

    imported = client.post('/api/library/items/from-canvas',
                           json={'projectId': str(project_id), 'assetId': str(asset_id),
                                 'name': 'hero (library)'})
    assert imported.status_code == 200, imported.text
    item = imported.json()
    assert item['origin']['type'] == 'canvas'
    assert item['origin']['projectId'] == str(project_id)

    # Remove the canvas-side file entirely, then prove the library still serves it.
    canvas_file = project_dir(tmp_path, project_id) / 'assets' / str(asset_id)
    assert canvas_file.exists()
    canvas_blob = item['blob']
    canvas_file.unlink()

    served = client.get(f"/api/library/items/{item['id']}/content")
    assert served.status_code == 200
    library_file = tmp_path / '.opendirector' / 'library' / 'blobs' / canvas_blob
    assert library_file.exists()


def test_subject_and_asset_payloads_stay_separate(client):
    """L2: subjects never masquerade as plain media."""
    item = upload(client).json()
    renamed = client.patch(f"/api/library/items/{item['id']}", json={'name': '新名字'})
    assert renamed.json()['name'] == '新名字'

    assert client.get(f"/api/library/items/{item['id']}/content").status_code == 200
    assert client.get('/api/library/items?kind=subject').json() == []


def test_trash_writes_nothing_inside_projects(client, tmp_path, store):
    """L4: the library never mutates canvas directories."""
    project_id, _ = seed_canvas_asset(store)
    directory = project_dir(tmp_path, project_id)
    before = {p.name: p.stat().st_mtime_ns for p in directory.rglob('*') if p.is_file()}

    item = upload(client).json()
    client.post('/api/library/items/trash', json={'itemIds': [item['id']]})
    client.delete('/api/library/trash')

    after = {p.name: p.stat().st_mtime_ns for p in directory.rglob('*') if p.is_file()}
    assert before == after


def test_item_content_supports_byte_ranges(client):
    payload = png('navy')
    item = upload(client, payload, 'range.png').json()
    url = f"/api/library/items/{item['id']}/content"

    full = client.get(url)
    assert full.status_code == 200 and full.content == payload
    assert full.headers['accept-ranges'] == 'bytes'

    partial = client.get(url, headers={'Range': 'bytes=2-9'})
    assert partial.status_code == 206 and partial.content == payload[2:10]
    assert partial.headers['content-range'] == f'bytes 2-9/{len(payload)}'
    assert partial.headers['content-length'] == '8'
    assert partial.headers['accept-ranges'] == 'bytes'
    assert client.get(url, headers={'Range': 'bytes=-8'}).content == payload[-8:]
    assert client.get(url, headers={'Range': 'bytes=8-'}).content == payload[8:]
    for invalid in ['bytes=900000-', 'bytes=9-1', 'bytes=-0', 'bytes=0-1,3-4', 'not-a-range']:
        rejected = client.get(url, headers={'Range': invalid})
        assert rejected.status_code == 416
        assert rejected.headers['content-range'] == f'bytes */{len(payload)}'


def test_upload_streams_and_stops_at_size_limit(app, client, monkeypatch):
    """Over-limit bodies are rejected while streaming, without consuming the rest."""
    import asyncio
    import httpx
    from opendirector.application.library import library as library_module

    tmp_path, application = app
    monkeypatch.setattr(library_module, 'MAX_LIBRARY_BYTES', 8)

    for path in ['/api/library/items/upload?name=big.bin',
                 '/api/library/items/from-canvas-inline?name=big.bin']:
        consumed = []

        async def chunks():
            for index in range(20):
                consumed.append(index)
                yield b'x' * 4

        async def run():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application),
                base_url='http://testserver',
                headers={'X-OpenDirector-Request': '1'},
            ) as streaming:
                return await streaming.post(
                    path, content=chunks(),
                    headers={'content-type': 'application/octet-stream'})

        response = asyncio.run(run())
        assert response.status_code == 413, response.text
        assert len(consumed) == 3
        assert client.get('/api/library/items').json() == []
        assert list((tmp_path / '.opendirector' / 'library' / 'blobs').iterdir()) == []


def test_upload_at_exact_limit_succeeds(client, monkeypatch):
    from opendirector.application.library import library as library_module

    monkeypatch.setattr(library_module, 'MAX_LIBRARY_BYTES', 8)
    response = upload(client, b'12345678', name='exact.bin', mime='application/octet-stream')
    assert response.status_code == 200, response.text
    item = response.json()
    assert item['metadata']['size'] == 8
    assert client.get(f"/api/library/items/{item['id']}/content").content == b'12345678'


def test_canvas_import_reuses_library_size_limit(app, client, store, monkeypatch):
    from opendirector.application.library import library as library_module

    tmp_path, _ = app
    payload = png('olive')
    project_id, asset_id = seed_canvas_asset(store, data=payload)
    body = {'projectId': str(project_id), 'assetId': str(asset_id), 'name': 'canvas.png'}

    monkeypatch.setattr(library_module, 'MAX_LIBRARY_BYTES', len(payload) - 1)
    rejected = client.post('/api/library/items/from-canvas', json=body)
    assert rejected.status_code == 413, rejected.text
    assert client.get('/api/library/items').json() == []
    assert list((tmp_path / '.opendirector' / 'library' / 'blobs').iterdir()) == []

    monkeypatch.setattr(library_module, 'MAX_LIBRARY_BYTES', len(payload))
    accepted = client.post('/api/library/items/from-canvas', json=body)
    assert accepted.status_code == 200, accepted.text
    item = accepted.json()
    assert item['metadata']['size'] == len(payload)
    assert client.get(f"/api/library/items/{item['id']}/content").content == payload


def test_startup_collect_removes_orphan_after_index_write_failure(tmp_path, monkeypatch):
    projects = make_store_case(tmp_path)
    client = make_client_case(make_app_case(tmp_path, projects))
    active_payload = png('red')
    trashed_payload = png('blue')
    active = upload(client, active_payload, 'active.png').json()
    trashed = upload(client, trashed_payload, 'trashed.png').json()
    assert client.post('/api/library/items/trash', json={'itemIds': [trashed['id']]}).status_code == 200

    library = Library(CreationProjects(projects))
    blobs = library.store.blobs
    orphan_payload = png('green')
    orphan = digest(orphan_payload)
    writer = library.begin_upload('orphan.png', 'image/png')
    writer.write(orphan_payload)
    with monkeypatch.context() as patch:
        def fail_write(*args, **kwargs):
            raise OSError('simulated index write failure')
        patch.setattr(library_store_module, 'write_json', fail_write)
        with pytest.raises(OSError, match='simulated index write failure'):
            writer.finish()
    writer.abort()
    assert (blobs / orphan).is_file()
    assert orphan not in library.store.index_path.read_text(encoding='utf-8')
    stale = blobs / '.library-stage-stale.tmp'
    stale.write_bytes(b'stale partial upload')

    restarted = make_client_case(make_app_case(tmp_path, make_store_case(tmp_path)))
    assert not (blobs / orphan).exists()
    assert not stale.exists()
    assert (blobs / active['blob']).is_file()
    assert (blobs / trashed['blob']).is_file()
    assert restarted.get(f"/api/library/items/{active['id']}/content").content == active_payload
    assert restarted.get(f"/api/library/items/{trashed['id']}/content").content == trashed_payload
    normal_payload = png('black')
    normal = upload(restarted, normal_payload, 'normal.png')
    assert normal.status_code == 200, normal.text
    normal_item = normal.json()
    assert (blobs / normal_item['blob']).is_file()
    assert restarted.get(f"/api/library/items/{normal_item['id']}/content").content == normal_payload


def test_startup_collect_removes_stale_staging_temp_and_sidecar(tmp_path):
    state = tmp_path / '.opendirector'
    store = LibraryStore(state)
    store.write(LibraryIndex())
    blobs = store.blobs
    with_sidecar = blobs / '.library-stage-abandoned.tmp'
    with_sidecar.write_bytes(b'partial')
    sidecar = blobs / '.library-stage-abandoned.tmp.lock'
    sidecar.write_bytes(b'')
    plain = blobs / '.library-stage-another.tmp'
    plain.write_bytes(b'partial')
    stale_sidecar = blobs / '.library-stage-orphan.tmp.lock'
    stale_sidecar.write_bytes(b'')

    LibraryStore(state)
    assert not with_sidecar.exists()
    assert not sidecar.exists()
    assert not plain.exists()
    assert not stale_sidecar.exists()


def test_startup_collect_preserves_in_flight_upload_staging(tmp_path):
    projects = make_store_case(tmp_path)
    library = Library(CreationProjects(projects))
    library.store.write(LibraryIndex())
    blobs = library.store.blobs
    stale = blobs / '.library-stage-abandoned.tmp'
    stale.write_bytes(b'abandoned')
    writer = library.begin_upload('stream.png', 'image/png')
    payload = png('magenta')
    writer.write(payload)
    active_temp = writer.blob.path
    assert active_temp.is_file()

    try:
        LibraryStore(tmp_path / '.opendirector')
        assert not stale.exists()
        assert active_temp.is_file()
        item = writer.finish()
    finally:
        writer.abort()
    assert (blobs / item.blob).is_file()
    assert not active_temp.exists()
    assert library.store.read_blob(item.blob) == payload
    assert list(blobs.iterdir()) == [blobs / item.blob]


def test_startup_collect_waits_for_library_lock(tmp_path):
    state = tmp_path / '.opendirector'
    store = LibraryStore(state)
    store.write(LibraryIndex())
    orphan = store.blobs / ('b' * 64)
    orphan.write_bytes(b'orphan')
    stale = store.blobs / '.library-stage-locked.tmp'
    stale.write_bytes(b'stale')

    holder = FileLock(str(store.root / 'library.lock'))
    holder.acquire()
    errors = []

    def reopen():
        try:
            LibraryStore(state)
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=reopen)
    thread.start()
    try:
        time.sleep(0.2)
        assert orphan.is_file() and stale.is_file()
    finally:
        holder.release()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []
    assert not orphan.exists()
    assert not stale.exists()


def test_startup_collect_respects_native_cross_process_library_lock(tmp_path, monkeypatch):
    state = tmp_path / '.opendirector'
    seed = LibraryStore(state)
    seed.write(LibraryIndex())
    orphan = seed.blobs / ('8' * 64)
    orphan.write_bytes(b'orphan')
    clock = [1000.0]
    monkeypatch.setattr(library_store_module.time, 'monotonic', lambda: clock[0])
    store = LibraryStore(state, maintain=False)
    lock_path = store.root / library_store_module.LOCK

    with held_file_lock(lock_path):
        assert store.ensure_maintained() is False
        assert store.maintenance_pending is True
        assert orphan.is_file()

    clock[0] = store._maintenance_next_attempt
    assert store.ensure_maintained() is True
    assert store.maintenance_pending is False
    assert not orphan.exists()
    assert lock_path.is_file()


def test_startup_collect_respects_cross_process_staging_lock(tmp_path):
    state = tmp_path / '.opendirector'
    store = LibraryStore(state)
    store.write(LibraryIndex())
    active = store.blobs / '.library-stage-active.tmp'
    active.write_bytes(b'partial')
    sidecar = store._staging_lock_path(active)

    with held_file_lock(sidecar):
        reopened = LibraryStore(state)
        assert reopened.maintenance_pending is False
        assert active.is_file()
        assert sidecar.is_file()

    LibraryStore(state)
    assert not active.exists()
    assert not sidecar.exists()


def test_startup_collect_fails_closed_on_unreadable_index(tmp_path):
    state = tmp_path / '.opendirector'
    store = LibraryStore(state)
    orphan = store.blobs / ('c' * 64)
    orphan.write_bytes(b'orphan')
    store.index_path.write_text('{broken', encoding='utf-8')

    reopened = LibraryStore(state)
    assert reopened.maintenance_pending is True
    assert orphan.is_file()
    assert reopened.index_path.read_text(encoding='utf-8') == '{broken'
    create_app(make_store_case(tmp_path))
    assert orphan.is_file()


def test_library_store_reused_by_services_and_canvas_commands(tmp_path, monkeypatch):
    from opendirector.application.library.subject_library import SubjectLibrary
    from opendirector.wiring import configure_runtime

    configure_runtime()
    projects = CreationProjects(make_store_case(tmp_path))
    calls = []
    original = LibraryStore._attempt_maintenance

    def counted(self, *, lock_timeout):
        calls.append(self.root)
        return original(self, lock_timeout=lock_timeout)

    monkeypatch.setattr(LibraryStore, '_attempt_maintenance', counted)
    first = Library(projects)
    second = Library(projects)
    subjects = SubjectLibrary(projects)
    assert first.store is second.store is subjects.library.store
    assert len(calls) == 1

    project_id, session = uuid4(), str(uuid4())
    assert projects.execute(command(project_id, name='Library reuse')).status == 'applied'
    projects.open(project_id, session)
    for index in range(2):
        receipt = projects.execute(command(
            project_id, 'canvas.show',
            item=dict(id=uuid4(), projectId=project_id, kind='text', title=f'Note {index}',
                      binding=dict(role='empty'))), session=session)
        assert receipt.status == 'applied', receipt.issues
    assert len(calls) == 1

    first.store.write(LibraryIndex())
    orphan = first.store.blobs / ('d' * 64)
    orphan.write_bytes(b'orphan')
    reopened = LibraryStore(tmp_path / '.opendirector')
    assert not orphan.exists()
    assert len(calls) == 2

    configure_runtime()
    third = Library(projects)
    assert third.store is not reopened
    assert third.store is not first.store
    assert len(calls) == 3


@pytest.mark.parametrize('scenario', [
    'missing-index', 'empty-object', 'missing-items', 'missing-version',
    'malformed', 'truncated', 'dangling-symlink', 'symlink',
    'invalid-item', 'dangling-reference',
])
def test_startup_collect_fails_closed_without_complete_persisted_index(tmp_path, scenario):
    projects = make_store_case(tmp_path)
    client = make_client_case(make_app_case(tmp_path, projects))
    active_payload = png('red')
    trashed_payload = png('blue')
    active = upload(client, active_payload, 'active.png').json()
    trashed = upload(client, trashed_payload, 'trashed.png').json()
    assert client.post('/api/library/items/trash', json={'itemIds': [trashed['id']]}).status_code == 200
    store = Library(CreationProjects(projects)).store
    blobs = store.blobs
    orphan_payload = b'orphan bytes'
    orphan = digest(orphan_payload)
    (blobs / orphan).write_bytes(orphan_payload)
    arbitrary = blobs / 'notes.txt'
    arbitrary.write_bytes(b'keep arbitrary')
    original_index = store.index_path.read_text(encoding='utf-8')
    if scenario == 'missing-index':
        store.index_path.unlink()
    elif scenario == 'empty-object':
        store.index_path.write_text('{}', encoding='utf-8')
    elif scenario == 'missing-items':
        store.index_path.write_text('{"version":1,"revision":2}', encoding='utf-8')
    elif scenario == 'missing-version':
        store.index_path.write_text('{"revision":1,"items":{}}', encoding='utf-8')
    elif scenario == 'malformed':
        store.index_path.write_text('{broken', encoding='utf-8')
    elif scenario == 'truncated':
        store.index_path.write_text(original_index[:len(original_index) // 2], encoding='utf-8')
    elif scenario == 'dangling-symlink':
        store.index_path.unlink()
        try:
            store.index_path.symlink_to(tmp_path / 'missing-index.json')
        except OSError:
            pytest.skip('symlinks unavailable')
    elif scenario == 'symlink':
        target = tmp_path / 'index-target.json'
        target.write_text(original_index, encoding='utf-8')
        store.index_path.unlink()
        try:
            store.index_path.symlink_to(target)
        except OSError:
            pytest.skip('symlinks unavailable')
    elif scenario == 'invalid-item':
        data = json.loads(original_index)
        item_id = next(iter(data['items']))
        data['items'][item_id] = {}
        store.index_path.write_text(json.dumps(data), encoding='utf-8')
    elif scenario == 'dangling-reference':
        data = json.loads(original_index)
        item_id = next(iter(data['items']))
        data['items'][item_id]['blob'] = 'f' * 64
        store.index_path.write_text(json.dumps(data), encoding='utf-8')

    reopened = LibraryStore(tmp_path / '.opendirector')
    assert reopened.maintenance_pending is True
    assert (blobs / orphan).is_file()
    assert (blobs / active['blob']).is_file()
    assert (blobs / trashed['blob']).is_file()
    assert arbitrary.read_bytes() == b'keep arbitrary'

    if store.index_path.is_symlink():
        store.index_path.unlink()
    store.index_path.write_text(original_index, encoding='utf-8')
    restored = LibraryStore(tmp_path / '.opendirector')
    assert restored.maintenance_pending is False
    assert not (blobs / orphan).exists()
    assert arbitrary.read_bytes() == b'keep arbitrary'
    assert restored.read_blob(active['blob']) == active_payload
    assert restored.read_blob(trashed['blob']) == trashed_payload


def test_startup_collect_reads_persisted_index_once(tmp_path, monkeypatch):
    state = tmp_path / '.opendirector'
    seed = LibraryStore(state)
    seed.write(LibraryIndex())
    orphan = seed.blobs / ('9' * 64)
    orphan.write_bytes(b'orphan')
    calls = []
    original = LibraryStore._read_valid_index

    def counted(self, *, require_blobs):
        calls.append(require_blobs)
        return original(self, require_blobs=require_blobs)

    monkeypatch.setattr(LibraryStore, '_read_valid_index', counted)
    reopened = LibraryStore(state)
    assert calls == [True]
    assert reopened.maintenance_pending is False
    assert not orphan.exists()


def test_maintenance_release_failure_remains_pending_and_recovers(tmp_path, monkeypatch):
    state = tmp_path / '.opendirector'
    seed = LibraryStore(state)
    seed.write(LibraryIndex())
    orphan = seed.blobs / ('7' * 64)
    orphan.write_bytes(b'orphan')
    clock = [1000.0]
    monkeypatch.setattr(library_store_module.time, 'monotonic', lambda: clock[0])
    store = LibraryStore(state, maintain=False)
    original_release = store.lock.release

    def failing_release():
        original_release()
        raise OSError('release failed')

    monkeypatch.setattr(store.lock, 'release', failing_release)
    assert store.ensure_maintained() is False
    assert store.maintenance_pending is True
    assert not orphan.exists()

    monkeypatch.setattr(store.lock, 'release', original_release)
    clock[0] = store._maintenance_next_attempt
    assert store.ensure_maintained() is True
    assert store.maintenance_pending is False


def test_maintenance_direct_release_failure_remains_pending_and_recovers(tmp_path, monkeypatch):
    state = tmp_path / '.opendirector'
    seed = LibraryStore(state)
    seed.write(LibraryIndex())
    orphan = seed.blobs / ('6' * 64)
    orphan.write_bytes(b'orphan')
    clock = [1000.0]
    monkeypatch.setattr(library_store_module.time, 'monotonic', lambda: clock[0])
    store = LibraryStore(state, maintain=False)
    original_release = store.lock.release

    def failing_release():
        original_release()
        raise OSError('release failed')

    monkeypatch.setattr(store.lock, 'release', failing_release)
    assert store.maintain() is None
    assert store.maintenance_pending is True
    assert not orphan.exists()
    assert store._maintenance_failures == 1

    monkeypatch.setattr(store.lock, 'release', original_release)
    assert store.maintain() == []
    assert store.maintenance_pending is False


def test_startup_collect_preserves_staging_sidecar_when_content_delete_fails(tmp_path, monkeypatch):
    state = tmp_path / '.opendirector'
    store = LibraryStore(state)
    store.write(LibraryIndex())
    staging = store.blobs / '.library-stage-blocked.tmp'
    staging.write_bytes(b'partial upload')
    sidecar = store._staging_lock_path(staging)
    sidecar.write_bytes(b'')
    before = sidecar.stat()
    original_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        if self == staging:
            raise PermissionError('open handle')
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', failing_unlink)
    reopened = LibraryStore(state)
    assert reopened.maintenance_pending is True
    assert staging.read_bytes() == b'partial upload'
    assert sidecar.is_file()
    after = sidecar.stat()
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    if os.name == 'nt':
        assert after.st_mtime_ns == before.st_mtime_ns

    monkeypatch.setattr(Path, 'unlink', original_unlink)
    recovered = LibraryStore(state)
    assert recovered.maintenance_pending is False
    assert not staging.exists()
    assert not sidecar.exists()


def test_startup_collect_preserves_staging_sidecar_with_open_content_on_windows(tmp_path):
    if os.name != 'nt':
        pytest.skip('requires Windows open-handle sharing semantics')
    state = tmp_path / '.opendirector'
    store = LibraryStore(state)
    payload = png('orange')
    sha = store.put_blob(payload)
    item = store.new_asset(
        sha, 'referenced.png', 'image/png', LibraryOrigin(type='upload'),
        LibraryMediaMetadata(mimeType='image/png', size=len(payload)))
    with store.transaction() as tx:
        tx.index = Library._with_item(tx.index, item)
    staging = store.blobs / '.library-stage-open.tmp'
    staging.write_bytes(b'partial upload')
    sidecar = store._staging_lock_path(staging)
    sidecar.write_bytes(b'')
    before = sidecar.stat()
    with staging.open('rb'):
        reopened = LibraryStore(state)
        assert reopened.maintenance_pending is True
        assert staging.read_bytes() == b'partial upload'
        assert sidecar.is_file()
        after = sidecar.stat()
        assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
        assert after.st_mtime_ns == before.st_mtime_ns

    recovered = LibraryStore(state)
    assert recovered.maintenance_pending is False
    assert not staging.exists()
    assert not sidecar.exists()
    assert (store.blobs / sha).read_bytes() == payload
    assert recovered.read().items[item.id].blob == sha


def test_abort_preserves_staging_sidecar_when_content_delete_fails(tmp_path, monkeypatch):
    state = tmp_path / '.opendirector'
    store = LibraryStore(state)
    store.write(LibraryIndex())
    writer = store.open_blob_writer()
    writer.write(b'partial')
    staging = writer.path
    sidecar = writer.lock_path
    before = sidecar.stat()
    original_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        if self == staging:
            raise PermissionError('open handle')
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', failing_unlink)
    with pytest.raises(PermissionError, match='open handle'):
        writer.abort()
    assert staging.read_bytes() == b'partial'
    assert sidecar.is_file()
    after = sidecar.stat()
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    if os.name == 'nt':
        assert after.st_mtime_ns == before.st_mtime_ns

    monkeypatch.setattr(Path, 'unlink', original_unlink)
    recovered = LibraryStore(state)
    assert recovered.maintenance_pending is False
    assert not staging.exists()
    assert not sidecar.exists()


def test_commit_preserves_staging_sidecar_when_duplicate_cleanup_fails(tmp_path, monkeypatch):
    state = tmp_path / '.opendirector'
    store = LibraryStore(state)
    store.write(LibraryIndex())
    payload = b'duplicate bytes'
    sha = store.put_blob(payload)
    item = store.new_asset(
        sha, 'duplicate.bin', 'application/octet-stream', LibraryOrigin(type='upload'),
        LibraryMediaMetadata(mimeType='application/octet-stream', size=len(payload)))
    with store.transaction() as tx:
        tx.index = Library._with_item(tx.index, item)
    writer = store.open_blob_writer()
    writer.write(payload)
    staging = writer.path
    sidecar = writer.lock_path
    before = sidecar.stat()
    original_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        if self == staging:
            raise PermissionError('open handle')
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', failing_unlink)
    with pytest.raises(PermissionError, match='open handle'):
        writer.commit()
    assert staging.read_bytes() == payload
    assert sidecar.is_file()
    after = sidecar.stat()
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    if os.name == 'nt':
        assert after.st_mtime_ns == before.st_mtime_ns

    monkeypatch.setattr(Path, 'unlink', original_unlink)
    recovered = LibraryStore(state)
    assert recovered.maintenance_pending is False
    assert not staging.exists()
    assert not sidecar.exists()
    assert recovered.read_blob(sha) == payload


def test_startup_collect_reclaims_orphan_from_initialized_empty_index(tmp_path, monkeypatch):
    projects = CreationProjects(make_store_case(tmp_path))
    library = Library(projects)
    assert json.loads(library.store.index_path.read_text(encoding='utf-8')) == {
        'version': 1, 'revision': 1, 'items': {}}
    payload = b'first upload bytes'
    orphan = digest(payload)
    writer = library.begin_upload('first.bin', 'application/octet-stream')
    writer.write(payload)
    with monkeypatch.context() as patch:
        def fail_write(*args, **kwargs):
            raise OSError('simulated index write failure')
        patch.setattr(library_store_module, 'write_json', fail_write)
        with pytest.raises(OSError, match='simulated index write failure'):
            writer.finish()
    writer.abort()
    assert (library.store.blobs / orphan).is_file()
    reopened = LibraryStore(tmp_path / '.opendirector')
    assert not (reopened.blobs / orphan).exists()
    assert reopened.maintenance_pending is False


def test_startup_collect_preserves_active_legacy_sidecar_less_staging(tmp_path):
    state = tmp_path / '.opendirector'
    writer_store = LibraryStore(state)
    blobs = writer_store.blobs
    legacy_temp = blobs / '.library-legacy12.tmp'
    payload = png('teal')
    with legacy_temp.open('wb') as stream:
        stream.write(payload[:8])
        stream.flush()
        maintenance = LibraryStore(state)
        assert maintenance.maintenance_pending is False
        assert legacy_temp.is_file()
        assert legacy_temp.stat().st_size == 8
        stream.write(payload[8:])
        stream.flush()
        os.fsync(stream.fileno())
    sha = digest(payload)
    os.replace(legacy_temp, writer_store.blob_path(sha))
    item = writer_store.new_asset(
        sha, 'legacy.png', 'image/png', LibraryOrigin(type='upload'),
        LibraryMediaMetadata(mimeType='image/png', size=len(payload)))
    with writer_store.transaction() as tx:
        tx.index = Library._with_item(tx.index, item)
    refreshed = LibraryStore(state)
    assert refreshed.maintenance_pending is False
    assert refreshed.read_blob(sha) == payload
    assert refreshed.read().items[item.id].blob == sha
    assert not legacy_temp.exists()


def test_startup_collect_preserves_legacy_sidecar_less_staging(tmp_path):
    state = tmp_path / '.opendirector'
    store = LibraryStore(state)
    store.write(LibraryIndex())
    old_legacy = store.blobs / '.library-old00001.tmp'
    old_legacy.write_bytes(b'old legacy')
    old = time.time() - 30 * 24 * 60 * 60
    os.utime(old_legacy, (old, old))
    fresh_legacy = store.blobs / '.library-fresh001.tmp'
    fresh_legacy.write_bytes(b'fresh legacy')
    original_index = store.index_path.read_text(encoding='utf-8')

    reopened = LibraryStore(state)
    assert reopened.maintenance_pending is False
    assert old_legacy.read_bytes() == b'old legacy'
    assert fresh_legacy.read_bytes() == b'fresh legacy'
    assert store.index_path.read_text(encoding='utf-8') == original_index

    store.index_path.unlink()
    missing = LibraryStore(state)
    assert missing.maintenance_pending is True
    assert old_legacy.is_file()
    assert fresh_legacy.is_file()
    assert not store.index_path.exists()

    store.index_path.write_text('{broken', encoding='utf-8')
    damaged = LibraryStore(state)
    assert damaged.maintenance_pending is True
    assert old_legacy.is_file()
    assert fresh_legacy.is_file()
    assert store.index_path.read_text(encoding='utf-8') == '{broken'

    store.index_path.write_text(original_index, encoding='utf-8')
    restored = LibraryStore(state)
    assert restored.maintenance_pending is False
    assert old_legacy.read_bytes() == b'old legacy'
    assert fresh_legacy.read_bytes() == b'fresh legacy'


def test_maintenance_pending_retries_after_index_recovery(tmp_path, monkeypatch):
    from opendirector.application.library.subject_library import SubjectLibrary
    from opendirector.wiring import configure_runtime

    state = tmp_path / '.opendirector'
    seed = LibraryStore(state)
    seed.write(LibraryIndex())
    orphan = seed.blobs / ('e' * 64)
    orphan.write_bytes(b'orphan')
    original_index = seed.index_path.read_text(encoding='utf-8')
    seed.index_path.write_text('{broken', encoding='utf-8')
    clock = [1000.0]
    monkeypatch.setattr(library_store_module.time, 'monotonic', lambda: clock[0])
    configure_runtime()
    projects = CreationProjects(make_store_case(tmp_path))
    calls = []
    original = LibraryStore._attempt_maintenance

    def counted(self, *, lock_timeout):
        calls.append((self.root, lock_timeout))
        return original(self, lock_timeout=lock_timeout)

    monkeypatch.setattr(LibraryStore, '_attempt_maintenance', counted)
    first = Library(projects)
    assert len(calls) == 1
    assert first.store.maintenance_pending is True
    assert orphan.is_file()

    second = Library(projects)
    assert second.store is first.store
    assert len(calls) == 1
    assert second.store.maintenance_pending is True

    first.store.index_path.write_text(original_index, encoding='utf-8')
    clock[0] += library_store_module.MAINTENANCE_RETRY_MAX_SECONDS
    third = Library(projects)
    assert third.store is first.store
    assert len(calls) == 2
    assert third.store.maintenance_pending is False
    assert not orphan.exists()

    fourth = SubjectLibrary(projects)
    assert fourth.library.store is first.store
    assert len(calls) == 2
    assert first.store.read().items == {}
    assert len(calls) == 2


def test_blocked_library_maintenance_does_not_block_other_library(tmp_path, monkeypatch):
    from opendirector.wiring import configure_runtime

    configure_runtime()
    root_a = tmp_path / 'a'
    root_b = tmp_path / 'b'
    root_a.mkdir()
    root_b.mkdir()
    projects_a = CreationProjects(LocalProjects(root_a))
    projects_b = CreationProjects(LocalProjects(root_b))
    library_root_a = (root_a / '.opendirector' / 'library').resolve()
    started = threading.Event()
    release = threading.Event()
    original_collect = LibraryStore._collect_locked

    def blocking_collect(self, index):
        if self.root.resolve() == library_root_a:
            started.set()
            assert release.wait(timeout=5)
        return original_collect(self, index)

    monkeypatch.setattr(LibraryStore, '_collect_locked', blocking_collect)
    opened_a = []
    opened_b = []
    errors = []

    def open_a():
        try:
            opened_a.append(Library(projects_a))
        except BaseException as error:
            errors.append(error)

    def open_b():
        try:
            opened_b.append(Library(projects_b))
        except BaseException as error:
            errors.append(error)

    thread_a = threading.Thread(target=open_a)
    thread_a.start()
    assert started.wait(timeout=5)
    thread_b = threading.Thread(target=open_b)
    thread_b.start()
    try:
        thread_b.join(timeout=2)
        assert not thread_b.is_alive()
    finally:
        release.set()
        thread_a.join(timeout=5)
        thread_b.join(timeout=5)
    assert not thread_a.is_alive()
    assert errors == []
    assert len(opened_b) == 1
    assert opened_b[0].list() == []
    assert opened_b[0].store.maintenance_pending is False
    assert len(opened_a) == 1
    assert opened_a[0].store.maintenance_pending is False


def test_maintenance_retry_backs_off_and_recovers(tmp_path, monkeypatch):
    state = tmp_path / '.opendirector'
    seed = LibraryStore(state)
    seed.write(LibraryIndex())
    orphan = seed.blobs / ('1' * 64)
    orphan.write_bytes(b'orphan')
    original_index = seed.index_path.read_text(encoding='utf-8')
    seed.index_path.write_text('{broken', encoding='utf-8')
    clock = [1000.0]
    monkeypatch.setattr(library_store_module.time, 'monotonic', lambda: clock[0])
    store = LibraryStore(state, maintain=False)
    calls = []
    original = LibraryStore._attempt_maintenance

    def counted(self, *, lock_timeout):
        calls.append((self.root, lock_timeout))
        return original(self, lock_timeout=lock_timeout)

    monkeypatch.setattr(LibraryStore, '_attempt_maintenance', counted)
    assert store.ensure_maintained() is False
    assert len(calls) == 1
    assert calls[0][1] == 0.0
    assert store.maintenance_pending is True
    assert orphan.is_file()
    assert store._maintenance_next_attempt == pytest.approx(
        clock[0] + library_store_module.MAINTENANCE_RETRY_BASE_SECONDS)
    assert store.ensure_maintained() is False
    assert len(calls) == 1
    with pytest.raises(ProjectError):
        store.read()
    assert len(calls) == 1

    expected = [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0]
    delays = [store._maintenance_next_attempt - clock[0]]
    for _ in expected[1:]:
        clock[0] = store._maintenance_next_attempt
        assert store.ensure_maintained() is False
        delays.append(store._maintenance_next_attempt - clock[0])
    assert delays == pytest.approx(expected)
    assert len(calls) == len(expected)

    store.index_path.write_text(original_index, encoding='utf-8')
    clock[0] = store._maintenance_next_attempt
    assert store.ensure_maintained() is True
    assert len(calls) == len(expected) + 1
    assert store.maintenance_pending is False
    assert not orphan.exists()
    assert store.ensure_maintained() is True
    assert len(calls) == len(expected) + 1
    assert store.read().items == {}


def test_maintenance_retry_single_flight_skips_duplicate_attempt(tmp_path, monkeypatch):
    state = tmp_path / '.opendirector'
    seed = LibraryStore(state)
    seed.write(LibraryIndex())
    store = LibraryStore(state, maintain=False)
    started = threading.Event()
    release = threading.Event()
    calls = []
    original_collect = LibraryStore._collect_locked

    def blocking_collect(self, index):
        calls.append(self.root)
        started.set()
        assert release.wait(timeout=5)
        return original_collect(self, index)

    monkeypatch.setattr(LibraryStore, '_collect_locked', blocking_collect)
    result = []

    def run():
        result.append(store.ensure_maintained())

    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(timeout=5)
    try:
        assert store.ensure_maintained() is False
        assert len(calls) == 1
        assert store.maintenance_pending is True
    finally:
        release.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert result == [True]
    assert store.maintenance_pending is False
    assert len(calls) == 1


def test_pending_read_fails_closed_on_held_library_lock(tmp_path, monkeypatch):
    state = tmp_path / '.opendirector'
    seed = LibraryStore(state)
    seed.write(LibraryIndex())
    orphan = seed.blobs / ('2' * 64)
    orphan.write_bytes(b'orphan')
    legacy = seed.blobs / '.library-old00001.tmp'
    legacy.write_bytes(b'legacy')
    store = LibraryStore(state, maintain=False)
    calls = []
    original = LibraryStore._attempt_maintenance

    def counted(self, *, lock_timeout):
        calls.append(lock_timeout)
        return original(self, lock_timeout=lock_timeout)

    monkeypatch.setattr(LibraryStore, '_attempt_maintenance', counted)
    holder = FileLock(str(store.root / library_store_module.LOCK))
    holder.acquire()
    try:
        started = time.monotonic()
        with pytest.raises(ProjectError) as captured:
            store.read()
        elapsed = time.monotonic() - started
    finally:
        holder.release()
    error = captured.value
    assert error.code == 'storage_busy'
    assert error.status == 409
    assert str(error) == '库索引暂时不可用，请稍后重试。'
    assert elapsed < 2.0
    assert calls == [0.0]
    assert store.maintenance_pending is True
    assert orphan.is_file()
    assert legacy.is_file()
    assert store.index_path.is_file()


def test_automatic_maintenance_retry_fails_closed_on_lock_contention(tmp_path):
    state = tmp_path / '.opendirector'
    seed = LibraryStore(state)
    seed.write(LibraryIndex())
    store = LibraryStore(state, maintain=False)
    holder = FileLock(str(store.root / library_store_module.LOCK))
    holder.acquire()
    try:
        started = time.monotonic()
        assert store.ensure_maintained() is False
        elapsed = time.monotonic() - started
    finally:
        holder.release()
    assert elapsed < 1.0
    assert store.maintenance_pending is True


@pytest.mark.parametrize('scenario', ['missing-index', 'empty-object', 'missing-items', 'malformed'])
def test_library_operations_fail_closed_when_index_damaged(tmp_path, scenario, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(library_store_module.time, 'monotonic', lambda: clock[0])
    projects = make_store_case(tmp_path)
    client = make_client_case(make_app_case(tmp_path, projects))
    active_payload = png('red')
    trashed_payload = png('blue')
    active = upload(client, active_payload, 'active.png').json()
    trashed = upload(client, trashed_payload, 'trashed.png').json()
    assert client.post('/api/library/items/trash', json={'itemIds': [trashed['id']]}).status_code == 200
    store = Library(CreationProjects(projects)).store
    blobs = store.blobs
    orphan_payload = b'orphan bytes'
    orphan = digest(orphan_payload)
    (blobs / orphan).write_bytes(orphan_payload)
    arbitrary = blobs / 'notes.txt'
    arbitrary.write_bytes(b'keep arbitrary')
    original_index = store.index_path.read_text(encoding='utf-8')
    if scenario == 'missing-index':
        store.index_path.unlink()
        damaged_index = None
    elif scenario == 'empty-object':
        damaged_index = '{}'
        store.index_path.write_text(damaged_index, encoding='utf-8')
    elif scenario == 'missing-items':
        damaged_index = '{"version":1,"revision":2}'
        store.index_path.write_text(damaged_index, encoding='utf-8')
    else:
        damaged_index = '{broken'
        store.index_path.write_text(damaged_index, encoding='utf-8')

    reopened = LibraryStore(tmp_path / '.opendirector')
    assert reopened.maintenance_pending is True
    with pytest.raises(ProjectError):
        reopened.read()
    service = Library(CreationProjects(make_store_case(tmp_path)))
    with pytest.raises(ProjectError):
        service.list()
    assert service.store.maintenance_pending is True
    with pytest.raises(ProjectError):
        service.upload(b'rejected bytes', 'rejected.bin', 'application/octet-stream')
    with pytest.raises(ProjectError):
        service.purge()
    with pytest.raises(ProjectError):
        reopened.collect(LibraryIndex())
    with pytest.raises(ProjectError):
        with reopened.transaction():
            pass

    if damaged_index is None:
        assert not store.index_path.exists()
    else:
        assert store.index_path.read_text(encoding='utf-8') == damaged_index
    assert (blobs / active['blob']).is_file()
    assert (blobs / trashed['blob']).is_file()
    assert (blobs / orphan).is_file()
    assert arbitrary.read_bytes() == b'keep arbitrary'
    assert list(blobs.glob('.library-stage-*.tmp')) == []

    store.index_path.write_text(original_index, encoding='utf-8')
    clock[0] += library_store_module.MAINTENANCE_RETRY_MAX_SECONDS
    assert [str(item.id) for item in service.list()] == [active['id']]
    assert service.store.maintenance_pending is False
    assert not (blobs / orphan).exists()
    assert arbitrary.read_bytes() == b'keep arbitrary'
    assert service.content(active['id'])[0] == active_payload
    assert service.content(trashed['id'])[0] == trashed_payload
    restored = LibraryStore(tmp_path / '.opendirector')
    assert restored.maintenance_pending is False
    assert arbitrary.read_bytes() == b'keep arbitrary'
    assert restored.read_blob(active['blob']) == active_payload
    assert restored.read_blob(trashed['blob']) == trashed_payload
    restored_index = restored.read()
    assert {str(item.id): item.state for item in restored_index.items.values()} == {
        active['id']: 'active', trashed['id']: 'trashed'}
