"""Global skill library: layers, immutable versions, idempotency and HTTP."""
import base64
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from pathlib import Path
import shutil
import stat
import subprocess
import threading
from types import SimpleNamespace
from uuid import uuid4
import zipfile

from fastapi.testclient import TestClient
import pytest

from opendirector import installation
from opendirector.application.library.skill_library import SkillLibrary
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.creation.library_skills import (
    SKILL_MAX_DOCUMENT_BYTES,
    SKILL_MAX_INPUT_BYTES,
    SKILL_MAX_NORMALIZED_BYTES,
    SKILL_MAX_RESOURCES,
    SKILL_MAX_ZIP_ENTRIES,
)
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.creation_projects import CreationProjects
from opendirector.infrastructure.local_projects import LocalProjects
from opendirector.wiring import configure_runtime
from opendirector_api.main import create_app
from opendirector_api.skills import MAX_JSON_BODY_BYTES
from project_paths import project_dir

pytestmark = pytest.mark.cpu


def text_doc(name='demo-skill', description='Demo skill', body='Use this skill.\n',
             extra='', required=''):
    lines = ['---', f'name: {name}', f'description: {description}']
    if required:
        lines.append(f'requiredTools: {required}')
    if extra:
        lines.append(extra.rstrip('\n'))
    lines += ['---', '', body]
    return '\n'.join(lines)


def zip_bytes(files: dict[str, bytes | str], *, symlink: str | None = None):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for path, data in files.items():
            archive.writestr(path, data)
        if symlink is not None:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, 'target')
    return buffer.getvalue()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


@pytest.fixture
def env(tmp_path, monkeypatch):
    configure_runtime()
    builtin = tmp_path / 'builtin'
    builtin.mkdir()
    monkeypatch.setattr(installation, 'builtin_skills', lambda: builtin)
    local = LocalProjects(tmp_path)
    app = create_app(local)
    client = TestClient(app, headers={'X-OpenDirector-Request': '1'})
    yield SimpleNamespace(tmp=tmp_path, builtin=builtin, local=local, app=app, client=client)
    client.close()


def make_project(tmp_path, name='Skill Project'):
    configure_runtime()
    projects = CreationProjects(LocalProjects(tmp_path))
    project_id = uuid4()
    projects.execute(parse_command(dict(
        projectId=project_id, commandId=uuid4(), type='project.create', payload={'name': name},
    )))
    return project_id, project_dir(tmp_path, project_id), projects


def write_skill(root: Path, name: str, body: str = 'Body\n', description: str = 'Read-only skill', **resources):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'SKILL.md').write_text(
        text_doc(name=name, description=description, body=body), encoding='utf-8')
    for relative, content in resources.items():
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding='utf-8')
    return folder


def import_doc(client, content: str | bytes, operation_id: str | None = None, **fields):
    payload = {'content': content if isinstance(content, str) else b64(content),
               'operationId': operation_id or str(uuid4()), **fields}
    if isinstance(content, bytes):
        payload['encoding'] = 'base64'
    return client.post('/api/library/skills/import', json=payload)


def test_three_layers_precedence_and_no_external_tools(env, monkeypatch):
    workspace = env.tmp / '.opendirector' / 'skills'
    write_skill(env.builtin, 'alpha', 'Builtin alpha')
    write_skill(env.builtin, 'shared', 'Builtin shared')
    write_skill(workspace, 'ws-only', 'Workspace only')
    write_skill(workspace, 'shared', 'Workspace shared')
    project_id, directory, _ = make_project(env.tmp)
    project_skills = directory / '.opendirector' / 'skills'
    write_skill(project_skills, 'proj-only', 'Project only')
    write_skill(project_skills, 'shared', 'Project shared')

    imported = import_doc(env.client, text_doc('user-only', 'User skill', 'User body'))
    assert imported.status_code == 200, imported.text

    monkeypatch.setenv('PATH', '')
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: (_ for _ in ()).throw(AssertionError('spawned')))
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: (_ for _ in ()).throw(AssertionError('spawned')))

    all_items = env.client.get('/api/library/skills', params={'projectId': str(project_id)})
    assert all_items.status_code == 200, all_items.text
    rows = all_items.json()['items']
    names = [row['name'] for row in rows]
    assert names == sorted(names, key=lambda value: (value.casefold(),))
    assert names.count('shared') == 1
    shared = next(row for row in rows if row['name'] == 'shared')
    assert shared['source'] == 'project' and shared['layer'] == 'project'
    assert shared['shadowedSources'] == ['project', 'builtin']
    assert shared['shadowedLayers'] == ['workspace', 'builtin']
    assert {row['name'] for row in rows} == {'alpha', 'shared', 'user-only', 'ws-only', 'proj-only'}

    without_project = env.client.get('/api/library/skills').json()['items']
    assert {row['name'] for row in without_project} >= {'alpha', 'shared', 'user-only'}
    assert not {'proj-only', 'ws-only'} & {row['name'] for row in without_project}

    project_only = env.client.get('/api/library/skills', params={'source': 'project', 'projectId': str(project_id)})
    assert project_only.status_code == 200
    assert {row['name'] for row in project_only.json()['items']} == {'proj-only', 'shared', 'ws-only'}
    missing_project = env.client.get('/api/library/skills', params={'source': 'project'})
    assert (missing_project.status_code, missing_project.json()['code']) == (422, 'skill_project_required')
    unknown_project = env.client.get('/api/library/skills', params={
        'source': 'project', 'projectId': str(uuid4())})
    assert unknown_project.status_code == 200
    assert {row['name'] for row in unknown_project.json()['items']} == {'shared', 'ws-only'}

    builtin = env.client.get('/api/library/skills', params={'source': 'builtin'}).json()['items']
    assert {row['name'] for row in builtin} == {'alpha', 'shared'}
    users = env.client.get('/api/library/skills', params={'source': 'user'}).json()['items']
    assert [row['name'] for row in users] == ['user-only']

    detail = env.client.get(f"/api/library/skills/{shared['id']}")
    assert detail.status_code == 200
    assert detail.json()['layer'] == 'project'
    assert detail.json()['document'].endswith('Project shared')
    assert detail.json()['shadowedSources'] == ['project', 'builtin']
    assert [item['path'] for item in detail.json()['resources']] == []


def test_preview_is_read_only_and_parses_text_and_nested_zip(env):
    store = env.tmp / '.opendirector' / 'skill-library'
    before = {str(path.relative_to(store)): path.read_bytes()
              for path in store.rglob('*') if path.is_file()} if store.exists() else {}

    doc = text_doc(
        name='预览技能', description='来自 BOM 与 CRLF', body='Body\nline', required='[asset.read, search]',
        extra='custom:\n  nested: true',
    )
    response = env.client.post('/api/library/skills/preview', json={
        'content': b64(b'\xef\xbb\xbf' + doc.replace('\n', '\r\n').encode('utf-8')),
        'encoding': 'base64',
    })
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview['metadata']['name'] == '预览技能'
    assert preview['metadata']['requiredTools'] == ['asset.read', 'search']
    assert preview['metadata']['extra'] == {'custom': {'nested': True}}
    assert '\r' not in preview['document'] and not preview['document'].startswith('\ufeff')
    assert preview['resources'] == []

    archive = zip_bytes({
        'nested/SKILL.md': text_doc('archive-skill', 'Archive', 'Body\n'),
        'nested/refs/guide.md': 'A\r\nB\r\n',
        'nested/refs/data.json': '\ufeff{"ok": true}\n',
    })
    response = env.client.post('/api/library/skills/preview', json={
        'content': b64(archive), 'encoding': 'base64', 'format': 'zip',
    })
    assert response.status_code == 200, response.text
    zipped = response.json()
    assert zipped['metadata']['name'] == 'archive-skill'
    resources = {item['path']: item for item in zipped['resources']}
    assert set(resources) == {'refs/guide.md', 'refs/data.json'}
    assert resources['refs/guide.md']['size'] == 4
    assert resources['refs/data.json']['size'] == len(b'{"ok": true}\n')

    after = {str(path.relative_to(store)): path.read_bytes()
             for path in store.rglob('*') if path.is_file()} if store.exists() else {}
    assert before == after

    imported = import_doc(env.client, archive, 'archive-import')
    assert imported.status_code == 200, imported.text
    skill_id = imported.json()['skillId']
    detail = env.client.get(f'/api/library/skills/{skill_id}').json()
    contents = {item['path']: item['content'] for item in detail['resources']}
    assert contents == {'refs/guide.md': 'A\nB\n', 'refs/data.json': '{"ok": true}\n'}

    preview_match = env.client.post('/api/library/skills/preview', json={
        'content': text_doc('archive-skill', 'Archive', 'Body changed'),
        'skillId': skill_id,
    }).json()
    assert preview_match['matches'][0]['source'] == 'user'
    assert preview_match['matches'][0]['effective'] is True
    assert preview_match['target']['id'] == skill_id
    assert preview_match['target']['version'] == 1


@pytest.mark.parametrize('label,content,status', [
    ('missing-name', text_doc('', 'Desc', 'Body'), 422),
    ('missing-description', '---\nname: x\n---\n\nBody\n', 422),
    ('missing-body', '---\nname: x\ndescription: Desc\n---\n\n   ', 422),
    ('duplicate-key', '---\nname: x\nname: y\ndescription: Desc\n---\n\nBody\n', 422),
    ('anchor', '---\nname: x\ndescription: Desc\nvalue: &a 1\nother: *a\n---\n\nBody\n', 422),
    ('tag', '---\nname: x\ndescription: Desc\nvalue: !!str hello\n---\n\nBody\n', 422),
    ('non-string-key', '---\nname: x\ndescription: Desc\n1: value\n---\n\nBody\n', 422),
    ('deep-yaml', '---\nname: x\ndescription: Desc\nvalue: ' + '[' * 17 + '1' + ']' * 17 + '\n---\n\nBody\n', 422),
    ('wide-object', '---\nname: x\ndescription: Desc\n' + ''.join(
        f'k{i}: value\n' for i in range(130)) + '---\n\nBody\n', 422),
    ('wide-array', '---\nname: x\ndescription: Desc\nvalue: [' + ', '.join(
        str(i) for i in range(260)) + ']\n---\n\nBody\n', 422),
])
def test_invalid_documents_are_rejected_without_echo(env, label, content, status):
    secret = 'SECRET_UPLOAD_BODY_SHOULD_NOT_LEAK'
    content = content.replace('Body', secret)
    response = env.client.post('/api/library/skills/preview', json={'content': content})
    assert response.status_code == status, (label, response.text)
    assert response.json()['code'] == 'skill_format_invalid'
    assert secret not in response.text
    operation = f'failed-{label}'
    rejected = import_doc(env.client, content, operation)
    assert rejected.status_code == status
    accepted = import_doc(env.client, text_doc('ok-' + label, 'OK', 'Body'), operation)
    assert accepted.status_code == 200, accepted.text


@pytest.mark.parametrize('label,archive,status', [
    ('path-traversal', {'SKILL.md': text_doc('x', 'D'), '../evil.md': 'x'}, 422),
    ('absolute-path', {'SKILL.md': text_doc('x', 'D'), '/evil.md': 'x'}, 422),
    ('backslash-path', {'SKILL.md': text_doc('x', 'D'), 'refs\\evil.md': 'x'}, 422),
    ('unsupported-extension', {'SKILL.md': text_doc('x', 'D'), 'refs/run.py': 'print(1)'}, 422),
    ('case-collision', {'SKILL.md': text_doc('x', 'D'), 'refs/A.md': 'a', 'refs/a.md': 'b'}, 422),
    ('two-skill-files', {'SKILL.md': text_doc('x', 'D'), 'other/SKILL.md': text_doc('y', 'D')}, 422),
    ('broken-utf8', {'SKILL.md': text_doc('x', 'D'), 'refs/a.md': b'\xff'}, 422),
])
def test_invalid_zip_documents_are_rejected_without_echo(env, label, archive, status):
    payload = zip_bytes(archive)
    secret = b'SECRET_UPLOAD_BODY_SHOULD_NOT_LEAK'
    if label == 'broken-utf8':
        payload = zip_bytes({'SKILL.md': text_doc('x', 'D'), 'refs/a.md': b'\xff' + secret})
    response = env.client.post('/api/library/skills/preview', json={
        'content': b64(payload), 'encoding': 'base64', 'format': 'zip',
    })
    assert response.status_code == status, (label, response.text)
    assert response.json()['code'] == 'skill_format_invalid'
    assert secret.decode() not in response.text


def test_zip_limits_and_archive_safety(env):
    symlink = zip_bytes({'SKILL.md': text_doc('linked', 'D')}, symlink='refs/link.md')
    response = env.client.post('/api/library/skills/preview', json={
        'content': b64(symlink), 'encoding': 'base64'})
    assert (response.status_code, response.json()['code']) == (422, 'skill_format_invalid')

    many_entries = {'SKILL.md': text_doc('many', 'D')}
    many_entries.update({f'refs/f{i}.md': 'x' for i in range(SKILL_MAX_ZIP_ENTRIES)})
    response = env.client.post('/api/library/skills/preview', json={
        'content': b64(zip_bytes(many_entries)), 'encoding': 'base64'})
    assert (response.status_code, response.json()['code']) == (413, 'skill_too_large')

    too_many_resources = {'SKILL.md': text_doc('many', 'D')}
    too_many_resources.update({f'refs/f{i}.md': 'x' for i in range(SKILL_MAX_RESOURCES + 1)})
    response = env.client.post('/api/library/skills/preview', json={
        'content': b64(zip_bytes(too_many_resources)), 'encoding': 'base64'})
    assert (response.status_code, response.json()['code']) == (413, 'skill_too_large')

    big_resource = {'SKILL.md': text_doc('big', 'D'), 'refs/big.md': 'x' * (SKILL_MAX_DOCUMENT_BYTES + 1)}
    response = env.client.post('/api/library/skills/preview', json={
        'content': b64(zip_bytes(big_resource)), 'encoding': 'base64'})
    assert (response.status_code, response.json()['code']) == (413, 'skill_too_large')

    total = {'SKILL.md': text_doc('total', 'D')}
    for index in range(5):
        total[f'refs/{index}.md'] = 'x' * (SKILL_MAX_DOCUMENT_BYTES - 1024)
    assert sum(len(value.encode()) for value in total.values()) > SKILL_MAX_NORMALIZED_BYTES
    response = env.client.post('/api/library/skills/preview', json={
        'content': b64(zip_bytes(total)), 'encoding': 'base64'})
    assert (response.status_code, response.json()['code']) == (413, 'skill_too_large')

    oversized = env.client.post(
        '/api/library/skills/preview', content=b'x' * (SKILL_MAX_INPUT_BYTES + 1),
        headers={'content-type': 'text/plain'})
    assert (oversized.status_code, oversized.json()['code']) == (413, 'skill_too_large')


def test_immutable_versions_conflicts_names_and_delete(env):
    write_skill(env.builtin, 'builtin-skill', 'Builtin body')
    created = import_doc(env.client, text_doc('versioned', 'V1', 'First body'), 'create-v1')
    assert created.status_code == 200, created.text
    skill_id = created.json()['skillId']
    v1_detail = env.client.get(f'/api/library/skills/{skill_id}').json()
    v1_export = env.client.get(f'/api/library/skills/{skill_id}/export?version=1').content

    updated = import_doc(env.client, text_doc('versioned', 'V2', 'Second body'),
                         'update-v2', skillId=skill_id, expectedVersion=1)
    assert updated.status_code == 200, updated.text
    assert updated.json()['version'] == 2
    assert env.client.get(f'/api/library/skills/{skill_id}').json()['version'] == 2
    old_detail = env.client.get(f'/api/library/skills/{skill_id}?version=1').json()
    assert old_detail['metadata']['description'] == 'V1'
    assert old_detail['documentFingerprint'] == v1_detail['documentFingerprint']
    assert env.client.get(f'/api/library/skills/{skill_id}/export?version=1').content == v1_export
    assert old_detail['versions'] == [1, 2]

    stale = import_doc(env.client, text_doc('versioned', 'V3', 'Third body'),
                       'stale', skillId=skill_id, expectedVersion=1)
    assert (stale.status_code, stale.json()['code']) == (409, 'skill_version_conflict')
    no_version = import_doc(env.client, text_doc('versioned', 'V3', 'Third body'),
                            'no-version', skillId=skill_id)
    assert no_version.status_code == 409
    same_name = import_doc(env.client, text_doc('versioned', 'Other', 'Other body'), 'same-name')
    assert (same_name.status_code, same_name.json()['code']) == (409, 'skill_name_conflict')
    changed_name = import_doc(env.client, text_doc('renamed', 'V3', 'Third body'),
                              'changed-name', skillId=skill_id, expectedVersion=2)
    assert (changed_name.status_code, changed_name.json()['code']) == (409, 'skill_name_changed')
    builtin_conflict = import_doc(env.client, text_doc('builtin-skill', 'X', 'Body'), 'builtin-name')
    assert (builtin_conflict.status_code, builtin_conflict.json()['code']) == (409, 'skill_builtin_name_conflict')

    builtin_id = env.client.get('/api/library/skills?source=builtin').json()['items'][0]['id']
    readonly = import_doc(env.client, text_doc('builtin-skill', 'X', 'Body'),
                          'readonly-update', skillId=builtin_id, expectedVersion=1)
    assert (readonly.status_code, readonly.json()['code']) == (409, 'skill_read_only')

    wrong_delete = env.client.request('DELETE', f'/api/library/skills/{skill_id}',
                                      json={'operationId': 'delete-wrong', 'expectedVersion': 1})
    assert (wrong_delete.status_code, wrong_delete.json()['code']) == (409, 'skill_version_conflict')
    deleted = env.client.request('DELETE', f'/api/library/skills/{skill_id}',
                                 json={'operationId': 'delete-ok', 'expectedVersion': 2})
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()['state'] == 'deleted'
    assert all(row['id'] != skill_id for row in env.client.get('/api/library/skills').json()['items'])
    assert env.client.get(f'/api/library/skills/{skill_id}').status_code == 404
    fixed = env.client.get(f'/api/library/skills/{skill_id}?version=2')
    assert (fixed.status_code, fixed.json()['state']) == (200, 'deleted')
    assert env.client.get(f'/api/library/skills/{skill_id}/export?version=2').status_code == 200
    cannot_update = import_doc(env.client, text_doc('versioned', 'V3', 'Third body'),
                               'update-deleted', skillId=skill_id, expectedVersion=2)
    assert cannot_update.status_code == 404

    recreated = import_doc(env.client, text_doc('versioned', 'New', 'New body'), 'recreate')
    assert recreated.status_code == 200
    assert recreated.json()['skillId'] != skill_id
    assert env.client.get(f'/api/library/skills/{skill_id}?version=1').json()['state'] == 'deleted'


def test_operation_ids_replay_conflict_and_concurrent_imports(env):
    doc = text_doc('idempotent', 'V1', 'First body')
    first = import_doc(env.client, doc, 'same-op')
    assert first.status_code == 200
    skill_id = first.json()['skillId']
    updated = import_doc(env.client, text_doc('idempotent', 'V2', 'Second body'),
                         'update-op', skillId=skill_id, expectedVersion=1)
    assert updated.status_code == 200
    deleted = env.client.request('DELETE', f'/api/library/skills/{skill_id}',
                                 json={'operationId': 'delete-op', 'expectedVersion': 2})
    assert deleted.status_code == 200

    replay = import_doc(env.client, doc, 'same-op')
    assert replay.status_code == 200
    assert replay.json() == first.json()
    conflict = import_doc(env.client, text_doc('idempotent', 'Changed', 'Other'), 'same-op')
    assert (conflict.status_code, conflict.json()['code']) == (409, 'skill_operation_conflict')
    delete_replay = env.client.request('DELETE', f'/api/library/skills/{skill_id}',
                                       json={'operationId': 'delete-op', 'expectedVersion': 2})
    assert delete_replay.status_code == 200
    assert delete_replay.json() == deleted.json()

    barrier_docs = [text_doc('race-skill', f'Race {index}', f'Body {index}') for index in range(6)]

    def worker(index):
        client = TestClient(env.app, headers={'X-OpenDirector-Request': '1'})
        try:
            return import_doc(client, barrier_docs[index], f'race-{index}')
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(worker, range(6)))
    statuses = [response.status_code for response in responses]
    assert statuses.count(200) == 1, statuses
    conflicts = [response for response in responses if response.status_code != 200]
    assert all(response.status_code == 409 and response.json()['code'] == 'skill_name_conflict'
               for response in conflicts)
    rows = env.client.get('/api/library/skills', params={'source': 'user'}).json()['items']
    assert [row['name'] for row in rows].count('race-skill') == 1
    index = json.loads((env.tmp / '.opendirector' / 'skill-library' / 'index.json').read_text(encoding='utf-8'))
    assert index['version'] == 1
    assert sum(1 for entry in index['entries'].values() if entry['name'] == 'race-skill') == 1


def test_atomic_crash_recovery_corrupt_index_and_blob_verification(env):
    created = import_doc(env.client, text_doc('atomic', 'V1', 'First body'), 'atomic-v1')
    assert created.status_code == 200
    skill_id = created.json()['skillId']
    store_root = env.tmp / '.opendirector' / 'skill-library'
    index_path = store_root / 'index.json'
    old_index = index_path.read_bytes()
    old_blobs = set(path.name for path in (store_root / 'blobs').iterdir())

    service = SkillLibrary(CreationProjects(env.local))
    original_checkpoint = service.store._checkpoint

    def crash_on_index(stage):
        if stage == 'index_before_replace':
            raise RuntimeError('injected index crash')

    service.store._checkpoint = crash_on_index
    with pytest.raises(RuntimeError):
        service.import_skill(text_doc('crash-created', 'New', 'Body').encode(), operation_id='crash-new')
    service.store._checkpoint = crash_on_index
    with pytest.raises(RuntimeError):
        service.import_skill(text_doc('atomic', 'V2', 'Second body').encode(),
                             operation_id='crash-update', skill_id=skill_id, expected_version=1)
    service.store._checkpoint = original_checkpoint

    assert index_path.read_bytes() == old_index
    assert set(path.name for path in (store_root / 'blobs').iterdir()) == old_blobs
    restarted = SkillLibrary(CreationProjects(env.local))
    detail = restarted.get(skill_id)
    assert detail.version == 1 and detail.metadata.description == 'V1'
    assert all(item.name != 'crash-created' for item in restarted.list(source='user').items)

    corrupt = b'{not valid json'
    index_path.write_bytes(corrupt)
    with pytest.raises(ProjectError) as caught:
        restarted.import_skill(text_doc('blocked', 'D', 'Body').encode(), operation_id='blocked')
    assert caught.value.code == 'skill_storage_corrupt'
    assert index_path.read_bytes() == corrupt
    index_path.write_text(json.dumps({'version': 2, 'revision': 1, 'entries': {}, 'operations': {}}),
                          encoding='utf-8')
    unknown = index_path.read_bytes()
    with pytest.raises(ProjectError) as caught:
        restarted.list()
    assert caught.value.code == 'skill_storage_corrupt'
    assert index_path.read_bytes() == unknown

    index_path.write_bytes(old_index)
    index = json.loads(old_index)
    entry = next(iter(index['entries'].values()))
    document_sha = entry['versions'][0]['document']
    blob_path = store_root / 'blobs' / document_sha
    original_blob = blob_path.read_bytes()
    blob_path.write_bytes(b'corrupt')
    with pytest.raises(ProjectError) as caught:
        restarted.get(skill_id)
    assert caught.value.code == 'skill_blob_corrupt'
    blob_path.unlink()
    with pytest.raises(ProjectError) as caught:
        restarted.get(skill_id)
    assert caught.value.code == 'skill_blob_missing'
    blob_path.write_bytes(original_blob)
    assert restarted.get(skill_id).version == 1


def test_export_roundtrip_no_host_fields_and_readonly_full_trees(env):
    write_skill(env.builtin, 'simple-builtin', 'Builtin body', description='Portable builtin',
                **{'refs/guide.md': 'Guide\n'})
    source_doc = text_doc('portable', 'Portable', 'Portable body',
                          extra='custom:\n  keep: [1, 2]', required='[asset.read]')
    archive = zip_bytes({
        'SKILL.md': source_doc,
        'references/guide.md': 'Line1\r\nLine2\r\n',
        'references/table.csv': 'a,b\n1,2\n',
    })
    created = import_doc(env.client, archive, 'portable-import')
    assert created.status_code == 200, created.text
    skill_id = created.json()['skillId']
    detail = env.client.get(f'/api/library/skills/{skill_id}').json()
    exported = env.client.get(f'/api/library/skills/{skill_id}/export')
    assert exported.status_code == 200
    assert exported.headers['content-type'].startswith('application/zip')
    assert "filename*=UTF-8''portable.zip" in exported.headers['content-disposition']
    with zipfile.ZipFile(BytesIO(exported.content)) as archive_out:
        assert archive_out.namelist() == ['SKILL.md', 'references/guide.md', 'references/table.csv']
        exported_doc = archive_out.read('SKILL.md').decode('utf-8')
        assert 'skillId' not in exported_doc and 'source' not in exported_doc
        assert skill_id not in exported_doc
    preview = env.client.post('/api/library/skills/preview', json={
        'content': b64(exported.content), 'encoding': 'base64',
    })
    assert preview.status_code == 200, preview.text
    assert preview.json()['documentFingerprint'] == detail['documentFingerprint']
    assert preview.json()['metadata']['extra'] == detail['metadata']['extra']

    builtin = env.client.get('/api/library/skills?source=builtin').json()['items'][0]
    builtin_export = env.client.get(f"/api/library/skills/{builtin['id']}/export")
    assert builtin_export.status_code == 200
    builtin_detail = env.client.get(f"/api/library/skills/{builtin['id']}").json()
    builtin_preview = env.client.post('/api/library/skills/preview', json={
        'content': b64(builtin_export.content), 'encoding': 'base64'}).json()
    assert builtin_preview['documentFingerprint'] == builtin_detail['documentFingerprint']
    copied = env.client.post(f"/api/library/skills/{builtin['id']}/copy",
                             json={'operationId': 'copy-builtin', 'name': 'copied-builtin'})
    assert copied.status_code == 200, copied.text

    project_id, directory, _ = make_project(env.tmp)
    big_json = json.dumps({'payload': 'x' * (SKILL_MAX_DOCUMENT_BYTES + 4096)})
    complex_dir = directory / '.opendirector' / 'skills' / 'complex-skill'
    complex_dir.mkdir(parents=True)
    (complex_dir / 'SKILL.md').write_text(text_doc('complex-skill', 'Complex', 'Body\n'), encoding='utf-8')
    (complex_dir / 'assets').mkdir()
    (complex_dir / 'assets' / 'large.json').write_text(big_json, encoding='utf-8')
    (complex_dir / 'scripts').mkdir()
    (complex_dir / 'scripts' / 'run.py').write_text('print(1)\n', encoding='utf-8')
    (complex_dir / 'agents').mkdir()
    (complex_dir / 'agents' / 'config.yaml').write_text('mode: test\n', encoding='utf-8')
    rows = env.client.get('/api/library/skills', params={
        'source': 'project', 'projectId': str(project_id)}).json()['items']
    complex_item = next(row for row in rows if row['name'] == 'complex-skill')
    complex_detail = env.client.get(f"/api/library/skills/{complex_item['id']}").json()
    paths = {item['path']: item['size'] for item in complex_detail['resources']}
    assert set(paths) == {'assets/large.json', 'scripts/run.py', 'agents/config.yaml'}
    assert paths['assets/large.json'] == len(big_json)
    refused = env.client.get(f"/api/library/skills/{complex_item['id']}/export")
    assert (refused.status_code, refused.json()['code']) == (422, 'skill_export_unsupported')
    refused_copy = env.client.post(f"/api/library/skills/{complex_item['id']}/copy",
                                   json={'operationId': 'copy-complex', 'name': 'complex-copy'})
    assert (refused_copy.status_code, refused_copy.json()['code']) == (422, 'skill_export_unsupported')
    assert all(row['name'] != 'complex-copy' for row in env.client.get(
        '/api/library/skills?source=user').json()['items'])

def test_http_contract_auth_no_store_localization_and_body_limits(env):
    doc = text_doc('http-skill', 'HTTP', 'Body')
    missing_auth_client = TestClient(env.app)
    forbidden = missing_auth_client.get('/api/library/skills')
    assert forbidden.status_code == 403 and 'invalid_local_request' not in forbidden.text
    assert forbidden.headers['cache-control'] == 'no-store'
    cross = env.client.get('/api/library/skills', headers={'Origin': 'https://evil.example'})
    assert cross.status_code == 403
    assert cross.headers['cache-control'] == 'no-store'
    wrong_host = TestClient(env.app, base_url='http://evil.example',
                            headers={'X-OpenDirector-Request': '1'}).get('/api/library/skills')
    assert wrong_host.status_code == 403
    assert wrong_host.headers['cache-control'] == 'no-store'

    invalid = env.client.post('/api/library/skills/preview', json={'content': 'not a skill'})
    assert (invalid.status_code, invalid.json()['code']) == (422, 'skill_format_invalid')
    assert invalid.headers['cache-control'] == 'no-store'
    english = env.client.post('/api/library/skills/preview', json={'content': 'not a skill'},
                              headers={'Accept-Language': 'en-US'})
    assert english.status_code == 422
    assert english.json()['detail'] == (
        'The skill document is invalid. Check SKILL.md frontmatter, body, YAML metadata, paths and supported text files.')
    chinese = env.client.post('/api/library/skills/preview', json={'content': 'not a skill'},
                              headers={'Accept-Language': 'zh-CN'})
    assert chinese.status_code == 422 and '技能文档' in chinese.json()['detail']

    imported = import_doc(env.client, doc, 'http-import')
    assert imported.status_code == 200
    skill_id = imported.json()['skillId']
    for method, url, kwargs in [
        ('get', '/api/library/skills', {}),
        ('get', f'/api/library/skills/{skill_id}', {}),
        ('get', f'/api/library/skills/{skill_id}/export', {}),
    ]:
        response = getattr(env.client, method)(url, **kwargs)
        assert response.status_code == 200, (url, response.text)
        assert response.headers['cache-control'] == 'no-store'
    unknown = env.client.get(f'/api/library/skills/{uuid4()}',
                             headers={'Accept-Language': 'en-US'})
    assert (unknown.status_code, unknown.json()['code']) == (404, 'skill_not_found')
    assert unknown.headers['cache-control'] == 'no-store'
    assert 'No skill' in unknown.json()['detail']

    missing_operation = env.client.post('/api/library/skills/import',
                                        content=doc.encode(), headers={'content-type': 'text/plain'})
    assert (missing_operation.status_code, missing_operation.json()['code']) == (422, 'invalid_input')
    raw_preview = env.client.post('/api/library/skills/preview', content=doc.replace(
        'http-skill', 'raw-preview').encode(), headers={'content-type': 'text/plain'})
    assert raw_preview.status_code == 200 and raw_preview.json()['metadata']['name'] == 'raw-preview'
    raw_import = env.client.post('/api/library/skills/import', params={'operationId': 'raw-op'},
                                 content=doc.replace('http-skill', 'raw-import').encode(),
                                 headers={'content-type': 'text/plain'})
    assert raw_import.status_code == 200 and raw_import.json()['version'] == 1
    raw_zip = env.client.post('/api/library/skills/preview', content=zip_bytes({
        'SKILL.md': doc.replace('http-skill', 'raw-zip'),
        'refs/a.md': 'A',
    }), headers={'content-type': 'application/zip'})
    assert raw_zip.status_code == 200 and raw_zip.json()['metadata']['name'] == 'raw-zip'

    oversized_json = env.client.post(
        '/api/library/skills/preview', content=b'{' * (MAX_JSON_BODY_BYTES + 1),
        headers={'content-type': 'application/json'})
    assert (oversized_json.status_code, oversized_json.json()['code']) == (413, 'skill_too_large')
    assert oversized_json.headers['cache-control'] == 'no-store'

    for index in range(4):
        imported = import_doc(env.client, text_doc(f'page-{index}', 'Page', 'Body'), f'page-op-{index}')
        assert imported.status_code == 200
    page1 = env.client.get('/api/library/skills', params={'source': 'user', 'search': 'page-', 'limit': 2}).json()
    assert len(page1['items']) == 2 and page1['nextCursor']
    page2 = env.client.get('/api/library/skills', params={
        'source': 'user', 'search': 'page-', 'limit': 2, 'cursor': page1['nextCursor']}).json()
    assert len(page2['items']) == 2 and page2['nextCursor'] is None
    names = [row['name'] for row in page1['items'] + page2['items']]
    assert names == sorted(names, key=lambda value: value.casefold())
    import_doc(env.client, text_doc('page-new', 'Page', 'Body'), 'page-new-op')
    stale = env.client.get('/api/library/skills', params={
        'source': 'user', 'search': 'page-', 'limit': 2, 'cursor': page1['nextCursor']})
    assert (stale.status_code, stale.json()['code']) == (409, 'skill_cursor_stale')
    malformed = env.client.get('/api/library/skills', params={'cursor': 'not-a-cursor'})
    assert (malformed.status_code, malformed.json()['code']) == (409, 'skill_cursor_stale')

    query_deleted = env.client.request(
        'DELETE', f'/api/library/skills/{skill_id}',
        params={'operationId': 'query-delete', 'expectedVersion': 1})
    assert query_deleted.status_code == 200 and query_deleted.json()['state'] == 'deleted'


def test_bundled_skills_are_discoverable_with_complete_resources(tmp_path, monkeypatch):
    configure_runtime()
    repository = Path(__file__).resolve().parents[3]
    real_root = repository / 'packages' / 'agent' / 'skills'
    monkeypatch.setattr(installation, 'builtin_skills', lambda: real_root)
    app = create_app(LocalProjects(tmp_path))
    with TestClient(app, headers={'X-OpenDirector-Request': '1'}) as client:
        rows = client.get('/api/library/skills', params={'source': 'builtin'}).json()['items']
        char = next(row for row in rows if row['name'] == 'character-replacement')
        detail = client.get(f"/api/library/skills/{char['id']}")
        assert detail.status_code == 200
        resources = {item['path']: item['size'] for item in detail.json()['resources']}
        assert 'scripts/build_canvas_batch.py' in resources
        assert 'assets/character-replacement-continuation.json' in resources
        assert resources['assets/character-replacement-continuation.json'] > SKILL_MAX_DOCUMENT_BYTES
        exported = client.get(f"/api/library/skills/{char['id']}/export")
        assert (exported.status_code, exported.json()['code']) == (422, 'skill_export_unsupported')


def test_storage_isolation_and_existing_library_gc(env):
    asset = env.client.post('/api/library/items/upload?name=pic.png',
                            content=b'\x89PNG\r\n\x1a\npixels', headers={'content-type': 'image/png'})
    assert asset.status_code == 200, asset.text
    asset_id = asset.json()['id']
    library_blobs = env.tmp / '.opendirector' / 'library' / 'blobs'
    skill_root = env.tmp / '.opendirector' / 'skill-library'
    assert library_blobs.is_dir()
    assert set(path.name for path in library_blobs.iterdir()) == {asset.json()['blob']}

    imported = import_doc(env.client, text_doc('isolated-skill', 'Isolated', 'Body'), 'isolated-op')
    assert imported.status_code == 200
    skill_id = imported.json()['skillId']
    skill_blobs = skill_root / 'blobs'
    assert skill_blobs.is_dir() and skill_blobs.parent != library_blobs
    skill_blob_names = set(path.name for path in skill_blobs.iterdir())
    assert skill_blob_names and skill_blob_names.isdisjoint({asset.json()['blob']})

    assert env.client.post('/api/library/items/trash', json={'itemIds': [asset_id]}).status_code == 200
    purged = env.client.request('DELETE', f'/api/library/trash/{asset_id}')
    assert purged.status_code == 200
    assert list(library_blobs.iterdir()) == []
    assert set(path.name for path in skill_blobs.iterdir()) == skill_blob_names
    detail = env.client.get(f'/api/library/skills/{skill_id}')
    assert detail.status_code == 200 and detail.json()['version'] == 1

    other = env.client.post('/api/library/items/upload?name=other.png',
                            content=b'other-bytes', headers={'content-type': 'image/png'})
    assert other.status_code == 200
    deleted = env.client.request('DELETE', f'/api/library/skills/{skill_id}',
                                 json={'operationId': 'isolated-delete', 'expectedVersion': 1})
    assert deleted.status_code == 200
    assert (library_blobs / other.json()['blob']).is_file()
    assert set(path.name for path in skill_blobs.iterdir()) == skill_blob_names
    assert [row['id'] for row in env.client.get('/api/library/items').json()] == [other.json()['id']]


def test_list_does_not_read_library_blobs_and_cross_instance_lock(env):
    first = import_doc(env.client, text_doc('no-blob-read', 'No blob', 'Body'), 'no-blob-op')
    second = import_doc(env.client, text_doc('no-blob-read-2', 'No blob', 'Body'), 'no-blob-op-2')
    assert first.status_code == 200 and second.status_code == 200
    service = SkillLibrary(CreationProjects(env.local))
    service.store.read_blob = lambda sha: (_ for _ in ()).throw(AssertionError('list read a blob'))
    listing = service.list(source='all', limit=50)
    assert any(item.name == 'no-blob-read' for item in listing.items)

    service_a = SkillLibrary(CreationProjects(env.local))
    service_b = SkillLibrary(CreationProjects(env.local))
    barrier = __import__('threading').Barrier(2)

    def race(index):
        target = service_a if index == 0 else service_b
        barrier.wait()
        try:
            return target.import_skill(text_doc('cross-instance', f'Race {index}', 'Body').encode(),
                                       operation_id=f'cross-{index}')
        except ProjectError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(race, range(2)))
    successes = [item for item in results if isinstance(item, object) and not isinstance(item, ProjectError)]
    failures = [item for item in results if isinstance(item, ProjectError)]
    assert len(successes) == 1 and len(failures) == 1
    assert failures[0].code == 'skill_name_conflict'
    assert sum(1 for row in service.list(source='user').items if row.name == 'cross-instance') == 1


def test_copy_idempotency_and_same_operation_concurrency(env):
    source = import_doc(env.client, text_doc('copy-source', 'Source', 'Body'), 'copy-source-op')
    assert source.status_code == 200
    source_id = source.json()['skillId']
    copied = env.client.post(f'/api/library/skills/{source_id}/copy',
                             json={'operationId': 'copy-op', 'name': 'copy-dest'})
    assert copied.status_code == 200, copied.text
    replay = env.client.post(f'/api/library/skills/{source_id}/copy',
                             json={'operationId': 'copy-op', 'name': 'copy-dest'})
    assert replay.status_code == 200 and replay.json() == copied.json()
    conflict = env.client.post(f'/api/library/skills/{source_id}/copy',
                               json={'operationId': 'copy-op', 'name': 'copy-other'})
    assert (conflict.status_code, conflict.json()['code']) == (409, 'skill_operation_conflict')
    copy_id = copied.json()['skillId']
    deleted = env.client.request('DELETE', f'/api/library/skills/{copy_id}',
                                 json={'operationId': 'copy-delete', 'expectedVersion': 1})
    assert deleted.status_code == 200
    after_delete = env.client.post(f'/api/library/skills/{source_id}/copy',
                                   json={'operationId': 'copy-op', 'name': 'copy-dest'})
    assert after_delete.json() == copied.json()

    same_doc = text_doc('same-op-race', 'Same op', 'Body')
    barrier = __import__('threading').Barrier(2)

    def worker():
        client = TestClient(env.app, headers={'X-OpenDirector-Request': '1'})
        try:
            barrier.wait()
            return import_doc(client, same_doc, 'same-op-race')
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: worker(), range(2)))
    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json() == responses[1].json()
    rows = [row for row in env.client.get('/api/library/skills', params={'source': 'user'}).json()['items']
            if row['name'] == 'same-op-race']
    assert len(rows) == 1 and rows[0]['version'] == 1


def test_post_publish_sync_failure_keeps_committed_index_and_blobs(env, monkeypatch):
    import opendirector.infrastructure.skill_library_store as store_module

    service = SkillLibrary(CreationProjects(env.local))
    original = store_module.sync_directory
    failed = {'once': True}

    def flaky_sync(path):
        if failed['once'] and Path(path) == service.store.root:
            failed['once'] = False
            raise OSError('injected post-publish directory fsync failure')
        return original(path)

    monkeypatch.setattr(store_module, 'sync_directory', flaky_sync)
    with pytest.raises(OSError):
        service.import_skill(text_doc('sync-fail', 'V1', 'Body').encode(),
                             operation_id='sync-fail-op')

    restarted = SkillLibrary(CreationProjects(env.local))
    item = next(row for row in restarted.list(source='user').items if row.name == 'sync-fail')
    detail = restarted.get(item.id)
    assert detail.version == 1 and detail.metadata.description == 'V1'
    replay = restarted.import_skill(text_doc('sync-fail', 'V1', 'Body').encode(),
                                    operation_id='sync-fail-op')
    assert replay.skillId == item.id and replay.version == 1


def test_incomplete_or_corrupt_index_is_rejected_without_overwrite(env):
    created = import_doc(env.client, text_doc('index-base', 'Base', 'Body'), 'index-op')
    assert created.status_code == 200
    index_path = env.tmp / '.opendirector' / 'skill-library' / 'index.json'
    base = json.loads(index_path.read_bytes())
    cases = [('empty', {})]
    for key in ('version', 'revision', 'entries', 'operations'):
        value = json.loads(json.dumps(base))
        value.pop(key)
        cases.append((f'missing-{key}', value))
    value = json.loads(json.dumps(base)); value['version'] = True
    cases.append(('bool-version', value))
    value = json.loads(json.dumps(base)); value['version'] = 1.0
    cases.append(('float-version', value))
    value = json.loads(json.dumps(base)); value['version'] = 2
    cases.append(('unknown-version', value))
    value = json.loads(json.dumps(base)); value['entries'] = []
    cases.append(('entries-list', value))
    bad_response = json.loads(json.dumps(base))
    next(iter(bad_response['operations'].values()))['response'] = {'bad': 'receipt'}
    cases.append(('bad-response', bad_response))

    for label, value in cases:
        raw = json.dumps(value).encode('utf-8')
        index_path.write_bytes(raw)
        service = SkillLibrary(CreationProjects(env.local))
        with pytest.raises(ProjectError) as caught:
            service.list(source='user')
        assert caught.value.code == 'skill_storage_corrupt', label
        assert index_path.read_bytes() == raw
        with pytest.raises(ProjectError) as caught:
            service.import_skill(text_doc('blocked', 'Blocked', 'Body').encode(),
                                 operation_id=f'blocked-{label}')
        assert caught.value.code == 'skill_storage_corrupt', label
        assert index_path.read_bytes() == raw
        with pytest.raises(ProjectError) as caught:
            service.import_skill(text_doc('index-base', 'Base', 'Body').encode(),
                                 operation_id='index-op')
        assert caught.value.code == 'skill_storage_corrupt', label
        assert index_path.read_bytes() == raw


def test_corrupt_deflate_and_unsupported_zip_version_are_format_invalid(env):
    valid = zip_bytes({'SKILL.md': text_doc('bad-zip', 'Bad', 'Body'), 'refs/a.md': 'A' * 4096})
    with zipfile.ZipFile(BytesIO(valid)) as archive:
        info = archive.getinfo('refs/a.md')
    corrupted = bytearray(valid)
    offset = info.header_offset
    name_length = int.from_bytes(corrupted[offset + 26:offset + 28], 'little')
    extra_length = int.from_bytes(corrupted[offset + 28:offset + 30], 'little')
    start = offset + 30 + name_length + extra_length
    for position in range(start, start + info.compress_size):
        corrupted[position] ^= 0xFF

    buffer = BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        unsupported = zipfile.ZipInfo('SKILL.md')
        unsupported.compress_type = zipfile.ZIP_DEFLATED
        unsupported.extract_version = 100
        archive.writestr(unsupported, text_doc('unsupported-version', 'Bad', 'Body'))

    for label, payload in [('corrupt-deflate', bytes(corrupted)),
                           ('unsupported-version', buffer.getvalue())]:
        preview = env.client.post('/api/library/skills/preview', json={
            'content': b64(payload), 'encoding': 'base64'})
        assert (preview.status_code, preview.json()['code']) == (422, 'skill_format_invalid'), label
        imported = import_doc(env.client, payload, f'bad-zip-{label}')
        assert (imported.status_code, imported.json()['code']) == (422, 'skill_format_invalid'), label


def test_resource_path_length_is_controlled_for_user_and_readonly_layers(env):
    long_user_path = 'refs/' + 'a' * 510 + '.md'
    user_archive = zip_bytes({
        'SKILL.md': text_doc('long-user-path', 'Long', 'Body'),
        long_user_path: 'content',
    })
    preview = env.client.post('/api/library/skills/preview', json={
        'content': b64(user_archive), 'encoding': 'base64'})
    assert (preview.status_code, preview.json()['code']) == (422, 'skill_format_invalid')
    rejected = import_doc(env.client, user_archive, 'long-user-op')
    assert (rejected.status_code, rejected.json()['code']) == (422, 'skill_format_invalid')
    assert env.client.get('/api/library/skills', params={'source': 'user'}).json()['items'] == []

    project_id, directory, _ = make_project(env.tmp)
    folder = directory / '.opendirector' / 'skills' / 'long-readonly'
    folder.mkdir(parents=True)
    (folder / 'SKILL.md').write_text(text_doc('long-readonly', 'Long read-only', 'Body'), encoding='utf-8')
    long_relative = '/'.join(['a' * 200, 'b' * 200, 'c' * 200]) + '/guide.md'
    resource = folder / long_relative
    resource.parent.mkdir(parents=True)
    resource.write_text('read-only content', encoding='utf-8')
    normal = folder / 'refs'
    normal.mkdir()
    (normal / 'guide.md').write_text('normal', encoding='utf-8')

    listing = env.client.get('/api/library/skills', params={
        'source': 'project', 'projectId': str(project_id)})
    assert listing.status_code == 200
    row = next(item for item in listing.json()['items'] if item['name'] == 'long-readonly')
    detail = env.client.get(f"/api/library/skills/{row['id']}")
    assert (detail.status_code, detail.json()['code']) == (422, 'skill_export_unsupported')
    exported = env.client.get(f"/api/library/skills/{row['id']}/export")
    assert (exported.status_code, exported.json()['code']) == (422, 'skill_export_unsupported')
    copied = env.client.post(f"/api/library/skills/{row['id']}/copy",
                             json={'operationId': 'copy-long', 'name': 'long-copy'})
    assert (copied.status_code, copied.json()['code']) == (422, 'skill_export_unsupported')
    assert env.client.get('/api/library/skills', params={'source': 'user'}).json()['items'] == []


def test_deeply_nested_json_body_returns_invalid_input(env):
    body = b'{"value":' + b'[' * 2000 + b'0' + b']' * 2000 + b'}'
    response = env.client.post('/api/library/skills/preview', content=body,
                               headers={'content-type': 'application/json'})
    assert (response.status_code, response.json()['code']) == (422, 'invalid_input')
    assert response.headers['cache-control'] == 'no-store'


def test_nested_index_field_removal_and_types_are_rejected_without_overwrite(env):
    archive = zip_bytes({
        'SKILL.md': text_doc('nested-base', 'Base', 'Body'),
        'refs/a.md': 'resource',
    })
    created = import_doc(env.client, archive, 'nested-op')
    assert created.status_code == 200
    index_path = env.tmp / '.opendirector' / 'skill-library' / 'index.json'
    original_bytes = index_path.read_bytes()
    base = json.loads(original_bytes)
    entry_id = next(iter(base['entries']))
    original_doc = text_doc('nested-base', 'Base', 'Body')

    def fresh():
        return json.loads(json.dumps(base))

    def mutate(label, change):
        value = fresh()
        change(value)
        return label, value

    cases = []
    for field in ('id', 'name', 'state', 'createdAt', 'updatedAt', 'deletedAt', 'versions'):
        cases.append(mutate(f'entry-missing-{field}',
                            lambda value, field=field: value['entries'][entry_id].pop(field)))
    for field in ('version', 'createdAt', 'documentFingerprint', 'metadata', 'document', 'resources'):
        cases.append(mutate(f'version-missing-{field}',
                            lambda value, field=field: value['entries'][entry_id]['versions'][0].pop(field)))
    for field in ('name', 'description', 'requiredTools', 'extra'):
        cases.append(mutate(f'metadata-missing-{field}',
                            lambda value, field=field: value['entries'][entry_id]['versions'][0]['metadata'].pop(field)))
    for field in ('path', 'digest', 'size'):
        cases.append(mutate(f'resource-missing-{field}',
                            lambda value, field=field: value['entries'][entry_id]['versions'][0]['resources'][0].pop(field)))
    for field in ('operationId', 'action', 'requestFingerprint', 'response', 'createdAt'):
        cases.append(mutate(f'operation-missing-{field}',
                            lambda value, field=field: value['operations']['nested-op'].pop(field)))
    for field in ('operationId', 'action', 'skillId', 'version', 'state', 'item'):
        cases.append(mutate(f'receipt-missing-{field}',
                            lambda value, field=field: value['operations']['nested-op']['response'].pop(field)))
    for field in ('id', 'source', 'layer', 'state', 'name', 'description', 'version',
                  'documentFingerprint', 'readOnly', 'effective', 'shadowedSources', 'shadowedLayers'):
        cases.append(mutate(f'receipt-item-missing-{field}',
                            lambda value, field=field: value['operations']['nested-op']['response']['item'].pop(field)))
    cases.extend([
        mutate('entry-state-value', lambda value: value['entries'][entry_id].update(state='unknown')),
        mutate('entry-versions-type', lambda value: value['entries'][entry_id].update(versions={})),
        mutate('version-number-bool', lambda value: value['entries'][entry_id]['versions'][0].update(version=True)),
        mutate('resource-size-float', lambda value: value['entries'][entry_id]['versions'][0]['resources'][0].update(size=1.0)),
        mutate('metadata-tools-type', lambda value: value['entries'][entry_id]['versions'][0]['metadata'].update(requiredTools='x')),
        mutate('metadata-extra-type', lambda value: value['entries'][entry_id]['versions'][0]['metadata'].update(extra=[])),
        mutate('receipt-flag-type', lambda value: value['operations']['nested-op']['response']['item'].update(readOnly='yes')),
    ])

    for label, value in cases:
        raw = json.dumps(value, ensure_ascii=False).encode('utf-8')
        index_path.write_bytes(raw)
        service = SkillLibrary(CreationProjects(env.local))
        with pytest.raises(ProjectError) as caught:
            service.list(source='user')
        assert caught.value.code == 'skill_storage_corrupt', label
        assert index_path.read_bytes() == raw
        with pytest.raises(ProjectError) as caught:
            service.get(entry_id)
        assert caught.value.code == 'skill_storage_corrupt', label
        assert index_path.read_bytes() == raw
        with pytest.raises(ProjectError) as caught:
            service.import_skill(text_doc('blocked', 'Blocked', 'Body').encode(),
                                 operation_id=f'blocked-{label}')
        assert caught.value.code == 'skill_storage_corrupt', label
        assert index_path.read_bytes() == raw
        with pytest.raises(ProjectError) as caught:
            service.import_skill(original_doc.encode(), operation_id='nested-op')
        assert caught.value.code == 'skill_storage_corrupt', label
        assert index_path.read_bytes() == raw

    index_path.write_bytes(original_bytes)
    restored = SkillLibrary(CreationProjects(env.local))
    assert restored.get(entry_id).version == 1


def test_replay_and_failed_requests_do_not_write_index(env, monkeypatch):
    import opendirector.infrastructure.skill_library_store as store_module

    service = SkillLibrary(CreationProjects(env.local))
    doc_v1 = text_doc('replay-write', 'V1', 'Body 1')
    doc_v2 = text_doc('replay-write', 'V2', 'Body 2')
    created = service.import_skill(doc_v1.encode(), operation_id='replay-create')
    updated = service.import_skill(doc_v2.encode(), operation_id='replay-update',
                                   skill_id=created.skillId, expected_version=1)
    deleted = service.delete(created.skillId, expected_version=2,
                             operation_id='replay-delete')
    index_path = env.tmp / '.opendirector' / 'skill-library' / 'index.json'
    index_bytes = index_path.read_bytes()
    blobs = sorted(path.name for path in (index_path.parent / 'blobs').iterdir())
    calls = {'write': 0, 'sync': 0}
    original_sync = store_module.sync_directory

    def unavailable_write(index, *, transaction=None):
        calls['write'] += 1
        raise OSError('injected index write failure')

    def unavailable_sync(path):
        if Path(path) == service.store.root:
            calls['sync'] += 1
            raise OSError('injected index fsync failure')
        return original_sync(path)

    monkeypatch.setattr(service.store, 'write', unavailable_write)
    monkeypatch.setattr(store_module, 'sync_directory', unavailable_sync)

    assert service.import_skill(doc_v1.encode(), operation_id='replay-create') == created
    assert service.import_skill(doc_v2.encode(), operation_id='replay-update',
                                skill_id=created.skillId, expected_version=1) == updated
    assert service.delete(created.skillId, expected_version=2,
                          operation_id='replay-delete') == deleted
    assert index_path.read_bytes() == index_bytes
    assert calls == {'write': 0, 'sync': 0}

    with pytest.raises(ProjectError) as conflict:
        service.import_skill(text_doc('replay-write', 'Other', 'Other body').encode(),
                             operation_id='replay-create')
    assert conflict.value.code == 'skill_operation_conflict'
    with pytest.raises(ProjectError) as missing:
        service.delete(created.skillId, expected_version=2, operation_id='fail-delete')
    assert missing.value.code == 'skill_not_found'
    assert calls == {'write': 0, 'sync': 0}
    assert index_path.read_bytes() == index_bytes

    with pytest.raises(OSError):
        service.import_skill(text_doc('write-fail-new', 'New', 'Body').encode(),
                             operation_id='write-fail')
    assert calls['write'] == 1 and calls['sync'] == 0
    assert index_path.read_bytes() == index_bytes
    assert sorted(path.name for path in (index_path.parent / 'blobs').iterdir()) == blobs


def test_readonly_listing_reads_page_resources_and_matches_detail_fingerprints(env, monkeypatch):
    project_id, directory, _ = make_project(env.tmp)
    project_skills = directory / '.opendirector' / 'skills'
    payload = json.dumps({'payload': 'x' * (32 * 1024)})
    for name in ('page-a', 'page-b', 'page-c', 'page-d'):
        write_skill(project_skills, name, f'{name} body', description=f'{name} desc',
                    **{'assets/large.json': payload})
    service = SkillLibrary(CreationProjects(env.local))
    reads = {}
    original_read = Path.read_bytes

    def recording_read(self):
        data = original_read(self)
        reads[self] = reads.get(self, 0) + len(data)
        return data

    monkeypatch.setattr(Path, 'read_bytes', recording_read)
    listing = service.list(source='project', project_id=project_id, limit=2)
    assert [item.name for item in listing.items] == ['page-a', 'page-b']
    assert listing.nextCursor is not None
    for name in ('page-a', 'page-b'):
        folder = project_skills / name
        assert folder / 'SKILL.md' in reads
        assert folder / 'assets' / 'large.json' in reads
    for name in ('page-c', 'page-d'):
        folder = project_skills / name
        assert folder / 'SKILL.md' in reads
        assert folder / 'assets' / 'large.json' not in reads
    page = listing.items[0]
    detail = service.get(page.id, project_id=project_id)
    assert page.documentFingerprint == detail.documentFingerprint
    assert len(detail.resources) == 1 and detail.resources[0].size == len(payload)
    exported = env.client.get(f'/api/library/skills/{page.id}/export?projectId={project_id}')
    assert exported.status_code == 200
    preview = env.client.post('/api/library/skills/preview', json={
        'content': b64(exported.content), 'encoding': 'base64'})
    assert preview.status_code == 200
    assert preview.json()['documentFingerprint'] == page.documentFingerprint


def test_readonly_cache_is_bounded_and_invalidated_by_source_changes(env, monkeypatch):
    from opendirector.application.library import skill_library as skill_library_module

    project_id, directory, _ = make_project(env.tmp)
    project_skills = directory / '.opendirector' / 'skills'
    for index in range(6):
        write_skill(project_skills, f'cache-{index}', f'Body {index}',
                    **{f'refs/{j}.md': f'data {index} {j}' for j in range(3)})
    monkeypatch.setattr(skill_library_module, 'READONLY_CACHE_LIMIT', 3)
    service = SkillLibrary(CreationProjects(env.local))
    service.list(source='project', project_id=project_id, limit=2)
    assert len(service._readonly_cache) <= 3
    assert all(not hasattr(entry.meta, 'resources') and not hasattr(entry.meta, 'document_bytes')
               for entry in service._readonly_cache.values() if entry.meta is not None)

    monkeypatch.setattr(skill_library_module, 'READONLY_CACHE_LIMIT', 256)
    warm = SkillLibrary(CreationProjects(env.local))
    page = warm.list(source='project', project_id=project_id, limit=2)
    cursor = page.nextCursor
    assert cursor is not None
    before = page.items[0].documentFingerprint
    resource = project_skills / 'cache-0' / 'refs' / '0.md'
    resource.write_text('changed content with a new length', encoding='utf-8')
    with pytest.raises(ProjectError) as stale:
        warm.list(source='project', project_id=project_id, limit=2, cursor=cursor)
    assert stale.value.code == 'skill_cursor_stale'
    refreshed = warm.list(source='project', project_id=project_id, limit=2)
    item = next(row for row in refreshed.items if row.name == 'cache-0')
    assert item.documentFingerprint != before
    detail = warm.get(item.id, project_id=project_id)
    assert detail.documentFingerprint == item.documentFingerprint
    assert detail.resources[0].content == 'changed content with a new length'


def test_readonly_lookups_only_load_matching_skill_resources(env, monkeypatch):
    write_skill(env.builtin, 'builtin-target', 'Target',
                **{'scripts/large.py': 'print(1)\n', 'assets/data.json': 'x' * 4096})
    write_skill(env.builtin, 'builtin-other', 'Other',
                **{'assets/other.json': 'y' * 4096})
    project_id, directory, _ = make_project(env.tmp)
    project_skill = write_skill(directory / '.opendirector' / 'skills', 'builtin-target',
                                'Project target')
    (project_skill / 'refs').mkdir()
    (project_skill / 'refs' / 'project.md').write_text('project resource', encoding='utf-8')
    service = SkillLibrary(CreationProjects(env.local))
    builtin_rows = service.list(source='builtin')
    target_row = next(row for row in builtin_rows.items if row.name == 'builtin-target')
    reads = {}
    original_read = Path.read_bytes

    def recording_read(self):
        data = original_read(self)
        reads[self] = reads.get(self, 0) + len(data)
        return data

    monkeypatch.setattr(Path, 'read_bytes', recording_read)
    detail = SkillLibrary(CreationProjects(env.local)).get(target_row.id)
    assert detail.name == 'builtin-target'
    assert env.builtin / 'builtin-target' / 'SKILL.md' in reads
    assert env.builtin / 'builtin-target' / 'scripts' / 'large.py' in reads
    assert env.builtin / 'builtin-other' / 'SKILL.md' in reads
    assert env.builtin / 'builtin-other' / 'assets' / 'other.json' not in reads

    reads.clear()
    with pytest.raises(ProjectError) as conflict:
        SkillLibrary(CreationProjects(env.local)).import_skill(
            text_doc('builtin-target', 'X', 'Body').encode(), operation_id='builtin-hit')
    assert conflict.value.code == 'skill_builtin_name_conflict'
    assert env.builtin / 'builtin-target' / 'SKILL.md' in reads
    assert env.builtin / 'builtin-target' / 'scripts' / 'large.py' not in reads
    assert env.builtin / 'builtin-other' / 'assets' / 'other.json' not in reads

    project_rows = SkillLibrary(CreationProjects(env.local)).list(
        source='project', project_id=project_id)
    project_row = next(row for row in project_rows.items if row.name == 'builtin-target')
    reads.clear()
    project_service = SkillLibrary(CreationProjects(env.local))
    detail = project_service.get(project_row.id, project_id=project_id)
    assert detail.shadowedSources == ('builtin',)
    assert detail.shadowedLayers == ('builtin',)
    assert project_skill / 'refs' / 'project.md' in reads
    assert env.builtin / 'builtin-target' / 'scripts' / 'large.py' not in reads
    assert env.builtin / 'builtin-other' / 'assets' / 'other.json' not in reads


def run_with_mutation_after_metadata_scan(service, target_name, mutate, action):
    original = service._readonly_meta
    barrier = threading.Barrier(2)
    mutated = threading.Event()
    errors = []
    state = {'triggered': False}

    def wrapped_meta(*args, **kwargs):
        meta = original(*args, **kwargs)
        if meta is not None and meta.metadata.name == target_name and not state['triggered']:
            state['triggered'] = True
            barrier.wait(timeout=5)
            if not mutated.wait(timeout=5):
                raise RuntimeError('mutation did not finish')
        return meta

    def writer():
        try:
            barrier.wait(timeout=5)
            mutate()
        except BaseException as error:
            errors.append(error)
        finally:
            mutated.set()

    service._readonly_meta = wrapped_meta
    thread = threading.Thread(target=writer)
    thread.start()
    thrown = None
    result = None
    try:
        result = action()
    except BaseException as error:
        thrown = error
    finally:
        service._readonly_meta = original
        thread.join(timeout=5)
    if errors:
        raise errors[0]
    assert state['triggered']
    assert not thread.is_alive()
    if thrown is not None:
        raise thrown
    return result



def test_readonly_snapshot_rename_after_metadata_scan(env):
    project_id, directory, _ = make_project(env.tmp)
    project_skills = directory / '.opendirector' / 'skills'
    target = project_skills / 'snapshot-old'
    write_skill(project_skills, 'snapshot-a', 'First\n')

    def reset():
        target.mkdir(parents=True, exist_ok=True)
        (target / 'SKILL.md').write_text(
            text_doc('snapshot-old', 'Old', 'Old body\n'), encoding='utf-8')
        refs = target / 'refs'
        refs.mkdir(exist_ok=True)
        (refs / 'a.md').write_text('old-resource', encoding='utf-8')

    def mutate():
        (target / 'SKILL.md').write_text(
            text_doc('snapshot-new', 'New', 'New body\n'), encoding='utf-8')

    reset()
    seed = SkillLibrary(CreationProjects(env.local))
    old_item = next(row for row in seed.list(source='project', project_id=project_id).items
                    if row.name == 'snapshot-old')
    old_id = old_item.id

    for operation in ('detail', 'export', 'copy'):
        reset()
        service = SkillLibrary(CreationProjects(env.local))
        if operation == 'detail':
            action = lambda service=service: service.get(old_id, project_id=project_id)
        elif operation == 'export':
            action = lambda service=service: service.export(old_id, project_id=project_id)
        else:
            action = lambda service=service: service.copy(
                old_id, 'snapshot-copy', operation_id='copy-rename')
        with pytest.raises(ProjectError) as caught:
            run_with_mutation_after_metadata_scan(
                service, 'snapshot-old', mutate, action)
        assert caught.value.code == 'skill_not_found', operation
    assert env.client.get('/api/library/skills', params={'source': 'user'}).json()['items'] == []

    reset()
    service = SkillLibrary(CreationProjects(env.local))
    listing = run_with_mutation_after_metadata_scan(
        service, 'snapshot-old', mutate,
        lambda: service.list(source='project', project_id=project_id, limit=10))
    assert [item.name for item in listing.items] == ['snapshot-a', 'snapshot-new']
    assert all(item.id != old_id for item in listing.items)
    new_item = next(item for item in listing.items if item.name == 'snapshot-new')
    new_detail = service.get(new_item.id, project_id=project_id)
    assert new_detail.name == 'snapshot-new'
    assert new_item.documentFingerprint == new_detail.documentFingerprint

    reset()
    seed_cursor = SkillLibrary(CreationProjects(env.local))
    cursor = seed_cursor.list(source='project', project_id=project_id, limit=1).nextCursor
    assert cursor is not None
    cursor_service = SkillLibrary(CreationProjects(env.local))
    with pytest.raises(ProjectError) as stale:
        run_with_mutation_after_metadata_scan(
            cursor_service, 'snapshot-old', mutate,
            lambda: cursor_service.list(
                source='project', project_id=project_id, limit=1, cursor=cursor))
    assert stale.value.code == 'skill_cursor_stale'


def test_readonly_snapshot_resource_change_after_metadata_scan(env):
    project_id, directory, _ = make_project(env.tmp)
    project_skills = directory / '.opendirector' / 'skills'
    target = project_skills / 'snapshot-resource'
    write_skill(project_skills, 'snapshot-a', 'First\n')

    def reset():
        target.mkdir(parents=True, exist_ok=True)
        (target / 'SKILL.md').write_text(
            text_doc('snapshot-resource', 'V1', 'Body V1\n'), encoding='utf-8')
        refs = target / 'refs'
        refs.mkdir(exist_ok=True)
        (refs / 'data.md').write_text('A', encoding='utf-8')

    def mutate():
        (target / 'SKILL.md').write_text(
            text_doc('snapshot-resource', 'V2', 'Body V2 longer\n'), encoding='utf-8')
        (target / 'refs' / 'data.md').write_text('B' * 257, encoding='utf-8')

    reset()
    seed = SkillLibrary(CreationProjects(env.local))
    old_item = next(row for row in seed.list(source='project', project_id=project_id).items
                    if row.name == 'snapshot-resource')
    skill_id = old_item.id

    reset()
    service = SkillLibrary(CreationProjects(env.local))
    detail = run_with_mutation_after_metadata_scan(
        service, 'snapshot-resource', mutate,
        lambda: service.get(skill_id, project_id=project_id))
    assert detail.id == skill_id and detail.name == 'snapshot-resource'
    assert detail.metadata.description == 'V2'
    assert detail.document.endswith('Body V2 longer\n')
    assert detail.resources[0].content == 'B' * 257
    assert detail.resources[0].size == 257
    expected_fp = detail.documentFingerprint
    assert expected_fp != old_item.documentFingerprint

    reset()
    service = SkillLibrary(CreationProjects(env.local))
    _, exported = run_with_mutation_after_metadata_scan(
        service, 'snapshot-resource', mutate,
        lambda: service.export(skill_id, project_id=project_id))
    with zipfile.ZipFile(BytesIO(exported)) as archive:
        assert 'Body V2 longer' in archive.read('SKILL.md').decode('utf-8')
        assert archive.read('refs/data.md') == ('B' * 257).encode('utf-8')
    preview = env.client.post('/api/library/skills/preview', json={
        'content': b64(exported), 'encoding': 'base64'})
    assert preview.status_code == 200
    assert preview.json()['documentFingerprint'] == expected_fp

    reset()
    service = SkillLibrary(CreationProjects(env.local))
    receipt = run_with_mutation_after_metadata_scan(
        service, 'snapshot-resource', mutate,
        lambda: service.copy(
            skill_id, 'snapshot-copied', operation_id='copy-resource-snapshot'))
    copied = service.get(receipt.skillId)
    assert copied.metadata.description == 'V2'
    assert copied.resources[0].content == 'B' * 257
    _, copied_export = service.export(receipt.skillId)
    copied_preview = env.client.post('/api/library/skills/preview', json={
        'content': b64(copied_export), 'encoding': 'base64'})
    assert copied_preview.status_code == 200
    assert copied_preview.json()['documentFingerprint'] == copied.documentFingerprint
    assert copied.documentFingerprint != expected_fp

    reset()
    service = SkillLibrary(CreationProjects(env.local))
    listing = run_with_mutation_after_metadata_scan(
        service, 'snapshot-resource', mutate,
        lambda: service.list(source='project', project_id=project_id, limit=10))
    item = next(row for row in listing.items if row.name == 'snapshot-resource')
    assert item.description == 'V2'
    assert item.documentFingerprint == expected_fp
    detail_again = service.get(item.id, project_id=project_id)
    assert detail_again.metadata.description == 'V2'
    assert item.documentFingerprint == detail_again.documentFingerprint

    reset()
    seed_cursor = SkillLibrary(CreationProjects(env.local))
    cursor = seed_cursor.list(source='project', project_id=project_id, limit=1).nextCursor
    assert cursor is not None
    cursor_service = SkillLibrary(CreationProjects(env.local))
    with pytest.raises(ProjectError) as stale:
        run_with_mutation_after_metadata_scan(
            cursor_service, 'snapshot-resource', mutate,
            lambda: cursor_service.list(
                source='project', project_id=project_id, limit=1, cursor=cursor))
    assert stale.value.code == 'skill_cursor_stale'


def test_readonly_snapshot_persistent_changes_return_controlled_stale(env, monkeypatch):
    project_id, directory, _ = make_project(env.tmp)
    project_skills = directory / '.opendirector' / 'skills'
    write_skill(project_skills, 'snapshot-flap', 'Body\n')
    service = SkillLibrary(CreationProjects(env.local))
    original_read = Path.read_bytes
    target = project_skills / 'snapshot-flap' / 'SKILL.md'
    counter = {'value': 0}

    def flapping_read(self):
        if self == target:
            counter['value'] += 1
            self.write_text(text_doc(
                'snapshot-flap', f"D{counter['value']}",
                f"Body {'x' * (100 + counter['value'])}\n"), encoding='utf-8')
        return original_read(self)

    monkeypatch.setattr(Path, 'read_bytes', flapping_read)
    with pytest.raises(ProjectError) as caught:
        service.list(source='project', project_id=project_id)
    assert caught.value.code == 'skill_source_stale'
    response = env.client.get(
        '/api/library/skills', params={'source': 'project', 'projectId': str(project_id)},
        headers={'Accept-Language': 'en-US'})
    assert (response.status_code, response.json()['code']) == (409, 'skill_source_stale')
    assert response.headers['cache-control'] == 'no-store'
    assert response.json()['detail'] == (
        'The read-only skill files kept changing while they were read. Retry shortly.')



def test_readonly_root_scan_retries_directory_rename_during_scan(env):
    write_skill(env.builtin, 'alpha', 'Alpha\n')

    def reset():
        for name in ('old', 'new'):
            folder = env.builtin / name
            if folder.exists():
                shutil.rmtree(folder)
        write_skill(env.builtin, 'old', 'Old body\n')

    def rename():
        source = env.builtin / 'old'
        target = env.builtin / 'new'
        source.rename(target)
        (target / 'SKILL.md').write_text(
            text_doc('new', 'New description', 'New body\n'), encoding='utf-8')

    reset()
    seed = SkillLibrary(CreationProjects(env.local))
    old_item = next(row for row in seed.list(source='builtin').items if row.name == 'old')
    old_id = old_item.id

    reset()
    service = SkillLibrary(CreationProjects(env.local))
    listing = run_with_mutation_after_metadata_scan(
        service, 'old', rename, lambda: service.list(source='builtin'))
    assert [item.name for item in listing.items] == ['alpha', 'new']
    new_item = next(item for item in listing.items if item.name == 'new')
    assert new_item.id != old_id
    assert new_item.documentFingerprint == service.get(new_item.id).documentFingerprint

    reset()
    service = SkillLibrary(CreationProjects(env.local))
    with pytest.raises(ProjectError) as missing:
        run_with_mutation_after_metadata_scan(
            service, 'old', rename,
            lambda: service.get(old_id))
    assert missing.value.code == 'skill_not_found'

    reset()
    service = SkillLibrary(CreationProjects(env.local))
    with pytest.raises(ProjectError) as conflict:
        run_with_mutation_after_metadata_scan(
            service, 'old', rename,
            lambda: service.import_skill(
                text_doc('new', 'Upload', 'Body\n').encode(),
                operation_id='rename-conflict'))
    assert conflict.value.code == 'skill_builtin_name_conflict'

    reset()
    service = SkillLibrary(CreationProjects(env.local))
    receipt = run_with_mutation_after_metadata_scan(
        service, 'old', rename,
        lambda: service.import_skill(
            text_doc('old', 'Upload', 'Body\n').encode(),
            operation_id='rename-old-free'))
    assert receipt.skillId is not None


def test_readonly_root_scan_retries_directory_rename_during_metadata_read(env, monkeypatch):
    write_skill(env.builtin, 'alpha', 'Alpha\n')
    folder = write_skill(env.builtin, 'old', 'Old body\n')
    old_skill = folder / 'SKILL.md'
    original_read = Path.read_bytes
    mutated = {'done': False}

    def renaming_read(self):
        if self == old_skill and not mutated['done']:
            mutated['done'] = True
            target = env.builtin / 'new'
            folder.rename(target)
            (target / 'SKILL.md').write_text(
                text_doc('new', 'New description', 'New body\n'), encoding='utf-8')
        return original_read(self)

    monkeypatch.setattr(Path, 'read_bytes', renaming_read)
    service = SkillLibrary(CreationProjects(env.local))
    listing = service.list(source='builtin')
    assert [item.name for item in listing.items] == ['alpha', 'new']
    assert mutated['done']


def test_preview_snapshot_retries_rename_during_metadata_scan(env):
    write_skill(env.builtin, 'alpha', 'Alpha\n')

    def reset():
        for name in ('snap-old', 'snap-new'):
            folder = env.builtin / name
            if folder.exists():
                shutil.rmtree(folder)
        write_skill(env.builtin, 'snap-old', 'Old body\n',
                    **{'refs/a.md': 'old resource'})

    def rename():
        source = env.builtin / 'snap-old'
        target = env.builtin / 'snap-new'
        source.rename(target)
        (target / 'SKILL.md').write_text(
            text_doc('snap-new', 'New description', 'New body\n'), encoding='utf-8')

    reset()
    service = SkillLibrary(CreationProjects(env.local))
    preview = run_with_mutation_after_metadata_scan(
        service, 'snap-old', rename,
        lambda: service.preview(text_doc('snap-new', 'Upload', 'Upload body\n').encode()))
    assert [match.name for match in preview.matches] == ['snap-new']
    assert preview.matches[0].effective is True
    assert preview.matches[0].layer == 'builtin'
