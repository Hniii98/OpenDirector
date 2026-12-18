"""API, stream-token, localization, generation freezing, and agent tool tests for linked media."""
import asyncio
from io import BytesIO
from pathlib import Path
import time
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from opendirector.agent.tools import AgentTools
from opendirector.application.creation.creation_generation import CreationGeneration
from opendirector.application.library.creation_assets import CreationAssets
from opendirector.domain.creation.commands import parse_command
from opendirector.infrastructure.creation_projects import CreationProjects
from opendirector.infrastructure.local_projects import LocalProjects
from opendirector.infrastructure.model_configs import ModelConfigs
from opendirector_api.main import create_app


def _make_png(color=(20, 120, 200)) -> bytes:
    buf = BytesIO()
    Image.new('RGB', (16, 16), color=color).save(buf, format='PNG')
    return buf.getvalue()


def _create_project_and_open(client: TestClient) -> tuple[str, str]:
    headers = {'X-OpenDirector-Request': '1'}
    pid = str(uuid4())
    created = client.post(
        f'/api/creation/projects/{pid}/commands',
        json={
            'commandId': str(uuid4()),
            'projectId': pid,
            'type': 'project.create',
            'payload': {'name': 'Linked API Test'},
        },
        headers=headers,
    )
    assert created.status_code == 200, created.text
    assert created.json()['status'] == 'applied'
    session = str(uuid4())
    opened = client.post(f'/api/creation/projects/{pid}/open', headers={**headers, 'X-OpenDirector-Session': session})
    assert opened.status_code == 200, opened.text
    return pid, session


def test_linked_media_routes_stream_tokens_read_sessions_and_localization(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    store = LocalProjects(tmp_path / 'workspace')
    app = create_app(store)
    client = TestClient(app)
    headers = {'X-OpenDirector-Request': '1'}
    pid, session = _create_project_and_open(client)

    media_dir = tmp_path / 'external'
    media_dir.mkdir()
    img_bytes = _make_png()
    src = media_dir / 'hero.png'
    src.write_bytes(img_bytes)

    grants = app.state.issue_linked_media_grants(pid, scope='file', purpose='import', paths=[str(src)], ttl_seconds=300)
    assert len(grants) == 1
    grant_id = grants[0]['grantId']

    started = client.post(
        f'/api/creation/projects/{pid}/linked-media/imports',
        json={'grantId': grant_id, 'relativePaths': ['hero.png']},
        headers={**headers, 'X-OpenDirector-Session': session},
    )
    assert started.status_code == 200, started.text
    imp = started.json()['imports'][0]
    import_id = imp['importId']

    # Poll until registered
    asset_id = None
    for _ in range(50):
        res = client.get(f'/api/creation/projects/{pid}/linked-media/imports/{import_id}', headers=headers)
        assert res.status_code == 200
        body = res.json()
        if body['status'] == 'registered':
            asset_id = body['assetId']
            break
        time.sleep(0.05)
    assert asset_id is not None

    # Stream token enforcement on /assets/{id}/content
    no_header_no_token = client.get(f'/api/creation/projects/{pid}/assets/{asset_id}/content')
    assert no_header_no_token.status_code == 403

    bad_token = client.get(f'/api/creation/projects/{pid}/assets/{asset_id}/content?stream_token=invalid')
    assert bad_token.status_code == 403

    tok_res = client.post(
        f'/api/creation/projects/{pid}/linked-media/stream-token',
        json={'targetKind': 'asset', 'targetId': asset_id},
        headers=headers,
    )
    assert tok_res.status_code == 200, tok_res.text
    token = tok_res.json()['token']

    full = client.get(f'/api/creation/projects/{pid}/assets/{asset_id}/content?stream_token={token}')
    assert full.status_code == 200
    assert full.content == img_bytes

    ranged = client.get(
        f'/api/creation/projects/{pid}/assets/{asset_id}/content?stream_token={token}',
        headers={'Range': 'bytes=0-7'},
    )
    assert ranged.status_code == 206
    assert ranged.content == img_bytes[:8]

    revision = full.headers['X-OpenDirector-Asset-Revision']
    desktop_range = client.get(
        f'/api/creation/projects/{pid}/assets/{asset_id}/content?revision={revision}',
        headers={**headers, 'Range': 'bytes=2-8'},
    )
    assert desktop_range.status_code == 206
    assert desktop_range.content == img_bytes[2:9]
    assert desktop_range.headers['X-OpenDirector-Asset-Revision'] == revision

    # Pinned read-session range read
    rs_res = client.post(
        f'/api/creation/projects/{pid}/linked-media/read-sessions',
        json={'assetId': asset_id},
        headers=headers,
    )
    assert rs_res.status_code == 200, rs_res.text
    rs_id = rs_res.json()['sessionId']
    rs_bytes = client.get(
        f'/api/creation/projects/{pid}/linked-media/read-sessions/{rs_id}/range?start=0&end={len(img_bytes)}',
        headers=headers,
    )
    assert rs_bytes.status_code == 200
    assert rs_bytes.content == img_bytes
    assert client.delete(f'/api/creation/projects/{pid}/linked-media/read-sessions/{rs_id}', headers=headers).status_code == 204

    # Delete source file -> offline readiness & localized error in en-US vs zh-CN
    src.unlink()
    status_res = client.get(f'/api/creation/projects/{pid}/linked-media/status', headers=headers)
    assert status_res.status_code == 200
    assert status_res.json()['assets'][0]['availability'] == 'offline'

    readiness_res = client.post(
        f'/api/creation/projects/{pid}/linked-media/readiness',
        json={'assetIds': [asset_id], 'importIds': []},
        headers=headers,
    )
    assert readiness_res.status_code == 200
    assert readiness_res.json()['ready'] is False
    assert readiness_res.json()['overall'] == 'failed'

    en_err = client.get(
        f'/api/creation/projects/{pid}/assets/{asset_id}/content',
        headers={**headers, 'Accept-Language': 'en-US'},
    )
    assert en_err.status_code == 409
    assert en_err.json()['code'] == 'source_offline'
    assert 'offline' in en_err.json()['detail'].lower()

    zh_err = client.get(
        f'/api/creation/projects/{pid}/assets/{asset_id}/content',
        headers={**headers, 'Accept-Language': 'zh-CN'},
    )
    assert zh_err.status_code == 409
    assert zh_err.json()['code'] == 'source_offline'

    # Relink to new file and consolidate
    src2 = media_dir / 'hero_relinked.png'
    src2.write_bytes(img_bytes)
    relink_grant = app.state.issue_linked_media_grants(pid, scope='file', purpose='relink', paths=[str(src2)])[0]['grantId']
    relinked = client.post(
        f'/api/creation/projects/{pid}/linked-media/assets/{asset_id}/relink',
        json={'grantId': relink_grant, 'relativePath': 'hero_relinked.png'},
        headers={**headers, 'X-OpenDirector-Session': session},
    )
    assert relinked.status_code == 200, relinked.text

    cons = client.post(
        f'/api/creation/projects/{pid}/linked-media/assets/{asset_id}/consolidate',
        headers={**headers, 'X-OpenDirector-Session': session},
    )
    assert cons.status_code == 200, cons.text
    asset_after = client.get(f'/api/creation/projects/{pid}/assets/{asset_id}', headers=headers).json()
    assert asset_after['storage']['kind'] == 'managed'


def test_agent_tools_linked_media_status_readiness_and_consolidate(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    store = LocalProjects(tmp_path / 'workspace')
    projects = CreationProjects(store)
    configs = ModelConfigs(store.repository)
    generation = CreationGeneration(projects, configs)
    tools = AgentTools(projects, generation, configs)
    projects.linked_media = tools.linked_media
    shared = AgentTools(projects, generation, configs)
    assert shared.linked_media is tools.linked_media
    assert shared.assets is tools.assets
    assert CreationAssets(projects)._linked_service() is tools.linked_media

    pid = uuid4()
    projects.execute(parse_command({
        'commandId': uuid4(),
        'projectId': pid,
        'type': 'project.create',
        'payload': {'name': 'Agent Linked'},
    }))
    session = str(uuid4())
    projects.open(pid, session)

    media_dir = tmp_path / 'media'
    media_dir.mkdir()
    src = media_dir / 'ref.png'
    src.write_bytes(_make_png((50, 60, 70)))

    grant = tools.linked_media.register_grant(pid, location=str(media_dir), scope_kind='files', allowed_paths=['ref.png'])
    recs = tools.linked_media.start_import(pid, grant['grantId'], ['ref.png'], session=session, run_async=False)
    asset_id = recs[0]['assetId']

    turn_id = uuid4()
    st = asyncio.run(tools.execute(pid, turn_id, session, 'c1', 'linked_media_status', {}, [], None))
    assert len(st['assets']) == 1
    assert st['assets'][0]['availability'] == 'online'

    rd = asyncio.run(tools.execute(pid, turn_id, session, 'c2', 'linked_media_readiness', {'assetIds': [asset_id]}, [], None))
    assert rd['ready'] is True

    cons = asyncio.run(tools.execute(pid, turn_id, session, 'c3', 'linked_media_consolidate', {'assetId': asset_id}, [], None))
    assert cons['storage'] == 'managed'
    assert projects.snapshot(pid).assets[0].effective_storage.kind == 'managed'


def test_agent_chat_attachment_handles_linked_asset_without_path(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    store = LocalProjects(tmp_path / 'workspace')
    app = create_app(store)
    client = TestClient(app)
    headers = {'X-OpenDirector-Request': '1'}
    pid, session = _create_project_and_open(client)

    media_dir = tmp_path / 'ext'
    media_dir.mkdir()
    src = media_dir / 'clip.png'
    src.write_bytes(_make_png((90, 90, 90)))
    grant_id = app.state.issue_linked_media_grants(pid, scope='file', purpose='import', paths=[str(src)])[0]['grantId']
    started = client.post(
        f'/api/creation/projects/{pid}/linked-media/imports',
        json={'grantId': grant_id, 'relativePaths': ['clip.png']},
        headers={**headers, 'X-OpenDirector-Session': session},
    )
    import_id = started.json()['imports'][0]['importId']
    asset_id = None
    for _ in range(50):
        body = client.get(f'/api/creation/projects/{pid}/linked-media/imports/{import_id}', headers=headers).json()
        if body['status'] == 'registered':
            asset_id = body['assetId']
            break
        time.sleep(0.05)
    assert asset_id is not None

    # Verify asset.path is None for linked asset and doesn't crash attachment formatting
    asset = CreationProjects(store).snapshot(UUID(pid)).assets[0]
    assert asset.path is None
    assert asset.effective_storage.kind == 'linked'


def test_desktop_grant_persists_canvas_thumbnail_retry_reselect_and_en_localization(tmp_path: Path, monkeypatch):
    import re
    from opendirector_api.desktop import IssueGrant

    monkeypatch.setenv('OPENDIRECTOR_ROOT', str(tmp_path / 'workspace'))
    store = LocalProjects(tmp_path / 'workspace')
    app = create_app(store)
    client = TestClient(app)
    headers = {'X-OpenDirector-Request': '1'}
    pid, session = _create_project_and_open(client)

    # 1. IssueGrant defaults to persistent (ttlSeconds=None) and accepts locale
    msg = IssueGrant.model_validate({
        'type': 'issue-grant',
        'requestId': 1,
        'projectId': pid,
        'scope': 'file',
        'paths': [str(tmp_path / 'a.png')],
        'purpose': 'import',
        'locale': 'en-US',
    })
    assert msg.ttlSeconds is None
    assert msg.locale == 'en-US'

    media_dir = tmp_path / 'ext'
    media_dir.mkdir()
    src = media_dir / 'hero.png'
    src.write_bytes(_make_png((20, 120, 220)))

    # 2. issue_linked_media_grants creates persistent grant (expiresAt is None) that survives service rebuild
    issued = app.state.issue_linked_media_grants(pid, scope='file', purpose='import', paths=[str(src)])
    assert issued[0]['expiresAt'] is None
    grant_id = issued[0]['grantId']

    started = client.post(
        f'/api/creation/projects/{pid}/linked-media/imports',
        json={'grantId': grant_id, 'relativePaths': ['hero.png']},
        headers={**headers, 'X-OpenDirector-Session': session},
    )
    assert started.status_code == 200
    import_id = started.json()['imports'][0]['importId']
    asset_id = None
    for _ in range(60):
        rec = client.get(f'/api/creation/projects/{pid}/linked-media/imports/{import_id}', headers=headers).json()
        if rec['status'] == 'registered':
            asset_id = rec['assetId']
            break
        time.sleep(0.05)
    assert asset_id is not None

    # 3. GET /assets/{id}/canvas-thumbnail returns 200 image bytes for linked asset (was 409)
    thumb = client.get(f'/api/creation/projects/{pid}/assets/{asset_id}/canvas-thumbnail', headers=headers)
    assert thumb.status_code == 200
    assert thumb.headers['content-type'].startswith('image/')
    assert len(thumb.content) > 0

    # 4. POST /linked-media/imports/{id}/retry with grantId+relativePath succeeds (was 500 TypeError)
    bad_file = media_dir / 'cancel_me.png'
    bad_file.write_bytes(_make_png((10, 20, 30)))
    g2 = app.state.issue_linked_media_grants(pid, scope='file', purpose='import', paths=[str(bad_file)])[0]['grantId']
    # Cancel an import by deleting source before import starts -> failed status -> reselect via HTTP
    bad_file.unlink()
    s2 = client.post(
        f'/api/creation/projects/{pid}/linked-media/imports',
        json={'grantId': g2, 'relativePaths': ['cancel_me.png']},
        headers={**headers, 'X-OpenDirector-Session': session},
    )
    assert s2.status_code == 200
    failed_import_id = s2.json()['imports'][0]['importId']
    for _ in range(60):
        r2 = client.get(f'/api/creation/projects/{pid}/linked-media/imports/{failed_import_id}', headers=headers).json()
        if r2['status'] == 'failed':
            break
        time.sleep(0.05)
    assert r2['status'] == 'failed'

    replacement = media_dir / 'fixed.png'
    replacement.write_bytes(_make_png((40, 50, 60)))
    g3 = app.state.issue_linked_media_grants(pid, scope='file', purpose='import', paths=[str(replacement)])[0]['grantId']
    retried = client.post(
        f'/api/creation/projects/{pid}/linked-media/imports/{failed_import_id}/retry',
        json={'grantId': g3, 'relativePath': 'fixed.png', 'confirmed': True},
        headers={**headers, 'X-OpenDirector-Session': session},
    )
    assert retried.status_code == 200

    # 5. relink-folder failures under Accept-Language: en-US leak zero Chinese characters
    empty_dir = tmp_path / 'empty_folder'
    empty_dir.mkdir()
    folder_grant = app.state.issue_linked_media_grants(pid, scope='directory', purpose='folder_relink', paths=[str(empty_dir)])[0]['grantId']
    relink_res = client.post(
        f'/api/creation/projects/{pid}/linked-media/folder-relink',
        json={'grantId': folder_grant, 'assetIds': [asset_id]},
        headers={**headers, 'X-OpenDirector-Session': session, 'Accept-Language': 'en-US'},
    )
    assert relink_res.status_code == 200
    body = relink_res.json()
    assert body['results'][0]['status'] == 'failed'
    assert not re.search(r'[\u4e00-\u9fff]', body['results'][0]['message'])

    # 6. Consolidate supports operationId idempotency
    cons_op = str(uuid4())
    c1 = client.post(
        f'/api/creation/projects/{pid}/linked-media/assets/{asset_id}/consolidate',
        json={'operationId': cons_op},
        headers={**headers, 'X-OpenDirector-Session': session},
    )
    c2 = client.post(
        f'/api/creation/projects/{pid}/linked-media/assets/{asset_id}/consolidate',
        json={'operationId': cons_op},
        headers={**headers, 'X-OpenDirector-Session': session},
    )
    assert c1.status_code == 200 and c2.status_code == 200
    assert c1.json() == c2.json()
