"""Integration tests for LinkedMediaService, CreationAssets, and CreationHistory."""
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import shutil
import threading
import time
from uuid import UUID, uuid4

import pytest

from opendirector.application.creation.creation_canvas import CreationCanvas
from opendirector.application.creation.creation_history import CreationHistory
from opendirector.application.library.creation_assets import CreationAssets
from opendirector.application.library.linked_media import LinkedMediaService
from opendirector.domain.creation.assets import Asset, AssetProvenance, MediaMetadata
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.creation_projects import CreationProjects
from opendirector.infrastructure.link_registry import SqliteLinkRegistry
from opendirector.infrastructure.local_projects import LocalProjects
from opendirector.wiring import configure_runtime


def _make_png(color=(12, 34, 56)) -> bytes:
    from io import BytesIO
    from PIL import Image
    buf = BytesIO()
    Image.new('RGB', (16, 16), color).save(buf, format='PNG')
    return buf.getvalue()


def _make_project(tmp_path: Path):
    configure_runtime()
    local = LocalProjects(tmp_path / 'workspace')
    projects = CreationProjects(local)
    pid = uuid4()
    session = str(uuid4())
    projects.execute(parse_command({
        'projectId': pid,
        'commandId': uuid4(),
        'type': 'project.create',
        'payload': {'name': 'Linked Test'},
    }))
    projects.open(pid, session)
    assets = CreationAssets(projects)
    linked = LinkedMediaService(projects, assets)
    return local, projects, assets, linked, pid, session


def _wait_imports(linked: LinkedMediaService, pid: UUID, *, timeout: float = 10.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        items = linked.list_imports(pid)
        if items and all(item['status'] in {'registered', 'failed', 'cancelled'} for item in items):
            return items
        time.sleep(0.02)
    return linked.list_imports(pid)


def test_in_place_import_creates_no_managed_copy_and_preserves_legacy_managed_digest(tmp_path: Path):
    _, projects, assets, linked, pid, session = _make_project(tmp_path)
    media_dir = tmp_path / 'external'
    media_dir.mkdir()
    img_bytes = _make_png((10, 20, 30))
    clip = media_dir / 'shot1.png'
    clip.write_bytes(img_bytes)

    op_id = uuid4()
    grant = linked.register_grant(pid, location=str(media_dir), scope_kind='files', allowed_paths=['shot1.png'])
    recs = linked.start_import(pid, grant['grantId'], ['shot1.png'], session=session, operation_id=op_id, run_async=False)
    assert recs[0]['status'] == 'registered'
    aid = UUID(recs[0]['assetId'])

    # Replay with exact same operationId and input returns original receipt without duplicating asset
    replay = linked.start_import(pid, grant['grantId'], ['shot1.png'], session=session, operation_id=op_id, run_async=False)
    assert len(replay) == 1
    assert replay[0]['importId'] == recs[0]['importId']
    assert replay[0]['assetId'] == recs[0]['assetId']
    assert len(projects.snapshot(pid).assets) == 1

    # Replay with same operationId and different input raises conflict (409)
    clip2 = media_dir / 'shot2.png'
    clip2.write_bytes(_make_png((40, 50, 60)))
    grant2 = linked.register_grant(pid, location=str(media_dir), scope_kind='files', allowed_paths=['shot2.png'])
    with pytest.raises(ProjectError) as exc_info:
        linked.start_import(pid, grant2['grantId'], ['shot2.png'], session=session, operation_id=op_id, run_async=False)
    assert exc_info.value.status == 409

    asset = assets.get(pid, aid)
    assert asset.effective_storage.kind == 'linked'
    assert asset.path is None
    assert asset.provenance.source == 'linked'
    proj_dir = projects._published_manifest(pid)[0]
    assert not (proj_dir / 'assets' / str(aid)).exists()

    with assets.open_media(pid, aid)[0] as stream:
        assert stream.read() == img_bytes

    # Legacy managed Asset without storage field omits 'storage' on JSON dump
    legacy_id = uuid4()
    legacy = Asset(
        id=legacy_id,
        projectId=pid,
        kind='image',
        name='legacy.png',
        fingerprint='sha256:' + hashlib.sha256(img_bytes).hexdigest(),
        path=f'assets/{legacy_id}',
        metadata=MediaMetadata(mimeType='image/png', size=len(img_bytes), width=16, height=16),
        provenance=AssetProvenance(source='upload'),
    )
    assert 'storage' not in legacy.model_dump(mode='json')


def test_batch_import_isolates_item_failures_and_serializes_per_device(tmp_path: Path):
    _, projects, assets, linked, pid, session = _make_project(tmp_path)
    dir_a = tmp_path / 'nas_a'
    dir_b = tmp_path / 'nas_b'
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / 'ok1.png').write_bytes(_make_png((1, 2, 3)))
    (dir_a / 'bad.png').write_bytes(b'not-a-valid-png')
    (dir_b / 'ok2.png').write_bytes(_make_png((4, 5, 6)))

    g_a = linked.register_grant(pid, location=str(dir_a), scope_kind='files', allowed_paths=['ok1.png', 'bad.png'])
    linked.start_import(pid, g_a['grantId'], ['ok1.png', 'bad.png'], session=session, run_async=True)
    done = _wait_imports(linked, pid)
    by_name = {item['originalName']: item for item in done}
    assert by_name['ok1.png']['status'] == 'registered'
    assert by_name['bad.png']['status'] == 'failed'

    # Per-device hashing concurrency: same volume -> max 1 active hash per device_key
    active = {'count': 0, 'max': 0}
    lock = threading.Lock()
    orig_hash = linked._hash_stream

    def tracked_hash(stream, **kwargs):
        with lock:
            active['count'] += 1
            active['max'] = max(active['max'], active['count'])
        try:
            time.sleep(0.05)
            return orig_hash(stream, **kwargs)
        finally:
            with lock:
                active['count'] -= 1

    linked._hash_stream = tracked_hash
    g_b = linked.register_grant(pid, location=str(dir_b), scope_kind='files', allowed_paths=['ok2.png'])
    linked.start_import(pid, g_b['grantId'], ['ok2.png'], session=session, run_async=True)
    done2 = _wait_imports(linked, pid)
    assert any(item['originalName'] == 'ok2.png' and item['status'] == 'registered' for item in done2)
    assert active['max'] == 1


def test_same_size_same_mtime_overwrite_and_weak_token_reverify_catch_changes(tmp_path: Path):
    _, projects, assets, linked, pid, session = _make_project(tmp_path)
    media_dir = tmp_path / 'ext'
    media_dir.mkdir()
    clip = media_dir / 'sample.txt'
    clip.write_bytes(b'AAAA1111BBBB2222')
    st_orig = clip.stat()

    grant = linked.register_grant(pid, location=str(media_dir), scope_kind='files', allowed_paths=['sample.txt'])
    rec = linked.start_import(pid, grant['grantId'], ['sample.txt'], session=session, run_async=False)[0]
    aid = UUID(rec['assetId'])

    # Overwrite with exact same size and restore original mtime
    time.sleep(0.02)
    clip.write_bytes(b'CCCC3333DDDD4444')
    os.utime(clip, ns=(st_orig.st_atime_ns, st_orig.st_mtime_ns))

    status_report = linked.status(pid, {aid}, verify_sync=False)
    assert status_report['assets'][0]['availability'] == 'changed'
    assert status_report['assets'][0]['errorCode'] == 'source_changed'
    with pytest.raises(ProjectError) as err:
        assets.open_media(pid, aid)
    assert err.value.code == 'source_changed'


@pytest.mark.parametrize('run_async', [False, True])
def test_first_time_failure_retry_and_reselect_with_clip_duration_guard(tmp_path: Path, run_async):
    _, projects, assets, linked, pid, session = _make_project(tmp_path)
    media_dir = tmp_path / 'ext'
    media_dir.mkdir()
    src = media_dir / 'note.txt'
    src.write_bytes(b'first-version')

    grant = linked.register_grant(pid, location=str(media_dir), scope_kind='files', allowed_paths=['note.txt'])
    # Force an interrupted/failed import before commit
    orig_hash = linked._hash_stream
    linked._hash_stream = lambda *a, **kw: (_ for _ in ()).throw(ProjectError('offline', 409, code='source_offline'))
    rec = linked.start_import(pid, grant['grantId'], ['note.txt'], session=session, run_async=False)[0]
    assert rec['status'] == 'failed'
    linked._hash_stream = orig_hash

    # Retry succeeds when source is unchanged
    retried = linked.retry_import(pid, UUID(rec['importId']), session=session, run_async=run_async)
    if run_async:
        retried, = _wait_imports(linked, pid)
    assert retried['attemptGeneration'] == rec['attemptGeneration'] + 1
    assert retried['relativePath'] == 'note.txt'
    assert retried['status'] == 'registered'

    # Now test reselect when source changed before completion
    src2 = media_dir / 'note2.txt'
    src2.write_bytes(b'v1-content')
    src3 = media_dir / 'note3.txt'
    src3.write_bytes(b'v2-replacement-content')
    g2 = linked.register_grant(pid, location=str(media_dir), scope_kind='files', allowed_paths=['note2.txt', 'note3.txt'])
    linked._hash_stream = lambda *a, **kw: (_ for _ in ()).throw(ProjectError('offline', 409, code='source_offline'))
    rec2 = linked.start_import(pid, g2['grantId'], ['note2.txt'], session=session, run_async=False)[0]
    linked._hash_stream = orig_hash

    with pytest.raises(ProjectError) as unconfirmed:
        linked.reselect_import(pid, UUID(rec2['importId']), grant_id=g2['grantId'], relative_path='note3.txt', confirmed=False, session=session, run_async=False)
    assert unconfirmed.value.code == 'source_changed'

    reselected = linked.reselect_import(
        pid,
        UUID(rec2['importId']),
        grant_id=g2['grantId'],
        relative_path='note3.txt',
        confirmed=True,
        session=session,
        run_async=run_async,
    )
    if run_async:
        reselected = next(row for row in _wait_imports(linked, pid) if row['importId'] == rec2['importId'])
    assert reselected['status'] == 'registered'
    assert reselected['attemptGeneration'] == rec2['attemptGeneration'] + 1
    assert reselected['relativePath'] == 'note3.txt'
    assert reselected['metadata']['size'] == src3.stat().st_size
    with assets.open_media(pid, UUID(reselected['assetId']))[0] as stream:
        assert stream.read() == src3.read_bytes()


def test_d21_strict_relink_and_folder_relink_no_fuzzy_or_extra_imports(tmp_path: Path):
    _, projects, assets, linked, pid, session = _make_project(tmp_path)
    orig_dir = tmp_path / 'disk_a'
    (orig_dir / 'sub').mkdir(parents=True)
    b1 = _make_png((11, 22, 33))
    b2 = _make_png((44, 55, 66))
    (orig_dir / 'a.png').write_bytes(b1)
    (orig_dir / 'sub' / 'b.png').write_bytes(b2)

    g = linked.register_grant(pid, location=str(orig_dir), scope_kind='files', allowed_paths=['a.png', 'sub/b.png'])
    recs = linked.start_import(pid, g['grantId'], ['a.png', 'sub/b.png'], session=session, run_async=False)
    aid_a = UUID(recs[0]['assetId'])
    aid_b = UUID(recs[1]['assetId'])

    # Move disk_a -> disk_b, put extra unrelated file, and move b.png to wrong relative path
    new_dir = tmp_path / 'disk_b'
    new_dir.mkdir()
    (new_dir / 'a.png').write_bytes(b1)
    (new_dir / 'wrong_folder').mkdir()
    (new_dir / 'wrong_folder' / 'b.png').write_bytes(b2)  # Wrong relative path -> must NOT fuzzy match!
    (new_dir / 'extra_unselected.png').write_bytes(_make_png((99, 99, 99)))
    shutil.rmtree(orig_dir)

    assert linked.status(pid, {aid_a, aid_b})['assets'][0]['availability'] == 'offline'

    g_folder = linked.register_grant(pid, location=str(new_dir), scope_kind='directory')
    batch = linked.relink_folder(pid, g_folder['grantId'], [aid_a, aid_b], session=session)
    by_id = {item['assetId']: item for item in batch['results']}
    assert by_id[str(aid_a)]['status'] == 'relinked'
    assert by_id[str(aid_b)]['status'] == 'failed'
    assert by_id[str(aid_b)]['errorCode'] == 'source_offline'
    # Extra file in folder must NEVER be imported
    assert len(assets.list(pid)) == 2

    # Single-file relink recovers b.png at its new path
    g_single = linked.register_grant(pid, location=str(new_dir / 'wrong_folder'), scope_kind='files', allowed_paths=['b.png'])
    res = linked.relink(pid, aid_b, g_single['grantId'], 'b.png', session=session)
    assert res['availability'] == 'online'
    assert linked.status(pid, {aid_a, aid_b}, verify_sync=True)['assets'][1]['availability'] == 'online'


def test_replace_preview_and_partial_adoption_and_delete_preserves_external_file(tmp_path: Path):
    _, projects, assets, linked, pid, session = _make_project(tmp_path)
    ext = tmp_path / 'ext'
    ext.mkdir()
    old_file = ext / 'old.png'
    new_file = ext / 'new.png'
    old_file.write_bytes(_make_png((1, 1, 1)))
    new_file.write_bytes(_make_png((2, 2, 2)))

    g = linked.register_grant(pid, location=str(ext), scope_kind='files', allowed_paths=['old.png', 'new.png'])
    old_rec = linked.start_import(pid, g['grantId'], ['old.png'], session=session, run_async=False)[0]
    old_aid = UUID(old_rec['assetId'])
    old_asset = assets.get(pid, old_aid)

    # Create material node + following generation node on canvas
    canvas = CreationCanvas(projects)
    mat_id = uuid4()
    gen_item_id = uuid4()
    spec_id = uuid4()
    ref_id = uuid4()
    receipt = canvas.execute(
        parse_command({
            'projectId': pid,
            'commandId': uuid4(),
            'type': 'creation.batch',
            'payload': {
                'operations': [
                    {
                        'type': 'canvas.show',
                        'payload': {
                            'item': {
                                'id': mat_id,
                                'projectId': pid,
                                'kind': 'image',
                                'title': 'Old Material',
                                'position': {'x': 0, 'y': 0},
                                'width': 200,
                                'height': 200,
                                'binding': {
                                    'role': 'material',
                                    'objectRef': {
                                        'assetId': old_aid,
                                        'revision': old_asset.revision,
                                        'fingerprint': old_asset.fingerprint,
                                        'kind': 'image',
                                    },
                                },
                            },
                        },
                    },
                    {
                        'type': 'canvas.createGeneration',
                        'payload': {
                            'spec': {'id': spec_id, 'projectId': pid, 'kind': 'image', 'purpose': 'generation', 'prompt': 'hi'},
                            'item': {
                                'id': gen_item_id,
                                'projectId': pid,
                                'kind': 'image',
                                'title': 'Gen',
                                'position': {'x': 300, 'y': 0},
                                'width': 200,
                                'height': 200,
                                'binding': {'role': 'generation', 'objectRef': {'id': spec_id}},
                            },
                            'references': [{
                                'id': ref_id,
                                'projectId': pid,
                                'targetSpecId': spec_id,
                                'binding': 'follow_current',
                                'role': 'reference',
                                'source': {'id': mat_id},
                            }],
                        },
                    },
                ],
            },
        }),
        session=session,
    )
    assert receipt.status == 'applied'

    preview = linked.replace_preview(pid, old_aid)
    assert len(preview['canvasItems']) == 1
    assert len(preview['followingReferences']) == 1

    replaced = linked.replace_source(
        pid,
        old_aid,
        g['grantId'],
        'new.png',
        expected_preview_digest=preview['previewDigest'],
        adopt_scope={'canvasItemIds': [str(mat_id)], 'referenceIds': [], 'timelineDocumentIds': []},
        session=session,
    )
    assert replaced['status'] == 'adopted'
    new_aid = UUID(replaced['newAssetId'])
    assert new_aid != old_aid

    # Old asset is now unused -> delete it from project, external file MUST remain intact!
    history = CreationHistory(projects, assets=assets)
    del_preview = history.delete_preview(pid, [old_aid], clear_history=True)
    assert del_preview['canDelete'] is True
    del_receipt = history.execute(
        parse_command({
            'projectId': pid,
            'commandId': uuid4(),
            'type': 'asset.delete',
            'expectedVersions': [{'objectType': 'asset', 'id': old_aid, 'revision': old_asset.revision}],
            'expectedPreview': del_preview['fingerprint'],
            'payload': {'assetIds': [old_aid], 'clearHistory': True},
        }),
        session=session,
    )
    assert del_receipt.status == 'applied'
    assert old_file.is_file() and old_file.read_bytes() == _make_png((1, 1, 1))


@pytest.mark.parametrize('failure', ['expired', 'rejected', 'busy', 'prepare', 'journaled'])
def test_consolidate_staging_lifetime(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace
    from opendirector.infrastructure.creation_files import upload_directory

    store, projects, assets, linked, pid, session = _make_project(tmp_path)
    ext = tmp_path / 'external'
    ext.mkdir()
    src = ext / 'shot.png'
    data = _make_png()
    src.write_bytes(data)
    grant = linked.register_grant(pid, location=str(ext), scope_kind='files', allowed_paths=[src.name])
    rec = linked.start_import(pid, grant['grantId'], [src.name], session=session, run_async=False)[0]
    aid = UUID(rec['assetId'])
    op_id = uuid4()
    registry = linked._registry()
    original = assets.consolidate
    folders = []

    def fail(command, **kwargs):
        folder = upload_directory(projects.state_dir, pid, command.payload.uploadHandle)
        assert (folder / 'content').read_bytes() == data
        folders.append(folder)
        if failure == 'journaled':
            return original(command, **kwargs)
        if failure == 'expired':
            store.release(session)
            return original(command, **kwargs)
        if failure == 'rejected':
            return SimpleNamespace(status='rejected', issues=[])
        raise ProjectError('busy', 503, code='storage_busy')

    def crash(stage):
        if stage == 'journaled':
            raise OSError('commit interrupted')

    def fail_prepare(self, operation):
        import json
        handle = UUID(json.loads(operation.payloadJson)['uploadHandle'])
        folders.append(upload_directory(projects.state_dir, pid, handle))
        raise OSError('prepare failed')

    with monkeypatch.context() as patch:
        if failure == 'prepare':
            patch.setattr(type(registry), 'prepare_operation', fail_prepare)
        else:
            patch.setattr(assets, 'consolidate', fail)
        if failure == 'journaled':
            patch.setattr(projects, '_checkpoint', crash)
        with pytest.raises(OSError if failure in {'prepare', 'journaled'} else ProjectError) as exc:
            linked.consolidate(pid, aid, session=session, operation_id=op_id)
    if failure == 'expired':
        assert exc.value.code == 'session_expired'
        projects.open(pid, session)
    folder, = folders
    if failure in {'busy', 'journaled'}:
        assert (folder / 'content').read_bytes() == data
        assert registry.get_operation(op_id, project_id=pid).status == 'prepared'
        linked.reconcile_pending(pid)
    assert not (folder / 'content').exists()
    assert not (folder / 'ready.json').exists()
    expected = 'managed' if failure == 'journaled' else 'linked'
    assert assets.get(pid, aid).effective_storage.kind == expected
    assert src.read_bytes() == data
    result = linked.consolidate(pid, aid, session=session, operation_id=op_id)
    assert result['storage'] == 'managed'
    assert linked.consolidate(pid, aid, session=session, operation_id=op_id) == result
    with assets.open_media(pid, aid)[0] as stream:
        assert stream.read() == data


def test_consolidate_serves_historic_linked_revision_when_external_source_removed(tmp_path: Path):
    _, projects, assets, linked, pid, session = _make_project(tmp_path)
    ext = tmp_path / 'ext'
    ext.mkdir()
    img = _make_png((77, 88, 99))
    src = ext / 'clip.png'
    src.write_bytes(img)

    g = linked.register_grant(pid, location=str(ext), scope_kind='files', allowed_paths=['clip.png'])
    rec = linked.start_import(pid, g['grantId'], ['clip.png'], session=session, run_async=False)[0]
    aid = UUID(rec['assetId'])

    cons = linked.consolidate(pid, aid, session=session, operation_id=uuid4())
    assert cons['storage'] == 'managed'
    assert cons['revision'] == 2

    # Delete external file completely
    src.unlink()
    # Both current revision 2 and historic revision 1 (which had storage='linked') remain readable!
    with assets.open_media(pid, aid, revision=1)[0] as s1:
        assert s1.read() == img
    with assets.open_media(pid, aid, revision=2)[0] as s2:
        assert s2.read() == img


def test_project_rename_preserves_instance_while_copied_project_is_isolated(tmp_path: Path):
    local, projects, assets, linked, pid, session = _make_project(tmp_path)
    ext = tmp_path / 'ext'
    ext.mkdir()
    (ext / 'clip.png').write_bytes(_make_png((9, 9, 9)))

    g = linked.register_grant(pid, location=str(ext), scope_kind='files', allowed_paths=['clip.png'])
    rec = linked.start_import(pid, g['grantId'], ['clip.png'], session=session, run_async=False)[0]
    aid = UUID(rec['assetId'])

    # Rename project: same projectInstance -> still online
    snap = projects.snapshot(pid)
    rename_res = projects.execute(
        parse_command({
            'projectId': pid,
            'commandId': uuid4(),
            'type': 'project.rename',
            'expectedVersions': [{'objectType': 'project', 'id': pid, 'revision': snap.project.revision}],
            'payload': {'name': 'Renamed Linked'},
        }),
        session=session,
    )
    assert rename_res.status == 'applied'
    assert linked.status(pid, {aid}, verify_sync=True)['assets'][0]['availability'] == 'online'

    # Copy project directory to another workspace -> different projectInstance -> must NOT inherit grants/bindings!
    copied_ws = tmp_path / 'copied_ws'
    shutil.copytree(tmp_path / 'workspace' / 'projects', copied_ws / 'projects')
    copied_projects = CreationProjects(LocalProjects(copied_ws))
    copied_assets = CreationAssets(copied_projects)
    # Share the same LinkRegistry state_dir to prove SQLite rejects mismatched projectInstance!
    shared_reg = SqliteLinkRegistry(local.state_dir)
    copied_linked = LinkedMediaService(copied_projects, copied_assets, link_registry=shared_reg)
    assert copied_linked.status(pid, {aid})['assets'][0]['availability'] == 'unbound'


def test_explicit_registry_does_not_replace_project_service(tmp_path: Path):
    _, projects, assets, shared, _, _ = _make_project(tmp_path)
    projects.linked_media = shared
    registry = shared._registry()
    custom = CreationAssets(projects, link_registry=registry)
    service = custom._linked_service()
    assert service is not shared
    assert service is custom._linked_service()
    assert service._registry() is registry
    assert service._local_source() is shared._local_source()
    assert assets._linked_service() is shared
    assert CreationAssets(projects)._linked_service() is shared


def test_creation_assets_reuses_attached_linked_service_singleton(tmp_path: Path):
    _, projects, assets, linked, pid, session = _make_project(tmp_path)
    ext = tmp_path / 'ext'
    ext.mkdir()
    img = _make_png((20, 40, 60))
    (ext / 'shared.png').write_bytes(img)

    published: list[UUID] = []
    linked.publish_commit = published.append
    projects.register_activity_checker(linked.has_active_tasks)

    assert assets._linked_service() is linked
    g = linked.register_grant(pid, location=str(ext), scope_kind='files', allowed_paths=['shared.png'])
    rec = linked.start_import(pid, g['grantId'], ['shared.png'], session=session, run_async=False)[0]
    aid = UUID(rec['assetId'])
    assert pid in published
    assert not linked.has_active_tasks(pid)

    with assets.open_media(pid, aid)[0] as stream:
        assert stream.read() == img
    _, project_path = projects.canvas_read_basis(pid)
    assert assets.media_file_present(project_path, assets.get(pid, aid)) is True
    assert assets._linked_service() is linked


def test_replace_source_same_path_unadopted_idempotency_and_derive_availability_race(tmp_path: Path, monkeypatch):
    _, projects, assets, linked, pid, session = _make_project(tmp_path)
    ext = tmp_path / 'ext'
    ext.mkdir()
    src = ext / 'photo.png'
    src.write_bytes(_make_png((10, 20, 30)))

    published: list[UUID] = []
    linked.publish_commit = published.append

    g = linked.register_grant(pid, location=str(ext), scope_kind='files', allowed_paths=['photo.png'])
    rec = linked.start_import(pid, g['grantId'], ['photo.png'], session=session, run_async=False)[0]
    old_aid = UUID(rec['assetId'])

    # Overwrite bytes at the exact same path -> detected as changed
    src.write_bytes(_make_png((200, 100, 50)))
    assert linked.status(pid, {old_aid}, verify_sync=True)['assets'][0]['availability'] == 'changed'

    # Explicit replace WITHOUT passing grant_id/relative_path adopts the modified file at current bound path
    preview = linked.replace_preview(pid, old_aid)
    rep_op = uuid4()
    res = linked.replace_source(
        pid,
        old_aid,
        None,
        None,
        expected_preview_digest=preview['previewDigest'],
        session=session,
        operation_id=rep_op,
    )
    assert res['status'] == 'adopted'
    assert res['newAssetId'] != str(old_aid)
    # Replaying same operation_id returns identical cached receipt
    res_replay = linked.replace_source(
        pid,
        old_aid,
        None,
        None,
        expected_preview_digest=preview['previewDigest'],
        session=session,
        operation_id=rep_op,
    )
    assert res_replay == res

    # Consolidate triggers publish_commit notification
    published.clear()
    new_aid = UUID(res['newAssetId'])
    linked.consolidate(pid, new_aid, session=session, operation_id=uuid4())
    assert pid in published

    # _derive_availability catches disconnect OSError during sample-hash re-open instead of raising
    src2 = ext / 'race.png'
    src2.write_bytes(_make_png((5, 5, 5)))
    g2 = linked.register_grant(pid, location=str(ext), scope_kind='files', allowed_paths=['race.png'])
    rec2 = linked.start_import(pid, g2['grantId'], ['race.png'], session=session, run_async=False)[0]
    aid2 = UUID(rec2['assetId'])
    asset2 = assets.get(pid, aid2)
    inst = projects.project_instance(pid)
    reg = linked._registry()
    binding2 = reg.get_binding(pid, aid2, project_instance=inst)
    root2 = reg.get_root(binding2.rootId)
    from opendirector.ports.media_sources import SourceStat
    from datetime import datetime, timezone
    fake_stat = SourceStat(size=asset2.metadata.size, changeToken='weak-token', tokenStrength='weak', modifiedAt=datetime.now(timezone.utc))
    monkeypatch.setattr(linked, 'verify_or_open_linked_asset', lambda *_a, **_kw: (None, binding2, root2, fake_stat))
    monkeypatch.setattr(linked._local_source(), 'open', lambda *_a, **_kw: (_ for _ in ()).throw(OSError('drive disconnected')))
    avail, err_code = linked._derive_availability(reg, inst, asset2, binding=binding2, verify_sync=False)
    assert avail == 'offline'
    assert err_code == 'source_offline'


def test_generation_linked_input_snapshot_survives_drive_disconnect(tmp_path: Path):
    from opendirector.application.creation.creation_generation import CreationGeneration, _INPUTS
    from opendirector.application.providers.model_availability import ModelAvailability
    from opendirector.infrastructure.model_configs import ModelConfigs

    _, projects, assets, linked, pid, session = _make_project(tmp_path)
    ext = tmp_path / 'ext'
    ext.mkdir()
    img_bytes = _make_png((80, 160, 240))
    src = ext / 'ref.png'
    src.write_bytes(img_bytes)

    g = linked.register_grant(pid, location=str(ext), scope_kind='files', allowed_paths=['ref.png'])
    rec = linked.start_import(pid, g['grantId'], ['ref.png'], session=session, run_async=False)[0]
    aid = UUID(rec['assetId'])
    asset = assets.get(pid, aid)

    configs = ModelConfigs(tmp_path / 'workspace')
    gen = CreationGeneration(projects, configs, availability=ModelAvailability(configs))
    job_id = uuid4()
    assert gen._snapshot_single_linked_asset(pid, job_id, asset) is True

    # Simulate external drive unplugged / file deleted after job acceptance
    src.unlink()
    from types import SimpleNamespace
    fake_job = SimpleNamespace(
        id=job_id,
        projectId=pid,
        inputSnapshot=SimpleNamespace(references=[]),
    )
    token = _INPUTS.set(fake_job)
    try:
        data, meta = gen.store.asset(pid, aid)
        assert data == img_bytes
        assert meta['fingerprint'] == asset.fingerprint
    finally:
        _INPUTS.reset(token)
        gen.cleanup_linked_input_snapshots(job_id)


def test_import_recovers_binding_after_project_commit(tmp_path: Path, monkeypatch):
    _, projects, _, linked, pid, session = _make_project(tmp_path)
    folder = tmp_path / 'external'
    folder.mkdir()
    content = _make_png()
    (folder / 'shot.png').write_bytes(content)
    grant = linked.register_grant(pid, location=str(folder), scope_kind='files', allowed_paths=['shot.png'])
    registry = linked._registry()
    pending = []

    def interrupt(self, binding, **kwargs):
        pending.append(binding)
        raise OSError('interrupted after project commit')

    with monkeypatch.context() as patch:
        patch.setattr(type(registry), 'upsert_binding', interrupt)
        with pytest.raises(OSError):
            linked.start_import(pid, grant['grantId'], ['shot.png'], session=session, run_async=False)
    expected, = pending
    assert projects.snapshot(pid).assets[0].id == expected.assetId
    linked.reconcile_pending(pid)
    linked.reconcile_pending(pid)
    actual = registry.get_binding(pid, expected.assetId, project_instance=expected.projectInstance)
    assert actual.verification.verifiedFingerprint == 'sha256:' + hashlib.sha256(content).hexdigest()
    assert actual.verification.model_copy(update={'verifiedAt': expected.verification.verifiedAt}) == expected.verification
    assert actual.relativePath == expected.relativePath
    assert actual.grantId == expected.grantId
    assert actual.bindingVersion == 1
    assert linked.list_imports(pid)[0]['status'] == 'registered'


def test_linked_snapshots_use_unique_transmitted_assets(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from opendirector.application.creation import creation_generation as generation
    from opendirector.application.providers.model_availability import ModelAvailability
    from opendirector.infrastructure.model_configs import ModelConfigs

    _, projects, _, _, pid, _ = _make_project(tmp_path)
    configs = ModelConfigs(tmp_path / 'workspace')
    gen = generation.CreationGeneration(projects, configs, availability=ModelAvailability(configs))
    first, second = uuid4(), uuid4()
    snapshot = SimpleNamespace(assets=[
        SimpleNamespace(id=aid, effective_storage=SimpleNamespace(kind='linked')) for aid in (first, second)
    ])
    refs = [SimpleNamespace(transmission=t, asset=SimpleNamespace(assetId=aid))
            for aid, t in [(second, 'context_only'), (first, 'media'), (first, 'media')]]
    calls = []
    monkeypatch.setattr(gen, '_snapshot_single_linked_asset',
                        lambda pid, jid, asset, snapshot: calls.append(asset.id) or True)
    monkeypatch.setattr(projects, 'snapshot', lambda pid: snapshot)
    monkeypatch.setattr(configs, 'resolve', lambda *a, **kw: None)
    monkeypatch.setattr(gen.availability, 'effective_input_rules', lambda config: None)
    monkeypatch.setattr(generation.ModelConfigPublic, 'from_service', lambda *a: SimpleNamespace(inputRules=None))
    monkeypatch.setattr(generation, 'current_generation_inputs', lambda *a: (None, refs))
    job = SimpleNamespace(id=uuid4(), inputSnapshot=SimpleNamespace(references=refs))
    staged = gen._stage_linked_input_snapshots_for_spec(pid, job.id, snapshot, SimpleNamespace(modelConfigId='m', kind='video'))
    assert calls == [first]
    gen._ensure_linked_input_snapshots_for_job(pid, job, already_staged=staged)
    assert calls == [first]
    gen._ensure_linked_input_snapshots_for_job(pid, job, already_staged=set())
    assert calls == [first, first]
