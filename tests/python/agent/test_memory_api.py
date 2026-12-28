from contextlib import contextmanager
import json
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from filelock import FileLock
from opendirector.agent import memory as agent_memory
from opendirector.agent.memory import fold, record_counts
from opendirector.domain.creation.assets import AssetRef
from opendirector.domain.memory import (
    MemoryCounts,
    MemoryEvidence,
    MemoryJournalEntry,
    MemoryRecord,
    ObservationRecordInput,
    MemoryScope,
    MemoryState,
)
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure import memory_store as memory_store_module
from opendirector.infrastructure import recycle
from opendirector.infrastructure.creation_projects import CreationProjects
from opendirector.infrastructure.local_projects import LocalProjects
from opendirector.infrastructure.memory_store import MemoryCorrupt, MemoryStore, _jsonl_lines
from opendirector_api import memory as memory_api
from opendirector_api.main import create_app

pytestmark = pytest.mark.cpu


# Memory API

CONVERSATION_A = UUID('11111111-1111-1111-1111-111111111111')
CONVERSATION_B = UUID('22222222-2222-2222-2222-222222222222')
FINGERPRINT = 'sha256:' + 'a' * 64
OTHER_FINGERPRINT = 'sha256:' + 'b' * 64


def build_record(project_id, seq, *, kind='fact', status='active', text='note', conversation=CONVERSATION_A,
                 source='remember', asset_ref=None, config=FINGERPRINT, subject=None):
    return MemoryRecord(
        seq=seq,
        id=uuid4(),
        projectId=UUID(str(project_id)),
        kind=kind,
        status=status,
        scope=MemoryScope(),
        subject=subject or f'subject-{seq}',
        text=text,
        summary=text,
        evidence=(MemoryEvidence(
            turnId=uuid4(),
            conversationId=conversation,
            assetRef=asset_ref,
            configFingerprint=config,
            source=source,
        ),),
        confidence=0.5,
        source='deterministic:v1:remember',
        createdAt='2026-01-01T00:00:00Z',
        updatedAt='2026-01-01T00:00:00Z',
    )


@contextmanager
def make_api_case(tmp_path, monkeypatch):
    session = str(uuid4())
    app = create_app(LocalProjects(tmp_path))
    monkeypatch.setenv('OPENDIRECTOR_MEMORY', 'shadow')
    with TestClient(app, headers={
        'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': session,
    }) as client:
        pid = str(uuid4())
        project = f'/api/creation/projects/{pid}'
        assert client.post(project + '/commands', json={'type': 'project.create', 'projectId': pid,
            'commandId': str(uuid4()), 'payload': {'name': 'Memory API'}}).status_code == 200
        assert client.post(project + '/open').status_code == 200
        project_dir = next(tmp_path.glob('projects/*'))
        yield client, app, project, UUID(pid), project_dir, session


@pytest.fixture
def api(tmp_path, monkeypatch):
    with make_api_case(tmp_path, monkeypatch) as value:
        yield value


def test_default_off_and_missing_memory_return_empty_without_creating_directory(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_default_off_and_missing_memory_return_empty_without_creating_directory(api, monkeypatch, tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_get_degrades_to_empty_for_symlinked_memory_directory(api, tmp_path)


def check_default_off_and_missing_memory_return_empty_without_creating_directory(api, monkeypatch, tmp_path):
    client, _, project, pid, project_dir, _ = api
    monkeypatch.delenv('OPENDIRECTOR_MEMORY', raising=False)
    response = client.get(project + '/memory')
    assert response.status_code == 200
    assert response.json() == {'version': None, 'mode': 'off', 'records': [], 'stats': {}}
    assert not (project_dir / 'memory').exists()
    monkeypatch.setenv('OPENDIRECTOR_MEMORY', 'auto')
    response = client.get(project + '/memory')
    assert response.status_code == 200
    assert response.json() == {'version': None, 'mode': 'auto', 'records': [], 'stats': {}}
    assert not (project_dir / 'memory').exists()
    assert client.get(f'/api/creation/projects/{uuid4()}/memory').status_code == 404


def test_get_returns_version_records_stats_filters_and_computed_validity(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_get_returns_version_records_stats_filters_and_computed_validity(api, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_get_degraded_read_for_corrupt_tail_unknown_schema_and_damaged_state(api)


def check_get_returns_version_records_stats_filters_and_computed_validity(api, monkeypatch):
    client, _, project, pid, project_dir, _ = api
    asset_command = {'type': 'asset.writeText', 'commandId': str(uuid4()), 'projectId': str(pid),
                     'payload': {'name': 'shot.md', 'text': 'wide'}}
    assert client.post(project + '/commands', json=asset_command).json()['status'] == 'applied'
    snapshot = client.get(project).json()
    asset = snapshot['assets'][0]
    project_asset_id = UUID(asset['id'])
    current_ref = AssetRef(assetId=project_asset_id, revision=asset['revision'],
                           fingerprint=asset['fingerprint'], kind=asset['kind'])
    stale_ref = AssetRef(assetId=project_asset_id, revision=asset['revision'],
                         fingerprint='sha256:' + '0' * 64, kind=asset['kind'])
    missing_ref = AssetRef(assetId=uuid4(), revision=1, fingerprint='sha256:' + '1' * 64, kind='image')
    store = MemoryStore(project_dir)
    records = [
        build_record(pid, 1, kind='preference', text='image → Model X', subject='model.image',
                     asset_ref=current_ref),
        build_record(pid, 2, kind='fact', status='candidate', text='candidate', conversation=CONVERSATION_B),
        build_record(pid, 3, kind='fact', text='stale asset', asset_ref=stale_ref),
        build_record(pid, 4, kind='fact', text='missing asset', asset_ref=missing_ref,
                     config=OTHER_FINGERPRINT),
    ]
    store.write_state(MemoryState(seq=4, version=agent_memory.memory_version(records),
                                  configFingerprint=FINGERPRINT))
    for item in records:
        store.append_record(item)
    before = {path.relative_to(store.directory): path.read_bytes()
              for path in store.directory.rglob('*') if path.is_file() and path.name != '.lock'}
    response = client.get(project + '/memory')
    assert response.status_code == 200
    body = response.json()
    assert body['mode'] == 'shadow'
    assert body['version'] == agent_memory.memory_version(records)
    assert body['stats']['seq'] == 4
    assert body['stats']['counts'] == {
        'active': 3, 'candidate': 1, 'superseded': 0, 'suppressed': 0, 'tombstone': 0,
    }
    assert body['stats']['configFingerprint'] == FINGERPRINT
    rows = {row['text']: row for row in body['records']}
    assert rows['image → Model X']['validity'] == 'current'
    assert rows['stale asset']['validity'] == 'stale'
    assert rows['missing asset']['validity'] == 'missing'
    assert rows['missing asset']['configMismatch'] is True
    assert rows['candidate']['configMismatch'] is False
    assert [row['text'] for row in body['records']] == [
        'missing asset', 'stale asset', 'candidate', 'image → Model X',
    ]
    filtered = client.get(project + '/memory', params={'status': 'candidate'}).json()
    assert [row['text'] for row in filtered['records']] == ['candidate']
    by_kind = client.get(project + '/memory', params={'kind': 'preference'}).json()
    assert [row['text'] for row in by_kind['records']] == ['image → Model X']
    by_conversation = client.get(project + '/memory', params={'conversationId': str(CONVERSATION_B)}).json()
    assert [row['text'] for row in by_conversation['records']] == ['candidate']
    limited = client.get(project + '/memory', params={'limit': 1}).json()
    assert len(limited['records']) == 1
    after = {path.relative_to(store.directory): path.read_bytes()
             for path in store.directory.rglob('*') if path.is_file() and path.name != '.lock'}
    assert after == before
    assert not store.context_index_path.exists()
    assert not list(store.directory.glob('*.tmp')) and not list(store.directory.glob('.opendirector-*.tmp'))


def check_get_degraded_read_for_corrupt_tail_unknown_schema_and_damaged_state(api):
    client, _, project, pid, project_dir, _ = api
    store = MemoryStore(project_dir)
    store.append_record(build_record(pid, 1, kind='preference', text='active rule'))
    with store.records_path.open('a', encoding='utf-8') as stream:
        stream.write('{"v":1,"seq":2,"partial"')
    tail = client.get(project + '/memory')
    assert tail.status_code == 200
    body = tail.json()
    assert body['mode'] == 'shadow'
    assert [row['text'] for row in body['records']] == ['active rule']
    assert body['version'].startswith('sha256:')
    corrupt_bytes = store.records_path.read_bytes()
    damaged = json.loads(json.dumps(body))
    assert damaged['records'][0]['text'] == 'active rule'
    store.state_path.write_text('{broken', encoding='utf-8')
    damaged_state = client.get(project + '/memory')
    assert damaged_state.status_code == 200
    assert damaged_state.json()['records'][0]['validity'] == 'current'
    assert damaged_state.json()['stats']['configFingerprint'] is None
    store.records_path.write_text('{"v":9,"seq":1}\n', encoding='utf-8')
    unknown_bytes = store.records_path.read_bytes()
    unknown = client.get(project + '/memory')
    assert unknown.status_code == 200
    assert unknown.json() == {'version': None, 'mode': 'shadow', 'records': [], 'stats': {}}
    assert store.records_path.read_bytes() == unknown_bytes
    assert tail.status_code == 200 and corrupt_bytes != unknown_bytes


def check_get_degrades_to_empty_for_symlinked_memory_directory(api, tmp_path):
    client, _, project, _, project_dir, _ = api
    target = tmp_path / 'memory-outside'
    target.mkdir()
    (project_dir / 'memory').symlink_to(target, target_is_directory=True)
    response = client.get(project + '/memory')
    assert response.status_code == 200
    assert response.json() == {'version': None, 'mode': 'shadow', 'records': [], 'stats': {}}
    assert list(target.iterdir()) == []


def test_get_read_retries_once_on_transient_resolution_failure(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_get_read_retries_once_on_transient_resolution_failure(api, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_memory_get_reads_stale_publication_journal_without_recovery(api, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_memory_get_rejects_ambiguous_publication_journal(api, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_memory_get_remains_readable_during_publication_rename(api, monkeypatch)


def check_get_read_retries_once_on_transient_resolution_failure(api, monkeypatch):
    client, _, project, _, _, _ = api
    original = CreationProjects._navigation_basis
    calls = {'count': 0}

    def flaky(self, project_id):
        calls['count'] += 1
        if calls['count'] == 1:
            raise ProjectError('temporarily moved', 404)
        return original(self, project_id)

    monkeypatch.setattr(CreationProjects, '_navigation_basis', flaky)
    response = client.get(project + '/memory')
    assert response.status_code == 200
    assert calls['count'] == 2
    monkeypatch.setattr(CreationProjects, '_navigation_basis',
                        lambda self, project_id: (_ for _ in ()).throw(ProjectError('gone', 404)))
    missing = client.get(project + '/memory')
    assert missing.status_code == 404


def check_memory_get_reads_stale_publication_journal_without_recovery(api, monkeypatch):
    client, _, project, pid, project_dir, _ = api
    store = MemoryStore(project_dir)
    store.append_record(build_record(pid, 1, kind='preference', text='active rule'))
    original_checkpoint = CreationProjects._checkpoint

    def interrupt(self, stage):
        if stage == 'bundle_written':
            raise ProjectError('simulated publication interruption', 409, code='storage_unavailable')
        return original_checkpoint(self, stage)

    monkeypatch.setattr(CreationProjects, '_checkpoint', interrupt)
    command = {'type': 'canvas.show', 'commandId': str(uuid4()), 'projectId': str(pid), 'payload': {'item': {
        'id': str(uuid4()), 'projectId': str(pid), 'kind': 'text', 'title': 'Interrupted',
        'binding': {'role': 'empty'}}}}
    failed = client.post(project + '/commands', json=command)
    assert failed.status_code >= 400
    journal = next(pid_path for pid_path in project_dir.parent.parent.rglob(f'{pid}.json'))
    assert journal.exists()
    journal_before = journal.read_bytes()
    files_before = {path.relative_to(project_dir).as_posix(): path.read_bytes()
                    for path in project_dir.rglob('*') if path.is_file()}

    def forbidden_transaction(*args, **kwargs):
        raise AssertionError('GET must not enter local.transaction()')

    original_transaction = LocalProjects.transaction
    monkeypatch.setattr(LocalProjects, 'transaction', forbidden_transaction)
    try:
        response = client.get(project + '/memory')
    finally:
        monkeypatch.setattr(LocalProjects, 'transaction', original_transaction)
    assert response.status_code == 200, response.text
    assert response.json()['mode'] == 'shadow'
    assert [row['text'] for row in response.json()['records']] == ['active rule']
    assert journal.read_bytes() == journal_before
    files_after = {path.relative_to(project_dir).as_posix(): path.read_bytes()
                   for path in project_dir.rglob('*') if path.is_file()}
    assert files_after == files_before


def check_memory_get_rejects_ambiguous_publication_journal(api, monkeypatch):
    client, _, project, pid, project_dir, _ = api
    store = MemoryStore(project_dir)
    store.append_record(build_record(pid, 1, kind='preference', text='active rule'))
    original_checkpoint = CreationProjects._checkpoint

    def interrupt(self, stage):
        if stage == 'bundle_written':
            raise ProjectError('simulated publication interruption', 409, code='storage_unavailable')
        return original_checkpoint(self, stage)

    monkeypatch.setattr(CreationProjects, '_checkpoint', interrupt)
    command_id = uuid4()
    command = {'type': 'canvas.show', 'commandId': str(command_id), 'projectId': str(pid), 'payload': {'item': {
        'id': str(uuid4()), 'projectId': str(pid), 'kind': 'text', 'title': 'Ambiguous',
        'binding': {'role': 'empty'}}}}
    failed = client.post(project + '/commands', json=command)
    assert failed.status_code >= 400
    duplicate = project_dir.parent / f'.opendirector-creation-{pid.hex}-{command_id.hex}'
    shutil.copytree(project_dir, duplicate)
    response = client.get(project + '/memory')
    assert response.status_code == 409
    assert response.json()['code'] == 'storage_unavailable'


def check_memory_get_remains_readable_during_publication_rename(api, monkeypatch):
    client, _, project, pid, project_dir, _ = api
    store = MemoryStore(project_dir)
    store.append_record(build_record(pid, 1, kind='preference', text='active rule'))
    journaled, resume = threading_event_pair()
    original = CreationProjects._checkpoint

    def pause(self, stage):
        if stage == 'bundle_written':
            journaled.set()
            assert resume.wait(10)
        return original(self, stage)

    monkeypatch.setattr(CreationProjects, '_checkpoint', pause)
    command = {'type': 'canvas.show', 'commandId': str(uuid4()), 'projectId': str(pid), 'payload': {'item': {
        'id': str(uuid4()), 'projectId': str(pid), 'kind': 'text', 'title': 'Writing',
        'binding': {'role': 'empty'}}}}
    with ThreadPoolExecutor() as pool:
        publication = pool.submit(client.post, project + '/commands', json=command)
        try:
            assert journaled.wait(5)
            response = client.get(project + '/memory')
            assert response.status_code == 200, response.text
            assert [row['text'] for row in response.json()['records']] == ['active rule']
            concurrent = client.put(project + '/assistant/draft', json={'draft': 'Concurrent edit'})
            assert concurrent.status_code == 200 and concurrent.json()['draft'] == 'Concurrent edit'
        finally:
            resume.set()
        assert publication.result(timeout=5).json()['status'] == 'applied'
    assert client.get(project + '/memory').status_code == 200
    assert client.put(project + '/assistant/draft', json={'draft': 'After publication'}).status_code == 200


def threading_event_pair():
    from threading import Event
    return Event(), Event()


def test_delete_and_suppress_are_leased_and_idempotent(api):
    client, _, project, pid, project_dir, session = api
    store = MemoryStore(project_dir)
    first = build_record(pid, 1, kind='preference', text='first')
    second = build_record(pid, 2, kind='fact', text='second')
    store.append_record(first)
    store.append_record(second)
    url = project + f'/memory/{first.id}'
    missing_header = client.request('DELETE', url, headers={'X-OpenDirector-Session': ''})
    assert missing_header.status_code == 422
    wrong_session = client.delete(url, headers={'X-OpenDirector-Session': str(uuid4())})
    assert wrong_session.status_code == 409
    assert wrong_session.json()['code'] == 'session_expired'
    tombstone = client.delete(url)
    assert tombstone.status_code == 200, tombstone.text
    body = tombstone.json()
    assert body['id'] == str(first.id) and body['status'] == 'tombstone'
    assert body['idempotent'] is False and body['record']['status'] == 'tombstone'
    bytes_after_first = store.records_path.read_bytes()
    repeated = client.delete(url)
    assert repeated.status_code == 200
    assert repeated.json()['idempotent'] is True
    assert repeated.json()['status'] == 'tombstone'
    assert repeated.json()['version'] == body['version']
    assert store.records_path.read_bytes() == bytes_after_first
    suppress_url = project + f'/memory/{second.id}/suppress'
    suppressed = client.post(suppress_url)
    assert suppressed.status_code == 200
    assert suppressed.json()['status'] == 'suppressed' and suppressed.json()['idempotent'] is False
    bytes_after_suppress = store.records_path.read_bytes()
    suppressed_again = client.post(suppress_url)
    assert suppressed_again.json()['idempotent'] is True
    assert suppressed_again.json()['version'] == suppressed.json()['version']
    assert store.records_path.read_bytes() == bytes_after_suppress
    listed = client.get(project + '/memory').json()
    statuses = {row['id']: row['status'] for row in listed['records']}
    assert statuses == {str(first.id): 'tombstone', str(second.id): 'suppressed'}
    assert {row['evidence'][0]['conversationId'] for row in listed['records']} == {str(CONVERSATION_A)}
    unknown = client.delete(project + f'/memory/{uuid4()}')
    assert unknown.status_code == 404
    assert unknown.json()['code'] == 'missing_object'
    other_pid = str(uuid4())
    other_project = f'/api/creation/projects/{other_pid}'
    assert client.post(other_project + '/commands', json={'type': 'project.create', 'projectId': other_pid,
        'commandId': str(uuid4()), 'payload': {'name': 'Other'}}).status_code == 200
    assert client.post(other_project + '/open').status_code == 200
    assert client.delete(other_project + f'/memory/{first.id}').status_code == 404
    assert client.get(project + '/memory').status_code == 200


def test_transition_rejects_symlinked_memory_directory(api, tmp_path):
    client, _, project, _, project_dir, _ = api
    target = tmp_path / 'memory-transition-outside'
    target.mkdir()
    try:
        (project_dir / 'memory').symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip('the platform does not create symbolic links for this user')
    response = client.delete(project + f'/memory/{uuid4()}')
    assert response.status_code == 409
    assert list(target.iterdir()) == []


def test_transition_waits_for_memory_lock_without_holding_catalog_lock(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_transition_waits_for_memory_lock_without_holding_catalog_lock(api)
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_transition_does_not_recreate_a_trashed_project(api, monkeypatch)


def check_transition_waits_for_memory_lock_without_holding_catalog_lock(api):
    client, _, project, pid, project_dir, _ = api
    store = MemoryStore(project_dir)
    record = build_record(pid, 1, kind='fact', text='pending delete')
    store.append_record(record)
    store.lock.acquire(timeout=0)
    pool = ThreadPoolExecutor()
    try:
        pending = pool.submit(client.delete, project + f'/memory/{record.id}')
        time.sleep(0.2)
        started = time.monotonic()
        draft = client.put(project + '/assistant/draft', json={'draft': 'Concurrent edit'})
        elapsed = time.monotonic() - started
        assert draft.status_code == 200, draft.text
        assert elapsed < 5
        assert not pending.done()
    finally:
        store.lock.release()
    result = pending.result(timeout=10)
    pool.shutdown()
    assert result.status_code == 200, result.text
    assert result.json()['status'] == 'tombstone'


def check_transition_does_not_recreate_a_trashed_project(api, monkeypatch):
    client, _, project, pid, project_dir, session = api
    store = MemoryStore(project_dir)
    record = build_record(pid, 1, kind='fact', text='pending delete')
    store.append_record(record)
    monkeypatch.setattr(recycle, 'recyclable', lambda path: False)
    monkeypatch.setattr(recycle, 'remove', lambda path, *, recoverable: shutil.rmtree(path))
    store.lock.acquire(timeout=0)
    pool = ThreadPoolExecutor()
    try:
        pending = pool.submit(client.delete, project + f'/memory/{record.id}')
        time.sleep(0.2)
        assert not pending.done()
        assert client.delete('/api/creation/sessions/' + session).status_code == 200
        revision = client.get(project).json()['project']['revision']
        trashed = client.post(project + '/commands', json={
            'type': 'project.trash',
            'commandId': str(uuid4()),
            'projectId': str(pid),
            'payload': {},
            'expectedVersions': [{'objectType': 'project', 'id': str(pid), 'revision': revision}],
        })
        assert trashed.status_code == 200, trashed.text
        assert trashed.json()['status'] != 'rejected', trashed.text
        assert not project_dir.exists()
    finally:
        store.lock.release()
    result = pending.result(timeout=10)
    pool.shutdown()
    assert result.status_code in {404, 409}
    time.sleep(0.2)
    assert not project_dir.exists()


@pytest.mark.parametrize('action', ['delete', 'suppress'])
def test_transition_lock_race_with_retired_directory_does_not_recreate_memory(
    tmp_path_factory, action,
):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_transition_lock_race_with_retired_directory(api, monkeypatch, tmp_path, action)


def check_transition_lock_race_with_retired_directory(api, monkeypatch, tmp_path, action):
    client, app, project, pid, project_dir, session = api
    store = MemoryStore(project_dir)
    record = build_record(pid, 1, kind='fact', text='pending transition')
    store.append_record(record)
    records_before = store.records_path.read_bytes()
    state_before = store.state_path.read_bytes() if store.state_path.exists() else None
    archive = tmp_path / 'archived-project'
    monkeypatch.setattr(recycle, 'remove', lambda path, *, recoverable: path.rename(archive))
    lock_path = store.lock_path
    entered = threading.Event()
    resume = threading.Event()
    after_lock = threading.Event()
    paused_before_final = threading.Event()
    allow_final = threading.Event()
    trash_done = threading.Event()
    transition_thread = {}
    original_acquire = FileLock.acquire

    def acquire(self, *args, **kwargs):
        if str(self.lock_file) == str(lock_path) and not entered.is_set():
            transition_thread['thread'] = threading.current_thread()
            entered.set()
            assert resume.wait(5)
            result = original_acquire(self, *args, **kwargs)
            after_lock.set()
            return result
        return original_acquire(self, *args, **kwargs)

    monkeypatch.setattr(FileLock, 'acquire', acquire)
    original_transaction = LocalProjects.transaction

    def controlled_transaction(self):
        if (
            transition_thread.get('thread') is threading.current_thread()
            and after_lock.is_set()
            and not allow_final.is_set()
        ):
            paused_before_final.set()
            assert allow_final.wait(5)
        return original_transaction(self)

    monkeypatch.setattr(LocalProjects, 'transaction', controlled_transaction)
    pool = ThreadPoolExecutor()
    trash_result = {}
    try:
        if action == 'delete':
            pending = pool.submit(client.delete, project + f'/memory/{record.id}')
        else:
            pending = pool.submit(client.post, project + f'/memory/{record.id}/suppress')
        assert entered.wait(5)
        with TestClient(app, headers={
            'X-OpenDirector-Request': '1',
            'X-OpenDirector-Session': session,
        }) as second:
            def retire():
                try:
                    released = second.delete('/api/creation/sessions/' + session)
                    trash_result['released'] = released
                    revision = second.get(project).json()['project']['revision']
                    header = {
                        'X-OpenDirector-Request': '1',
                        'X-OpenDirector-Session': session,
                    }
                    trash_result['response'] = second.post(project + '/commands', headers=header, json={
                        'type': 'project.trash',
                        'commandId': str(uuid4()),
                        'projectId': str(pid),
                        'payload': {},
                        'expectedVersions': [{
                            'objectType': 'project',
                            'id': str(pid),
                            'revision': revision,
                        }],
                    })
                except Exception as error:
                    trash_result['error'] = error
                finally:
                    trash_done.set()

            pool.submit(retire)
            time.sleep(0.2)
            resume.set()
            assert paused_before_final.wait(5)
            assert trash_done.wait(5)
            assert 'error' not in trash_result, trash_result
            assert trash_result['released'].status_code == 200, trash_result['released'].text
            trashed = trash_result['response']
            assert trashed.status_code == 200, trashed.text
            assert trashed.json()['status'] != 'rejected', trashed.text
            allow_final.set()
            result = pending.result(timeout=10)
    finally:
        resume.set()
        allow_final.set()
        pool.shutdown()
    assert result.status_code in {404, 409}
    assert not project_dir.exists()
    assert archive.is_dir()
    archived_store = MemoryStore(archive)
    assert archived_store.records_path.read_bytes() == records_before
    if state_before is not None:
        assert archived_store.state_path.read_bytes() == state_before


def test_confirm_guard_prevents_retired_directory_recreation(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_confirm_guard_prevents_retired_directory_recreation(api, monkeypatch, tmp_path)


def check_confirm_guard_prevents_retired_directory_recreation(api, monkeypatch, tmp_path):
    client, app, project, pid, project_dir, session = api
    original_lease = LocalProjects.lease_db_write
    holder = {'thread': None}
    holder_lock = threading.Lock()
    retire_blocked = threading.Event()
    retire_observed = threading.Event()

    @contextmanager
    def observed_lease(self, *, timeout=20.0):
        with holder_lock:
            contended = holder['thread'] is not None and holder['thread'] != threading.get_ident()
        if contended:
            retire_blocked.set()
            retire_observed.set()
        with original_lease(self, timeout=20.0) as db:
            with holder_lock:
                previous = holder['thread']
                holder['thread'] = threading.get_ident()
            try:
                yield db
            finally:
                with holder_lock:
                    holder['thread'] = previous

    monkeypatch.setattr(LocalProjects, 'lease_db_write', observed_lease)
    command = {'type': 'asset.writeText', 'commandId': str(uuid4()), 'projectId': str(pid),
               'payload': {'name': 'shot.md', 'text': 'wide'}}
    assert client.post(project + '/commands', json=command).json()['status'] == 'applied'
    asset = client.get(project).json()['assets'][0]
    ref = AssetRef(assetId=UUID(asset['id']), revision=asset['revision'],
                   fingerprint=asset['fingerprint'], kind=asset['kind'])
    store = MemoryStore(project_dir)
    observation_id = _api_observation(store, pid, CONVERSATION_A, ref, summary='confirm race')
    archive = tmp_path / 'archived-confirm-project'
    monkeypatch.setattr(recycle, 'remove', lambda path, *, recoverable: path.rename(archive))
    paused = threading.Event()
    allow_write = threading.Event()
    original_append = MemoryStore.append_record
    original_replace = MemoryStore.replace_records

    def pause_write():
        if not paused.is_set():
            paused.set()
            assert allow_write.wait(10)

    def paused_append(self, record):
        pause_write()
        return original_append(self, record)

    def paused_replace(self, versions):
        pause_write()
        return original_replace(self, versions)

    monkeypatch.setattr(MemoryStore, 'append_record', paused_append)
    monkeypatch.setattr(MemoryStore, 'replace_records', paused_replace)
    pool = ThreadPoolExecutor()
    trash_done = threading.Event()
    trash_result = {}
    try:
        pending = pool.submit(
            client.post,
            project + f'/memory/observations/{observation_id}/confirm',
            params={'conversationId': str(CONVERSATION_A)},
        )
        assert paused.wait(5)

        def retire():
            try:
                with TestClient(app, headers={
                    'X-OpenDirector-Request': '1',
                    'X-OpenDirector-Session': session,
                }) as second:
                    trash_result['released'] = second.delete('/api/creation/sessions/' + session)
                    revision = second.get(project).json()['project']['revision']
                    trash_result['response'] = second.post(project + '/commands', json={
                        'type': 'project.trash',
                        'commandId': str(uuid4()),
                        'projectId': str(pid),
                        'payload': {},
                        'expectedVersions': [{
                            'objectType': 'project',
                            'id': str(pid),
                            'revision': revision,
                        }],
                    })
            except Exception as error:
                trash_result['error'] = error
            finally:
                trash_done.set()
                retire_observed.set()

        pool.submit(retire)
        assert retire_observed.wait(5)
        assert retire_blocked.is_set()
        assert not trash_done.is_set()
        allow_write.set()
        result = pending.result(timeout=10)
        assert trash_done.wait(10)
        assert 'error' not in trash_result, trash_result
        assert trash_result['released'].status_code == 200, trash_result['released'].text
        trashed = trash_result['response']
        assert trashed.status_code == 200, trashed.text
        assert trashed.json()['status'] != 'rejected', trashed.text
        assert result.status_code == 200, result.text
        assert not project_dir.exists()
        assert archive.is_dir()
        assert len(MemoryStore(archive).read_versions()[0]) == 1
    finally:
        allow_write.set()
        pool.shutdown()


def test_records_do_not_leak_between_projects(api):
    client, _, project, pid, project_dir, _ = api
    store = MemoryStore(project_dir)
    store.append_record(build_record(pid, 1, kind='preference', text='project one rule'))
    other_pid = str(uuid4())
    other_project = f'/api/creation/projects/{other_pid}'
    assert client.post(other_project + '/commands', json={'type': 'project.create', 'projectId': other_pid,
        'commandId': str(uuid4()), 'payload': {'name': 'Second'}}).status_code == 200
    assert client.post(other_project + '/open').status_code == 200
    assert client.get(other_project + '/memory').json() == {
        'version': None, 'mode': 'shadow', 'records': [], 'stats': {},
    }
    assert [row['text'] for row in client.get(project + '/memory').json()['records']] == ['project one rule']


def test_off_mode_delete_and_suppress_do_not_touch_sidecar(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_off_mode_delete_and_suppress_do_not_touch_sidecar(api, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            check_off_mode_hides_existing_memory_without_reading_or_writing(api, monkeypatch)


def check_off_mode_delete_and_suppress_do_not_touch_sidecar(api, monkeypatch):
    client, _, project, pid, project_dir, _ = api
    store = MemoryStore(project_dir)
    first = build_record(pid, 1, kind='preference', text='first')
    second = build_record(pid, 2, kind='fact', text='second')
    store.append_record(first)
    store.append_record(second)
    monkeypatch.delenv('OPENDIRECTOR_MEMORY', raising=False)
    before = {path.relative_to(project_dir).as_posix(): path.read_bytes()
              for path in project_dir.rglob('*') if path.is_file()}

    def forbidden(*args, **kwargs):
        raise AssertionError('off mode must not construct a memory store')

    monkeypatch.setattr(memory_api, 'MemoryStore', forbidden)
    tombstone = client.delete(project + f'/memory/{first.id}')
    assert tombstone.status_code == 200, tombstone.text
    assert tombstone.json() == {
        'id': str(first.id), 'status': 'tombstone', 'idempotent': True, 'version': None, 'record': None,
    }
    suppressed = client.post(project + f'/memory/{second.id}/suppress')
    assert suppressed.status_code == 200, suppressed.text
    assert suppressed.json() == {
        'id': str(second.id), 'status': 'suppressed', 'idempotent': True, 'version': None, 'record': None,
    }
    after = {path.relative_to(project_dir).as_posix(): path.read_bytes()
             for path in project_dir.rglob('*') if path.is_file()}
    assert after == before
    assert not (store.directory / '.lock').exists()


def check_off_mode_hides_existing_memory_without_reading_or_writing(api, monkeypatch):
    client, _, project, pid, project_dir, _ = api
    store = MemoryStore(project_dir)
    store.append_record(build_record(pid, 1, kind='preference', text='kept'))
    monkeypatch.delenv('OPENDIRECTOR_MEMORY', raising=False)
    before = store.records_path.read_bytes()
    response = client.get(project + '/memory')
    assert response.json() == {'version': None, 'mode': 'off', 'records': [], 'stats': {}}
    assert store.records_path.read_bytes() == before


def _api_observation(store, pid, conversation, ref, *, summary, config=FINGERPRINT):
    turn_id = uuid4()
    recorded = agent_memory.record_observation(
        store,
        project_id=pid,
        conversation_id=conversation,
        turn_id=turn_id,
        observation=ObservationRecordInput(
            assetRef=ref,
            purpose='composition',
            structured={'summary': summary},
            confidence=0.8,
            method='vision-model',
        ),
        asset_name='shot.md',
        config_fingerprint=config,
    )
    entries, _ = store.read_journal(conversation)
    seq = max((item.seq for item in entries), default=0) + 1
    store.append_journal_entry(conversation, MemoryJournalEntry(
        id=uuid4(), seq=seq, at='2026-01-01T00:00:00Z',
        conversationId=conversation, turnId=turn_id, status='complete',
    ))
    return recorded['observationId']


def test_confirm_observation_requires_browser_confirmation_and_is_idempotent(api):
    client, _, project, pid, project_dir, _ = api
    command = {'type': 'asset.writeText', 'commandId': str(uuid4()), 'projectId': str(pid),
               'payload': {'name': 'shot.md', 'text': 'wide'}}
    assert client.post(project + '/commands', json=command).json()['status'] == 'applied'
    asset = client.get(project).json()['assets'][0]
    ref = AssetRef(assetId=UUID(asset['id']), revision=asset['revision'],
                   fingerprint=asset['fingerprint'], kind=asset['kind'])
    store = MemoryStore(project_dir)
    observation_id = _api_observation(
        store, pid, CONVERSATION_A, ref, summary='green frame',
    )
    url = project + f'/memory/observations/{observation_id}/confirm'
    params = {'conversationId': str(CONVERSATION_A)}
    assert client.get(project + '/memory').json()['records'] == []
    missing_header = client.request('POST', url, params=params,
                                    headers={'X-OpenDirector-Session': ''})
    assert missing_header.status_code == 422
    wrong_session = client.post(url, params=params,
                                headers={'X-OpenDirector-Session': str(uuid4())})
    assert wrong_session.status_code == 409
    assert wrong_session.json()['code'] == 'session_expired'
    cli_session = str(uuid4())
    opened = client.post(project + '/open', headers={
        'X-OpenDirector-Session': cli_session,
        'X-OpenDirector-Client-Kind': 'cli',
    })
    assert opened.status_code == 200
    cli_denied = client.post(url, params=params,
                             headers={'X-OpenDirector-Session': cli_session})
    assert cli_denied.status_code == 409
    assert cli_denied.json()['code'] == 'session_expired'
    assert store.read_versions()[0] == []
    confirmed = client.post(url, params=params)
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body['status'] == 'confirmed' and body['confirmed'] is True
    assert body['idempotent'] is False and body['recordStatus'] == 'active'
    assert body['source'] == 'deterministic:v1:observation-confirm'
    assert body['observationId'] == observation_id
    assert body['record']['evidence'][0]['observationId'] == observation_id
    assert body['record']['evidence'][1]['source'] == 'observation-confirm'
    assert body['record']['evidence'][1]['observationId'] == observation_id
    versions, corrupt = store.read_versions()
    assert not corrupt and len(versions) == 1
    assert versions[0].status == 'active' and versions[0].kind == 'observation'
    events = [json.loads(line) for line in store.events_path.read_text(encoding='utf-8').splitlines()]
    assert [item['type'] for item in events] == ['observation', 'confirm']
    raw_before = store.records_path.read_bytes()
    replay = client.post(url, params=params)
    assert replay.status_code == 200, replay.text
    replayed = replay.json()
    assert replayed['idempotent'] is True
    assert replayed['recordId'] == body['recordId']
    assert replayed['version'] == body['version']
    assert store.records_path.read_bytes() == raw_before
    events = [json.loads(line) for line in store.events_path.read_text(encoding='utf-8').splitlines()]
    assert [item['type'] for item in events] == ['observation', 'confirm']
    listed = client.get(project + '/memory').json()['records']
    assert [item['id'] for item in listed] == [body['recordId']]
    unknown = client.post(project + f'/memory/observations/{uuid4()}/confirm', params=params)
    assert unknown.status_code == 409
    assert unknown.json()['code'] == 'observation_unknown'

    second_id = _api_observation(
        store, pid, CONVERSATION_A, ref, summary='green frame',
    )
    second_url = project + f'/memory/observations/{second_id}/confirm'
    second = client.post(second_url, params=params)
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body['idempotent'] is False
    assert second_body['observationId'] == second_id
    assert second_body['recordId'] == body['recordId']
    latest = fold(store.read_versions()[0]).records[body['recordId']]
    assert {str(item.observationId) for item in latest.evidence} == {observation_id, second_id}
    assert len(store.read_versions()[0]) == 2

    wrong_config_id = _api_observation(
        store, pid, CONVERSATION_A, ref, summary='other config', config=OTHER_FINGERPRINT,
    )
    wrong_config = client.post(
        project + f'/memory/observations/{wrong_config_id}/confirm', params=params,
    )
    assert wrong_config.status_code == 409
    assert wrong_config.json()['code'] == 'observation_stale'
    stale_id = _api_observation(
        store, pid, CONVERSATION_A, ref, summary='stale frame',
    )
    delete_payload = {'assetIds': [asset['id']], 'clearHistory': True}
    preview = client.post(project + '/asset-delete-preview', json=delete_payload).json()
    assert preview['canDelete']
    deleted = client.post(project + '/commands', json={
        'type': 'asset.delete', 'commandId': str(uuid4()), 'projectId': str(pid),
        'payload': {**delete_payload, 'clearHistory': preview['clearsAllUndoRedo']},
        'expectedVersions': [{'objectType': 'asset', 'id': asset['id'], 'revision': asset['revision']}],
        'expectedPreview': preview['fingerprint'],
    })
    assert deleted.status_code == 200 and deleted.json()['status'] == 'applied'
    stale = client.post(project + f'/memory/observations/{stale_id}/confirm', params=params)
    assert stale.status_code == 409 and stale.json()['code'] == 'observation_stale'
    record_url = project + f"/memory/{body['recordId']}/suppress"
    assert client.post(record_url).status_code == 200
    suppressed = client.post(url, params=params)
    assert suppressed.status_code == 409 and suppressed.json()['code'] == 'observation_suppressed'
    assert fold(store.read_versions()[0]).records[body['recordId']].status == 'suppressed'


def test_off_mode_confirm_does_not_touch_sidecar(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    with pytest.MonkeyPatch.context() as monkeypatch:
        with make_api_case(tmp_path, monkeypatch) as api:
            client, _, project, _, project_dir, _ = api
            monkeypatch.delenv('OPENDIRECTOR_MEMORY', raising=False)
            before = {path.relative_to(project_dir).as_posix(): path.read_bytes()
                      for path in project_dir.rglob('*') if path.is_file()}
            original = memory_api.MemoryStore

            def forbidden(*args, **kwargs):
                raise AssertionError('off mode must not construct a memory store')

            memory_api.MemoryStore = forbidden
            try:
                response = client.post(
                    project + f'/memory/observations/{uuid4()}/confirm',
                    params={'conversationId': str(CONVERSATION_A)},
                )
            finally:
                memory_api.MemoryStore = original
            assert response.status_code == 200, response.text
            assert response.json() == {
                'status': 'confirmed', 'confirmed': False, 'idempotent': True, 'mode': 'off',
                'observationId': response.json()['observationId'], 'recordId': None,
                'recordStatus': None, 'source': None, 'version': None, 'record': None,
            }
            after = {path.relative_to(project_dir).as_posix(): path.read_bytes()
                     for path in project_dir.rglob('*') if path.is_file()}
            assert after == before
            assert not (project_dir / 'memory').exists()


# Memory store

def record(seq, record_uuid, status='active', kind='fact', text='note'):
    return MemoryRecord(
        seq=seq,
        id=record_uuid,
        projectId=UUID('11111111-1111-1111-1111-111111111111'),
        kind=kind,
        status=status,
        scope=MemoryScope(),
        subject=f'subject-{record_uuid}',
        text=text,
        summary=text,
        evidence=(MemoryEvidence(
            turnId=UUID('22222222-2222-2222-2222-222222222222'),
            conversationId=UUID('33333333-3333-3333-3333-333333333333'),
            configFingerprint='sha256:' + 'a' * 64,
            source='remember',
        ),),
        confidence=0.5,
        source='deterministic:v1:remember',
        createdAt='2026-01-01T00:00:00Z',
        updatedAt='2026-01-01T00:00:00Z',
    )


def journal_entry(seq, conversation_id):
    return MemoryJournalEntry(
        id=uuid4(),
        seq=seq,
        at='2026-01-01T00:00:00Z',
        conversationId=conversation_id,
        turnId=uuid4(),
        status='complete',
    )


def test_reads_never_create_memory_directory(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    assert not store.exists()
    assert store.read_versions() == ([], False)
    assert store.read_state() is None
    assert store.read_journal(uuid4()) == ([], False)
    assert not (root / 'memory').exists()


def test_append_record_versions_fold_and_reject_corrupt_lines(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    check_append_record_versions_fold_and_reject_corrupt_lines(tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    check_unknown_record_schema_and_mid_file_corruption_raise(tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    check_corrupt_record_fields_mid_file_raise_and_corrupt_tail_is_ignored(tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    check_text_parser_differential_preserves_corrupt_tail_and_valid_prefix(tmp_path)


def check_append_record_versions_fold_and_reject_corrupt_lines(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    identity = UUID('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')
    first = record(1, identity, text='first')
    second = record(2, identity, status='superseded', text='first')
    store.append_record(first)
    store.append_record(second)
    versions = store.read_versions()[0]
    assert [item.seq for item in versions] == [1, 2]
    folded = fold(versions)
    assert folded.seq == 2
    assert folded.records[str(identity)].status == 'superseded'
    with store.records_path.open('a', encoding='utf-8') as stream:
        stream.write('{"v":1,"seq":3')
    versions, corrupt_tail = store.read_versions()
    assert corrupt_tail is True
    assert [item.seq for item in versions] == [1, 2]
    store.replace_records([first])
    assert store.read_versions() == ([first], False)
    with store.records_path.open('a', encoding='utf-8') as stream:
        stream.write('\n{"v":2,"seq":9}\n{}\n')
    with pytest.raises(MemoryCorrupt):
        store.read_versions()


def check_unknown_record_schema_and_mid_file_corruption_raise(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    store.ensure()
    store.records_path.write_text('{"v":2,"seq":1}\n', encoding='utf-8')
    with pytest.raises(MemoryCorrupt):
        store.read_versions()
    store.records_path.write_text('not-json\n{"v":1}\n', encoding='utf-8')
    with pytest.raises(MemoryCorrupt):
        store.read_versions()


def check_corrupt_record_fields_mid_file_raise_and_corrupt_tail_is_ignored(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    store.ensure()
    good = record(1, UUID('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'))
    bad = good.model_dump(mode='json')
    bad['seq'] = 0
    good_json = json.dumps(good.model_dump(mode='json'))
    bad_json = json.dumps(bad)
    store.records_path.write_text(f'{good_json}\n{bad_json}\n{good_json}\n', encoding='utf-8')
    with pytest.raises(MemoryCorrupt, match='invalid record'):
        store.read_versions()
    store.records_path.write_text(f'{good_json}\n{bad_json}\n', encoding='utf-8')
    versions, corrupt_tail = store.read_versions()
    assert versions == [good]
    assert corrupt_tail is True


def test_invalid_utf8_tail_is_rejected_fail_closed(tmp_path):
    from opendirector.agent.memory import prepare_memory_context

    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    store.ensure()
    good = record(1, UUID('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'))
    good_bytes = (json.dumps(good.model_dump(mode='json')) + '\n').encode('utf-8')
    store.records_path.write_bytes(good_bytes + b'{"v":1,\xff}\n')
    with pytest.raises(UnicodeDecodeError):
        store.read_versions()
    context = prepare_memory_context(store, 'auto')
    assert context.prefix == ''
    assert context.stats == {}
    store.records_path.write_bytes(good_bytes + b'\xff')
    with pytest.raises(UnicodeDecodeError):
        MemoryStore(root).read_versions()


def check_text_parser_differential_preserves_corrupt_tail_and_valid_prefix(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    store.ensure()
    first = record(1, UUID('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'), text='one')
    second = record(2, UUID('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'), text='two')
    valid = [json.dumps(item.model_dump(mode='json'), ensure_ascii=False) for item in (first, second)]
    fixture = '\n'.join(valid + ['{"v":1,"seq":3']).encode('utf-8')
    store.records_path.write_bytes(fixture)
    versions, corrupt_tail = store.read_versions()
    reference = [MemoryRecord.model_validate(json.loads(line)) for line in fixture.decode('utf-8').splitlines()[:-1]]
    assert versions == reference == [first, second]
    assert corrupt_tail is True


def test_compaction_keeps_latest_versions_and_tombstones(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    first_id, second_id = uuid4(), uuid4()
    versions = [
        record(1, first_id, text='one'),
        record(2, first_id, status='superseded', text='one'),
        record(3, first_id, status='tombstone', text='one'),
        record(4, second_id, status='candidate', text='two'),
        record(5, second_id, status='active', text='two'),
        record(6, second_id, status='suppressed', text='two'),
        record(7, second_id, status='suppressed', text='two'),
    ]
    store.replace_records(versions)
    kept = store.compact_records(versions, fold(versions).records)
    assert [(item.id, item.seq, item.status) for item in kept] == [
        (first_id, 3, 'tombstone'),
        (second_id, 6, 'suppressed'),
        (second_id, 7, 'suppressed'),
    ]
    assert store.read_versions()[0] == kept


def test_append_jsonl_atomic_write_and_link_rejection(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    path = root / 'items.jsonl'
    store = MemoryStore(root)
    store.ensure()
    store.records_path.write_text('', encoding='utf-8')
    from opendirector.infrastructure.local_projects import append_jsonl, write_jsonl
    append_jsonl(path, {'text': '中文', 'n': 1})
    append_jsonl(path, {'text': 'two', 'n': 2})
    assert [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] == [
        {'text': '中文', 'n': 1}, {'text': 'two', 'n': 2},
    ]
    write_jsonl(path, [{'n': 3}])
    assert path.read_text(encoding='utf-8') == '{"n": 3}\n'
    assert list(root.glob('.opendirector-*.tmp')) == []
    target = root / 'target.jsonl'
    target.write_text('{}\n', encoding='utf-8')
    link = root / 'link.jsonl'
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip('the platform does not create symbolic links for this user')
    with pytest.raises(ProjectError):
        append_jsonl(link, {'n': 1})
    with pytest.raises(ProjectError):
        write_jsonl(link, [{'n': 1}])
    assert target.read_text(encoding='utf-8') == '{}\n'


def test_store_rejects_symlinked_memory_files_and_directory(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    outside = tmp_path / 'outside.jsonl'
    outside.write_text('', encoding='utf-8')
    memory = root / 'memory'
    memory.mkdir()
    store = MemoryStore(root)
    store.ensure()
    link = memory / 'records.jsonl'
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip('the platform does not create symbolic links for this user')
    with pytest.raises(ProjectError):
        store.read_versions()
    with pytest.raises(ProjectError):
        store.append_record(record(1, uuid4()))
    linked_root = tmp_path / 'linked-project'
    linked_root.mkdir()
    try:
        (linked_root / 'memory').symlink_to(tmp_path / 'outside-memory', target_is_directory=True)
    except OSError:
        pytest.skip('the platform does not create symbolic links for this user')
    with pytest.raises(ProjectError):
        MemoryStore(linked_root)


def test_append_journal_entry_compacts_by_count_and_bytes(tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        check_append_journal_entry_compacts_by_count_and_bytes(tmp_path, monkeypatch)
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        check_jsonl_records_preserve_unicode_line_separators_across_reopen(tmp_path, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    check_append_journal_entry_rewrites_a_corrupt_tail(tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    check_append_jsonl_family_preserves_a_line_without_trailing_newline(tmp_path)


def check_append_journal_entry_compacts_by_count_and_bytes(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    conversation_id = uuid4()
    monkeypatch.setattr(memory_store_module, 'JOURNAL_MAX_ENTRIES', 3)
    monkeypatch.setattr(memory_store_module, 'JOURNAL_MAX_BYTES', 100000)
    for seq in range(1, 6):
        store.append_journal_entry(conversation_id, journal_entry(seq, conversation_id))
    entries, corrupt = store.read_journal(conversation_id)
    assert not corrupt
    assert [item.seq for item in entries] == [3, 4, 5]
    monkeypatch.setattr(memory_store_module, 'JOURNAL_MAX_ENTRIES', 100)
    monkeypatch.setattr(memory_store_module, 'JOURNAL_MAX_BYTES', 1)
    store.append_journal_entry(conversation_id, journal_entry(6, conversation_id))
    entries, corrupt = store.read_journal(conversation_id)
    assert not corrupt
    assert [item.seq for item in entries] == [6]
    assert list(store.journal_directory.glob('.opendirector-*.tmp')) == []
    assert store.delete_journal(conversation_id) is True
    assert store.delete_journal(conversation_id) is False


def test_read_state_rejects_unknown_or_damaged_state(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    store.ensure()
    store.state_path.write_text('{"v":2,"seq":1}', encoding='utf-8')
    assert store.read_state() is None
    store.state_path.write_text('{broken', encoding='utf-8')
    assert store.read_state() is None
    state = MemoryState(seq=2, version='sha256:' + 'b' * 64, counts=MemoryCounts(active=1))
    store.write_state(state)
    assert store.read_state() == state
    assert list(store.directory.glob('.opendirector-*.tmp')) == []


def test_events_trim_to_bounded_tail(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    store.ensure()
    monkeypatch.setattr(memory_store_module, 'EVENTS_MAX_BYTES', 200)
    monkeypatch.setattr(memory_store_module, 'EVENTS_KEEP_ENTRIES', 3)
    for index in range(6):
        store.append_event({'type': 'event', 'n': index, 'payload': 'x' * 40})
    lines = [json.loads(line) for line in store.events_path.read_text(encoding='utf-8').splitlines()]
    assert 1 <= len(lines) <= 3
    assert lines[-1]['n'] == 5
    assert store.events_path.stat().st_size <= 200


def check_jsonl_records_preserve_unicode_line_separators_across_reopen(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    text = 'first second third第四'
    identity = UUID('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')
    store.append_record(record(1, identity, text=text))
    conversation_id = uuid4()
    monkeypatch.setattr(memory_store_module, 'JOURNAL_MAX_ENTRIES', 1)
    store.append_journal_entry(conversation_id, journal_entry(1, conversation_id))
    entry = journal_entry(2, conversation_id).model_copy(update={'preferences': {'note': text}})
    store.append_journal_entry(conversation_id, entry)
    monkeypatch.setattr(memory_store_module, 'EVENTS_MAX_BYTES', 180)
    monkeypatch.setattr(memory_store_module, 'EVENTS_KEEP_ENTRIES', 2)
    for index in range(4):
        store.append_event({'type': 'event', 'n': index, 'text': text})
    reopened = MemoryStore(root)
    versions, corrupt = reopened.read_versions()
    assert not corrupt and len(versions) == 1 and versions[0].text == text
    entries, journal_corrupt = reopened.read_journal(conversation_id)
    assert not journal_corrupt and [item.seq for item in entries] == [2]
    assert entries[0].preferences == {'note': text}
    events = [json.loads(line) for line in _jsonl_lines(reopened.events_path.read_text(encoding='utf-8')) if line]
    assert events[-1]['text'] == text
    assert len(events) <= 2


def check_append_journal_entry_rewrites_a_corrupt_tail(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    conversation_id = uuid4()
    store.append_journal_entry(conversation_id, journal_entry(1, conversation_id))
    path = store.journal_path(conversation_id)
    with path.open('a', encoding='utf-8') as stream:
        stream.write('{"v":1,"seq":')
    entries, corrupt = store.read_journal(conversation_id)
    assert corrupt and [item.seq for item in entries] == [1]
    store.append_journal_entry(conversation_id, journal_entry(2, conversation_id))
    reopened = MemoryStore(root)
    entries, corrupt = reopened.read_journal(conversation_id)
    assert not corrupt and [item.seq for item in entries] == [1, 2]
    raw_lines = _jsonl_lines(path.read_text(encoding='utf-8'))
    assert all(json.loads(line) for line in raw_lines if line.strip())


def check_append_jsonl_family_preserves_a_line_without_trailing_newline(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    store = MemoryStore(root)
    conversation_id = uuid4()
    store.append_journal_entry(conversation_id, journal_entry(1, conversation_id))
    journal_path = store.journal_path(conversation_id)
    journal_path.write_text(journal_path.read_text(encoding='utf-8').rstrip('\n'), encoding='utf-8')
    entries, corrupt = store.read_journal(conversation_id)
    assert not corrupt and [item.seq for item in entries] == [1]
    store.append_journal_entry(conversation_id, journal_entry(2, conversation_id))
    reopened = MemoryStore(root)
    entries, corrupt = reopened.read_journal(conversation_id)
    assert not corrupt and [item.seq for item in entries] == [1, 2]

    first_id, second_id = uuid4(), uuid4()
    store.append_record(record(1, first_id))
    store.records_path.write_text(store.records_path.read_text(encoding='utf-8').rstrip('\n'),
                                  encoding='utf-8')
    store.append_record(record(2, second_id))
    versions, corrupt = reopened.read_versions()
    assert not corrupt and [(item.seq, item.id) for item in versions] == [
        (1, first_id), (2, second_id),
    ]


def test_journal_path_requires_valid_conversation_id(tmp_path):
    store = MemoryStore(tmp_path)
    with pytest.raises(ValueError):
        store.journal_path('../escape')


def test_record_counts_tracks_statuses():
    first, second = uuid4(), uuid4()
    index = fold([
        record(1, first, status='active'),
        record(2, first, status='tombstone'),
        record(3, second, status='candidate'),
    ])
    counts = record_counts(index)
    assert counts.model_dump() == {
        'active': 0, 'candidate': 1, 'superseded': 0, 'suppressed': 0, 'tombstone': 1,
    }
