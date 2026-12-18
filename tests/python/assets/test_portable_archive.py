"""Tests for streaming ZIP64 .canvas portable archive export and bounded import."""
from io import BytesIO
import json
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4
import zipfile

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from opendirector.application.library.creation_assets import CreationAssets
from opendirector.application.library.linked_media import LinkedMediaService
from opendirector.application.library.portable_archive import PortableArchiveService
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.creation_projects import CreationProjects
from opendirector.infrastructure.local_projects import LocalProjects
from opendirector_api.main import create_app


def _make_png(color=(12, 80, 160)) -> bytes:
    buf = BytesIO()
    Image.new('RGB', (16, 16), color=color).save(buf, format='PNG')
    return buf.getvalue()


@pytest.mark.parametrize("force_zip64", [False, True])
def test_portable_archive_requires_consolidation_and_roundtrips_zip64(tmp_path: Path, monkeypatch, force_zip64):
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    store = LocalProjects(tmp_path / 'workspace')
    projects = CreationProjects(store)
    assets = CreationAssets(projects)
    linked = LinkedMediaService(projects, assets)
    archive = PortableArchiveService(projects, assets)

    pid = uuid4()
    projects.execute(parse_command({
        'commandId': uuid4(),
        'projectId': pid,
        'type': 'project.create',
        'payload': {'name': 'Portable Test'},
    }))
    session = str(uuid4())
    projects.open(pid, session)

    ext_dir = tmp_path / 'external'
    ext_dir.mkdir()
    img_bytes = _make_png()
    src_file = ext_dir / 'hero.png'
    src_file.write_bytes(img_bytes)

    grant = linked.register_grant(pid, location=str(ext_dir), scope_kind='files', allowed_paths=['hero.png'])
    recs = linked.start_import(pid, grant['grantId'], ['hero.png'], session=session, run_async=False)
    aid = UUID(recs[0]['assetId'])

    doc = {
        'id': str(pid),
        'title': 'Portable Test',
        'nodes': [{
            'id': 'node-1',
            'type': 'image',
            'data': {
                'kind': 'image',
                'title': 'Hero',
                'src': f'opendirector-asset://{pid}/{aid}',
                'mimeType': 'image/png',
            },
        }],
        'hiddenNodes': [],
        'edges': [],
    }

    # Unconsolidated linked asset is rejected with 409
    with pytest.raises(ProjectError) as exc_info:
        archive.prepare_canvas_archive_export(pid, document=doc)
    assert exc_info.value.status == 409
    assert exc_info.value.code == 'linked_asset_requires_consolidation'

    # A reference elsewhere in the project does not belong to this document.
    note = {'title': 'Note', 'nodes': [{'type': 'text', 'data': {'kind': 'text', 'text': 'Note'}}]}
    note_export = archive.prepare_canvas_archive_export(pid, document=note)
    assert note_export['assetCount'] == 0
    archive.take_prepared_export(pid, note_export['exportId'])[0].unlink()

    # Exercise both production and forced ZIP64 headers with a lowered stdlib threshold.
    linked.consolidate(pid, aid, session=session)
    # Exercise a ZIP64 directory and offsets as well as force_zip64 local headers.
    with monkeypatch.context() as patch:
        patch.setattr(zipfile, 'ZIP64_LIMIT', len(img_bytes) - 1)
        prepared = archive.prepare_canvas_archive_export(pid, document=doc, force_zip64=force_zip64)
    archive_path, filename = archive.take_prepared_export(pid, prepared['exportId'])
    assert filename.endswith('.canvas')
    assert archive_path.is_file()
    assert b'PK\x06\x06' in archive_path.read_bytes()

    # Verify ZIP64 structure & zero local paths or grants in archive
    with zipfile.ZipFile(archive_path, 'r') as zf:
        names = set(zf.namelist())
        assert 'manifest.json' in names and 'canvas.json' in names
        manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
        assert manifest['magic'] == 'opendirector-canvas'
        assert len(manifest['assets']) == 1
        raw_text = zf.read('manifest.json').decode('utf-8') + zf.read('canvas.json').decode('utf-8')
        assert str(ext_dir) not in raw_text
        assert grant['grantId'] not in raw_text

    # Delete original source file to simulate another machine with no source path
    src_file.unlink()

    # Import archive into fresh workspace
    ws2 = tmp_path / 'workspace2'
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(ws2))
    store2 = LocalProjects(ws2)
    projects2 = CreationProjects(store2)
    assets2 = CreationAssets(projects2)
    archive2 = PortableArchiveService(projects2, assets2)

    session = str(uuid4())
    imported = archive2.prepare_import(archive_path, session=session)
    archive_path.unlink()
    assert projects2.list_projects()['projects'] == []
    assert 'projectId' not in imported
    key = UUID(imported['preparationId'])
    entry = imported['document']['nodes'][0]['data']['src']
    assert entry == imported['manifest']['assets'][0]['path']
    new_pid = uuid4()
    projects2.execute(parse_command({
        'commandId': uuid4(), 'projectId': new_pid, 'type': 'project.create', 'payload': {'name': 'Recovered'},
    }))
    handle = uuid4()
    with pytest.raises(ProjectError):
        archive2.stage_entry(new_pid, handle, session, key, entry, 'image')
    projects2.open(new_pid, session)
    for foreign, name, kind in [(str(uuid4()), entry, 'image'), (session, '../bad', 'image'), (session, entry, 'video')]:
        with pytest.raises(ProjectError):
            archive2.stage_entry(new_pid, handle, foreign, key, name, kind)
    staged = archive2.stage_entry(new_pid, handle, session, key, entry, 'image')
    with pytest.raises(ProjectError) as denied:
        archive2.stage_entry(uuid4(), uuid4(), session, key, entry, 'image')
    assert denied.value.status == 404
    archive2.release_import(key, session=session)
    command = parse_command({
        'commandId': uuid4(), 'projectId': new_pid, 'type': 'asset.import',
        'payload': {'uploadHandle': str(handle), 'name': staged.name, 'expectedKind': 'image'},
    })
    receipt = assets2.execute(command, session=session, source='ui')
    assert receipt.status == 'applied'
    assert assets2.execute(command, session=session, source='ui').changed == receipt.changed
    with pytest.raises(ProjectError) as conflict:
        different = command.model_dump(mode='json')
        different['payload']['name'] = 'different.png'
        assets2.execute(parse_command(different), session=session, source='ui')
    assert conflict.value.status == 409
    assert len(projects2.snapshot(new_pid).assets) == 1
    with assets2.open_media(new_pid, receipt.changed[0].id)[0] as stream:
        assert stream.read() == img_bytes


def test_portable_archive_http_endpoints_and_security_rejections(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    store = LocalProjects(tmp_path / 'workspace')
    app = create_app(store)
    client = TestClient(app)
    hdr = {'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': str(uuid4())}

    # Reject path traversal in manifest
    bad_zip = tmp_path / 'bad_traversal.canvas'
    with zipfile.ZipFile(bad_zip, 'w') as zf:
        zf.writestr('manifest.json', json.dumps({
            'magic': 'opendirector-canvas',
            'formatVersion': 2,
            'document': 'canvas.json',
            'assets': [{'path': '../escape.png', 'mimeType': 'image/png', 'byteSize': 3}],
        }))
        zf.writestr('canvas.json', json.dumps({'id': '1', 'title': 'Bad', 'nodes': []}))
        zf.writestr('../escape.png', b'123')

    res = client.put('/api/creation/canvas-archive/import', content=bad_zip.read_bytes(), headers=hdr)
    assert res.status_code == 422

    # Reject corrupted sha256 checksum
    bad_hash = tmp_path / 'bad_hash.canvas'
    with zipfile.ZipFile(bad_hash, 'w') as zf:
        zf.writestr('manifest.json', json.dumps({
            'magic': 'opendirector-canvas',
            'formatVersion': 2,
            'document': 'canvas.json',
            'assets': [{'path': 'assets/a.png', 'mimeType': 'image/png', 'byteSize': 3, 'sha256': '0' * 64}],
        }))
        zf.writestr('canvas.json', json.dumps({'id': '1', 'title': 'BadHash', 'nodes': []}))
        zf.writestr('assets/a.png', b'123')

    res2 = client.put('/api/creation/canvas-archive/import', content=bad_hash.read_bytes(), headers=hdr)
    assert res2.status_code == 422
    assert res2.json()['code'] == 'archive_integrity_error'


def _import_png(assets, pid, session):
    handle = uuid4()
    writer = assets.uploads.begin(pid, handle, session, 'valid.png')
    writer.write(_make_png())
    upload_info = writer.finish()
    receipt = assets.execute(
        parse_command({
            'commandId': uuid4(),
            'projectId': pid,
            'type': 'asset.import',
            'payload': {'uploadHandle': str(upload_info.id), 'name': 'valid.png', 'expectedKind': upload_info.kind},
        }),
        session=session,
        source='ui',
    )
    return UUID(str(receipt.changed[0].id))


def test_export_maps_motion_urls_for_both_assets_sharing_one_physical_entry(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    projects = CreationProjects(LocalProjects(tmp_path / 'workspace'))
    assets = CreationAssets(projects)
    archive = PortableArchiveService(projects, assets)
    pid, session = uuid4(), str(uuid4())
    projects.execute(parse_command({
        'commandId': uuid4(), 'projectId': pid, 'type': 'project.create',
        'payload': {'name': 'Shared media'},
    }))
    projects.open(pid, session)
    first, second = [_import_png(assets, pid, session) for _ in range(2)]
    assert first != second
    urls = [f'opendirector-asset://{pid}/{aid}' for aid in (first, second)]
    doc = {
        'nodes': [{'type': 'image', 'data': {'kind': 'image', 'src': url}} for url in urls],
        'hiddenNodes': [{'type': 'motion', 'data': {'motion': {'web': {
            'html': f'<img src={urls[1]}>',
            'css': f'url(/api/creation/projects/{pid}/assets/{second}/content)',
        }}}}],
    }
    with (
        patch.object(projects, 'snapshot', wraps=projects.snapshot) as snapshot,
        patch.object(assets, 'snapshot_media_reader', wraps=assets.snapshot_media_reader) as reader,
    ):
        prepared = archive.prepare_canvas_archive_export(pid, document=doc)
    path, _ = archive.take_prepared_export(pid, prepared['exportId'])
    try:
        snapshot.assert_called_once_with(pid)
        reader.assert_called_once()
        with zipfile.ZipFile(path) as package:
            [entry] = json.loads(package.read('manifest.json'))['assets']
            saved = json.loads(package.read('canvas.json'))
            assert saved['hiddenNodes'][0]['data']['motion']['web'] == {
                'html': f"<img src={entry['path']}>", 'css': f"url({entry['path']})",
            }
            assert package.read(entry['path']) == _make_png()
    finally:
        path.unlink()


def test_f5_export_rejects_staged_import_cross_project_and_local_uris(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    store = LocalProjects(tmp_path / 'workspace')
    projects = CreationProjects(store)
    assets = CreationAssets(projects)
    archive = PortableArchiveService(projects, assets)

    pid = uuid4()
    other_pid = uuid4()
    projects.execute(parse_command({
        'commandId': uuid4(),
        'projectId': pid,
        'type': 'project.create',
        'payload': {'name': 'Export Gate Test'},
    }))
    session = str(uuid4())
    projects.open(pid, session)

    valid_aid = _import_png(assets, pid, session)
    valid_src = f'opendirector-asset://{pid}/{valid_aid}'

    # 1. Node with opendirector-import://<pid>/<iid> MUST be rejected
    doc_staged_node = {
        'id': str(pid),
        'title': 'Staged Node',
        'nodes': [{
            'id': 'n1',
            'type': 'video',
            'data': {'kind': 'video', 'title': 'Pending', 'src': f'opendirector-import://{pid}/{uuid4()}'},
        }],
        'hiddenNodes': [],
        'edges': [],
    }
    with pytest.raises(ProjectError) as exc1:
        archive.prepare_canvas_archive_export(pid, document=doc_staged_node)
    assert exc1.value.status == 422
    assert exc1.value.code == 'archive_unresolved_media'
    assert len(archive._prepared_exports) == 0

    # 2. Mixed valid managed asset + staged timeline clip / stagedImportId MUST be rejected
    doc_mixed_timeline = {
        'id': str(pid),
        'title': 'Mixed Timeline',
        'nodes': [
            {'id': 'n-ok', 'type': 'image', 'data': {'kind': 'image', 'title': 'OK', 'src': valid_src}},
            {
                'id': 'n-tl',
                'type': 'timeline',
                'data': {
                    'kind': 'timeline',
                    'title': 'TL',
                    'timeline': {
                        'fps': 30,
                        'width': 1920,
                        'height': 1080,
                        'importedAssets': [],
                        'tracks': [{
                            'id': 'v1',
                            'kind': 'visual',
                            'clips': [{
                                'id': 'c1',
                                'resource': {
                                    'id': 'r1',
                                    'stagedImportId': str(uuid4()),
                                    'src': f'opendirector-import://{pid}/{uuid4()}',
                                },
                            }],
                        }],
                    },
                },
            },
        ],
        'hiddenNodes': [],
        'edges': [],
    }
    with pytest.raises(ProjectError) as exc2:
        archive.prepare_canvas_archive_export(pid, document=doc_mixed_timeline)
    assert exc2.value.status == 422
    assert exc2.value.code == 'archive_unresolved_media'
    assert len(archive._prepared_exports) == 0

    # 3. Cross-project opendirector-asset://<other>/<aid>, stream_token, file://, C:\... MUST be rejected
    bad_uris = [
        f'opendirector-asset://{other_pid}/{uuid4()}',
        f'/api/creation/projects/{pid}/linked-media/imports/{uuid4()}/content?stream_token=tok',
        'file:///C:/secret/video.mp4',
        r'C:\secret\video.mp4',
        r'\\nas\share\video.mp4',
    ]
    for bad_uri in bad_uris:
        doc_bad = {
            'id': str(pid),
            'title': 'Bad URI',
            'nodes': [{'id': 'n1', 'type': 'video', 'data': {'kind': 'video', 'title': 'Bad', 'src': bad_uri}}],
            'hiddenNodes': [],
            'edges': [],
        }
        with pytest.raises(ProjectError) as exc_bad:
            archive.prepare_canvas_archive_export(pid, document=doc_bad)
        assert exc_bad.value.status == 422
        assert exc_bad.value.code == 'archive_unresolved_media'

    # 4. Valid text-only canvas (no media URIs) MUST still succeed
    doc_text_only = {
        'id': str(pid),
        'title': 'Text Only',
        'nodes': [{'id': 'n-txt', 'type': 'text', 'data': {'kind': 'text', 'title': 'Note', 'text': 'Hello world', 'src': ''}}],
        'hiddenNodes': [],
        'edges': [],
    }
    prepared = archive.prepare_canvas_archive_export(pid, document=doc_text_only)
    assert prepared['assetCount'] == 0
    exp_path, _ = archive.take_prepared_export(pid, prepared['exportId'])
    with zipfile.ZipFile(exp_path) as exported:
        assert json.loads(exported.read('manifest.json'))['assets'] == []
    exp_path.unlink(missing_ok=True)


def test_archive_preparation_never_creates_projects_and_owns_only_its_temporary_files(tmp_path: Path, monkeypatch):
    import hashlib
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    store = LocalProjects(tmp_path / 'workspace')
    projects = CreationProjects(store)
    assets = CreationAssets(projects)
    archive = PortableArchiveService(projects, assets)

    session = str(uuid4())
    png_bytes = _make_png()
    png_sha = hashlib.sha256(png_bytes).hexdigest()

    # 1. Single corrupted asset (bad sha256) retried twice -> MUST leave 0 projects both times!
    bad_single = tmp_path / 'bad_single.canvas'
    with zipfile.ZipFile(bad_single, 'w') as zf:
        zf.writestr('manifest.json', json.dumps({
            'magic': 'opendirector-canvas',
            'formatVersion': 2,
            'document': 'canvas.json',
            'assets': [{'path': 'assets/a.png', 'mimeType': 'image/png', 'byteSize': len(png_bytes), 'sha256': '0' * 64}],
        }))
        zf.writestr('canvas.json', json.dumps({'id': '1', 'title': 'CorruptSingle', 'nodes': []}))
        zf.writestr('assets/a.png', png_bytes)

    for _ in range(2):
        with pytest.raises(ProjectError) as exc:
            archive.prepare_import(bad_single, session=session)
        assert exc.value.status == 422
        assert exc.value.code == 'archive_integrity_error'
        assert len(projects.list_projects()['projects']) == 0

    # 2. Two assets where 1st is valid PNG and 2nd fails sha256 -> MUST leave 0 projects (no orphan asset 1)!
    bad_second = tmp_path / 'bad_second.canvas'
    with zipfile.ZipFile(bad_second, 'w') as zf:
        zf.writestr('manifest.json', json.dumps({
            'magic': 'opendirector-canvas',
            'formatVersion': 2,
            'document': 'canvas.json',
            'assets': [
                {'path': 'assets/a.png', 'mimeType': 'image/png', 'byteSize': len(png_bytes), 'sha256': png_sha},
                {'path': 'assets/b.png', 'mimeType': 'image/png', 'byteSize': len(png_bytes), 'sha256': 'f' * 64},
            ],
        }))
        zf.writestr('canvas.json', json.dumps({'id': '1', 'title': 'BadSecond', 'nodes': []}))
        zf.writestr('assets/a.png', png_bytes)
        zf.writestr('assets/b.png', png_bytes)

    with pytest.raises(ProjectError) as exc2:
        archive.prepare_import(bad_second, session=session)
    assert exc2.value.status == 422
    assert exc2.value.code == 'archive_integrity_error'
    assert len(projects.list_projects()['projects']) == 0

    # 3. Invalid image bytes with valid sha256 -> rejected BEFORE project.create, 0 projects!
    garbage = b'not-a-valid-png-payload'
    bad_media = tmp_path / 'bad_media.canvas'
    with zipfile.ZipFile(bad_media, 'w') as zf:
        zf.writestr('manifest.json', json.dumps({
            'magic': 'opendirector-canvas',
            'formatVersion': 2,
            'document': 'canvas.json',
            'assets': [{'path': 'assets/fake.png', 'mimeType': 'image/png', 'byteSize': len(garbage), 'sha256': hashlib.sha256(garbage).hexdigest()}],
        }))
        zf.writestr('canvas.json', json.dumps({'id': '1', 'title': 'BadMedia', 'nodes': []}))
        zf.writestr('assets/fake.png', garbage)

    with pytest.raises(ProjectError):
        archive.prepare_import(bad_media, session=session)
    assert len(projects.list_projects()['projects']) == 0

    # Reading twice is safe and releasing one preparation leaves the other intact.
    good_zip = tmp_path / 'good.canvas'
    with zipfile.ZipFile(good_zip, 'w') as zf:
        zf.writestr('manifest.json', json.dumps({
            'magic': 'opendirector-canvas',
            'formatVersion': 2,
            'document': 'canvas.json',
            'assets': [{'path': 'assets/a.png', 'mimeType': 'image/png', 'byteSize': len(png_bytes), 'sha256': png_sha}],
        }))
        zf.writestr('canvas.json', json.dumps({
            'id': '1',
            'title': 'GoodImport',
            'nodes': [{'id': 'n1', 'type': 'image', 'data': {'src': 'assets/a.png'}}],
        }))
        zf.writestr('assets/a.png', png_bytes)

    usage = shutil.disk_usage
    for block_repository in (True, False):
        with monkeypatch.context() as patch:
            def low_space(path):
                space = usage(path)
                return space._replace(free=0) if (path == store.repository) == block_repository else space

            patch.setattr(shutil, 'disk_usage', low_space)
            with pytest.raises(ProjectError) as full:
                archive.prepare_import(good_zip, session=session)
            assert full.value.status == 507
            assert not archive._prepared_imports
            assert not projects.list_projects()['projects']

    prepared = archive.prepare_import(good_zip, session=session)
    assert 'projectId' not in prepared
    assert projects.list_projects()['projects'] == []
    key = UUID(prepared['preparationId'])
    entry = 'assets/a.png'
    first = archive._prepared_imports[key]
    other = UUID(archive.prepare_import(good_zip, session=session)['preparationId'])
    archive.release_import(other, session=str(uuid4()))
    assert other in archive._prepared_imports
    archive.release_import(other, session=session)
    archive.release_import(other, session=session)
    assert other not in archive._prepared_imports
    assert first.directory.is_dir() and good_zip.is_file()
    with pytest.raises(ProjectError):
        archive.stage_entry(uuid4(), uuid4(), session, other, entry, 'image')

    pid = uuid4()
    projects.execute(parse_command({
        'commandId': uuid4(), 'projectId': pid, 'type': 'project.create', 'payload': {'name': 'Existing'},
    }))
    projects.open(pid, session)
    first.entries[entry]['path'].write_bytes(_make_png((1, 2, 3)))
    with pytest.raises(ProjectError) as tamper:
        archive.stage_entry(pid, uuid4(), session, key, entry, 'image')
    assert tamper.value.code == 'archive_integrity_error'
    assert len(projects.snapshot(pid).assets) == 0
    first.expires = 0
    with pytest.raises(ProjectError) as expired:
        archive.stage_entry(pid, uuid4(), session, key, entry, 'image')
    assert expired.value.status == 404
    archive.release_import(key)
    assert not first.directory.exists()
    assert len(projects.list_projects()['projects']) == 1

    with pytest.warns(UserWarning, match='Duplicate name'), zipfile.ZipFile(good_zip, 'a') as zf:
        zf.writestr(entry, png_bytes)
    with pytest.raises(ProjectError) as duplicate:
        archive.prepare_import(good_zip, session=session)
    assert duplicate.value.status == 422
    assert not archive._prepared_imports


def test_canvas_download_accepts_only_the_one_time_prepared_url(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path))
    store = LocalProjects(tmp_path / 'workspace')
    pid = uuid4()
    CreationProjects(store).execute(parse_command({
        'commandId': uuid4(), 'projectId': pid, 'type': 'project.create',
        'payload': {'name': 'Download'},
    }))
    url = f'/api/creation/projects/{pid}/canvas-archive/export'
    headers = {'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': str(uuid4())}
    body = {'document': {'title': 'Download', 'nodes': [], 'edges': []}}
    client = TestClient(create_app(store))
    try:
        assert client.post(url + '/prepare', json=body).status_code == 403
        prepared = client.post(url + '/prepare', headers=headers, json=body)
        assert prepared.status_code == 200, prepared.text
        query = {'export_id': prepared.json()['exportId']}
        assert client.get(url).status_code == 403
        assert client.get(url, params={'export_id': 'invalid'}).status_code == 403
        assert client.get('/api/health', params=query).status_code == 403
        assert client.get(url, params=query, headers={'Origin': 'https://other.example'}).status_code == 403
        assert client.get(url.replace(str(pid), str(uuid4())), params=query).status_code == 404
        assert client.get(url, params={'export_id': str(uuid4())}).status_code == 404
        # Browser navigation via <a download> cannot set application headers.
        download = client.get(url, params=query)
        assert download.status_code == 200
        assert 'attachment' in download.headers['content-disposition']
        with zipfile.ZipFile(BytesIO(download.content)) as package:
            assert json.loads(package.read('canvas.json'))['title'] == 'Download'
        assert client.get(url, params=query).status_code == 404
        assert not list(tmp_path.glob('od-canvas-export-*.canvas'))

        # A suppressed download must not leave an unclaimed multi-GB temp file.
        from opendirector.application.library import portable_archive
        monkeypatch.setattr(portable_archive, '_EXPORT_TTL_SECONDS', 0.1)
        abandoned = client.post(url + '/prepare', headers=headers, json=body).json()
        deadline = time.monotonic() + 3
        while list(tmp_path.glob('od-canvas-export-*.canvas')) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not list(tmp_path.glob('od-canvas-export-*.canvas'))
        assert client.get(url, params={'export_id': abandoned['exportId']}).status_code == 404
    finally:
        client.close()

@pytest.mark.parametrize('force_zip64', [False, True])
def test_archive_preserves_literal_text_but_rejects_technical_references(tmp_path, monkeypatch, force_zip64):
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    projects = CreationProjects(LocalProjects(tmp_path / 'workspace'))
    assets = CreationAssets(projects)
    archive = PortableArchiveService(projects, assets)
    pid, session = uuid4(), str(uuid4())
    projects.execute(parse_command({
        'commandId': uuid4(), 'projectId': pid, 'type': 'project.create',
        'payload': {'name': 'Literal text'},
    }))
    projects.open(pid, session)
    aid = _import_png(assets, pid, session)
    text = 'Example opendirector-import://p/i'
    data = {'kind': 'text', 'text': text, 'prompt': 'stream_token=example',
            'generationEvidence': {'output': 'opendirector-import://p/i', 'references': {}}}
    doc = {'nodes': [{'type': 'text', 'data': data}], 'hiddenNodes': [
        {'type': 'image', 'data': {'src': f'opendirector-asset://{pid}/{aid}', 'prompt': text}},
    ]}
    prose = '<p>Example opendirector-import://p/i</p>'
    doc['nodes'].append({'type': 'motion', 'data': {'motion': {'web': {'html': prose}}}})
    prepared = archive.prepare_canvas_archive_export(pid, document=doc, force_zip64=force_zip64)
    path, _ = archive.take_prepared_export(pid, prepared['exportId'])
    try:
        restored = archive.prepare_import(path, session=session)
        try:
            assert restored['document']['nodes'][0]['data'] == data
            assert restored['document']['nodes'][1]['data']['motion']['web']['html'] == prose
            assert restored['document']['hiddenNodes'][0]['data']['prompt'] == text
            assert len(restored['manifest']['assets']) == 1
        finally:
            archive.release_import(UUID(restored['preparationId']), session=session)
    finally:
        path.unlink()
    other = f'/api/creation/projects/{uuid4()}/assets/{aid}/content'
    for bad in [
        {'motion': {'web': {'html': f'<img src="{other}">'}}},
        {'motion': {'web': {'html': f'<img srcset="hero.png 1x, {other} 2x">'}}},
        {'motion': {'web': {'html': '<img srcset="opendirector-import://p/i 1x">'}}},
        {'motion': {'web': {'css': f'url({other})'}}},
        {'motion': {'web': {'script': f'const src = "{other}"'}}},
        {'kind': 'image', 'src': text},
        {'timeline': {'tracks': [{'clips': [{'resource': {'src': text}}]}]}},
        {'stagedImportId': 'i'}, {'stream_token': 'example'},
        {'kind': 'image', 'generationEvidence': {'output': text}},
        {'motion': {'web': {'html': '<img src="opendirector-import://p/i">'}}},
        {'motion': {'web': {'css': 'url(/api/creation/projects/p/content?stream_token=example)'}}},
    ]:
        with pytest.raises(ProjectError) as err:
            archive.prepare_canvas_archive_export(pid, document={'nodes': [{'data': bad}]})
        assert err.value.code == 'archive_unresolved_media'
        assert not archive._prepared_exports
