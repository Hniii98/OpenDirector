from contextlib import contextmanager
import json
import os
import shutil
import subprocess
import time
import wave
from io import BytesIO
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4
from zipfile import ZipFile

import pytest
from docx_fixture import docx_bytes
from fastapi.testclient import TestClient
from opendirector.application.library.creation_assets import CreationAssets
from opendirector.domain.creation.assets import AssetProvenance, AssetRef
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.creation.project import ProjectSnapshot
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.creation_files import upload_directory
from opendirector.infrastructure.creation_projects import CreationProjects
from opendirector.infrastructure.creation_uploads import CreationUploads, inspect_file, upload_asset_id
from opendirector.infrastructure.local_projects import LocalProjects
from opendirector.media.filenames import with_extension
from opendirector_api.main import create_app
from PIL import Image
from process_helpers import held_file_lock
from project_paths import project_dir
from xlsx_fixture import xlsx

pytestmark = pytest.mark.cpu


# Creation assets

# C04 real bytes, scoped staging and recoverable asset registration.


def command(project_id, kind='project.create', **payload):
    return parse_command(dict(projectId=project_id, commandId=uuid4(), type=kind, payload=payload))


def png():
    buffer = BytesIO()
    Image.new('RGB', (13, 7), 'purple').save(buffer, format='PNG')
    return buffer.getvalue()


def make_storage_case(tmp_path):
    projects = CreationProjects(LocalProjects(tmp_path))
    project_id, session = uuid4(), str(uuid4())
    projects.execute(command(project_id, name='Assets'))
    projects.open(project_id, session)
    return projects, project_id, session


@pytest.fixture
def storage(tmp_path):
    return make_storage_case(tmp_path)


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires local FFmpeg')
def test_live_webm_without_container_duration_uses_packet_timestamps(tmp_path):
    # MediaRecorder writes a live WebM: valid packets, but no duration header.
    path = tmp_path / 'trim.webm'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=64x48:rate=24',
                    '-t', '2', '-c:v', 'libvpx', '-live', '1', '-f', 'webm', str(path)], check=True)
    kind, metadata = inspect_file(path, 'trim.webm', expected_kind='video')
    assert kind == 'video'
    assert metadata.mimeType == 'video/webm'
    assert (metadata.width, metadata.height) == (64, 48)
    assert 1.5 < metadata.durationSeconds < 2.5


def upload(storage, name='frame.png', data=None):
    projects, project_id, session = storage
    handle = uuid4()
    writer = CreationUploads(projects).begin(project_id, handle, session, name)
    try:
        writer.write(png() if data is None else data)
        return writer.finish()
    finally:
        writer.abort()


def import_command(project_id, info):
    return command(project_id, 'asset.import', uploadHandle=info.id, name=info.name, expectedKind=info.kind)


def import_asset(storage, name='frame.png', data=None):
    projects, project_id, session = storage
    info = upload(storage, name, data)
    operation = import_command(project_id, info)
    receipt = projects.execute(operation, session=session)
    assert receipt.status == 'applied'
    return projects.snapshot(project_id).assets[-1], operation, info


def ref(asset):
    return AssetRef(assetId=asset.id, revision=asset.revision, fingerprint=asset.fingerprint, kind=asset.kind)


def test_staging_does_not_publish_and_import_survives_restart_and_project_rename(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    storage = make_storage_case(tmp_path)
    check_staging_does_not_publish_and_import_survives_restart_and_project_rename(storage)
    tmp_path = tmp_path_factory.mktemp('case')
    storage = make_storage_case(tmp_path)
    check_same_handle_does_not_register_twice_and_conflicting_command_identity_is_rejected(storage)


def check_staging_does_not_publish_and_import_survives_restart_and_project_rename(storage):
    projects, project_id, session = storage
    info = upload(storage)
    assert info.status == 'ready' and (info.metadata.width, info.metadata.height) == (13, 7)
    assert projects.snapshot(project_id).assets == ()
    assert len(projects.changes(project_id)['events']) == 1
    operation = import_command(project_id, info)
    receipt = projects.execute(operation, session=session)
    asset = CreationAssets(projects).list(project_id)[0]
    folder = upload_directory(projects.state_dir, project_id, info.id)
    assert not (folder / 'content').exists()
    assert CreationUploads(projects).info(project_id, info.id, session).assetId == asset.id
    projects.local.release(session)
    rename = parse_command(dict(projectId=project_id, commandId=uuid4(), type='project.rename', payload=dict(name='Renamed'),
        expectedVersions=[dict(objectType='project', id=project_id, revision=1)]))
    assert projects.execute(rename).status == 'applied'
    restored = CreationProjects(LocalProjects(projects.local.repository))
    assert restored.execute(operation) == receipt  # no stage bytes or lease needed for replay
    stream, actual = CreationAssets(restored).open_media(project_id, asset.id)
    assert stream.read() == png() and actual == asset
    stream.close()
    assert project_dir(restored, project_id) == projects.root / str(project_id)


def check_same_handle_does_not_register_twice_and_conflicting_command_identity_is_rejected(storage):
    projects, project_id, session = storage
    asset, operation, info = import_asset(storage)
    receipt = projects.execute(operation, session=session)
    assert receipt.changed[0].id == asset.id
    repeated = import_command(project_id, info)
    assert projects.execute(repeated, session=session).status == 'noop'
    assert len(projects.snapshot(project_id).assets) == 1
    different = parse_command({**operation.model_dump(), 'payload': {**operation.payload.model_dump(), 'name': 'different.png'}})
    with pytest.raises(ProjectError) as error:
        projects.execute(different, session=session)
    assert error.value.code == 'command_conflict'
    assert len(projects.changes(project_id)['events']) == 2


def test_file_and_asset_receipt_recover_together_after_each_commit_interruption(tmp_path_factory):
    for stage in ['journaled', 'directory_ready', 'asset_installed', 'files_installed', 'bundle_written', 'directory_moved', 'published', 'finished']:
        tmp_path = tmp_path_factory.mktemp('case')
        storage = make_storage_case(tmp_path)
        check_file_and_asset_receipt_recover_together_after_each_commit_interruption(storage, stage)


def check_file_and_asset_receipt_recover_together_after_each_commit_interruption(storage, stage):
    projects, project_id, session = storage
    info = upload(storage)
    operation = import_command(project_id, info)
    def crash(current):
        if current == stage:
            raise OSError('simulated abrupt shutdown')
    projects._checkpoint = crash
    with pytest.raises(OSError):
        projects.execute(operation, session=session)
    restored = CreationProjects(LocalProjects(projects.local.repository))
    snapshot = restored.snapshot(project_id)
    assert len(snapshot.assets) == 1 and snapshot.eventCursor == 2
    receipt = restored.execute(operation)
    assert receipt == restored.receipt(project_id, operation.commandId)
    assert len(restored.changes(project_id)['events']) == 2
    stream, asset = CreationAssets(restored).open_media(project_id, snapshot.assets[0].id)
    assert stream.read() == png() and asset.fingerprint == info.fingerprint
    stream.close()


def test_install_failure_leaves_no_partial_asset_and_can_retry_from_journal(tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        storage = make_storage_case(tmp_path)
        check_install_failure_leaves_no_partial_asset_and_can_retry_from_journal(storage, monkeypatch)
    with pytest.MonkeyPatch.context() as monkeypatch:
        tmp_path = tmp_path_factory.mktemp('case')
        storage = make_storage_case(tmp_path)
        check_media_reads_use_the_committed_head_without_replaying_history(storage, monkeypatch)
    tmp_path = tmp_path_factory.mktemp('case')
    storage = make_storage_case(tmp_path)
    check_pending_or_corrupt_files_cannot_be_exposed_as_a_committed_asset(storage)


def check_install_failure_leaves_no_partial_asset_and_can_retry_from_journal(storage, monkeypatch):
    from opendirector.infrastructure import creation_files
    projects, project_id, session = storage
    info = upload(storage)
    operation = import_command(project_id, info)
    original = creation_files.rename_path
    def fail(*args):
        raise OSError('disk full')
    monkeypatch.setattr(creation_files, 'rename_path', fail)
    with pytest.raises(OSError):
        projects.execute(operation, session=session)
    assert list((project_dir(projects, project_id) / 'assets').iterdir()) == []
    assert (projects.intents / f'{project_id}.json').exists()
    monkeypatch.setattr(creation_files, 'rename_path', original)
    assert len(projects.snapshot(project_id).assets) == 1


def check_media_reads_use_the_committed_head_without_replaying_history(storage, monkeypatch):
    projects, project_id, session = storage
    info = upload(storage)
    projects.execute(import_command(project_id, info), session=session)
    monkeypatch.setattr(projects, '_history', lambda *args: pytest.fail('media read replayed history'))
    stream, asset = CreationAssets(projects).open_media(project_id, upload_asset_id(project_id, info.id))
    with stream:
        assert stream.read() == png()
    assert asset.fingerprint == info.fingerprint


def check_pending_or_corrupt_files_cannot_be_exposed_as_a_committed_asset(storage):
    projects, project_id, session = storage
    info = upload(storage)
    operation = import_command(project_id, info)
    def crash(stage):
        if stage == 'journaled':
            raise OSError('shutdown')
    projects._checkpoint = crash
    with pytest.raises(OSError):
        projects.execute(operation, session=session)
    content = upload_directory(projects.state_dir, project_id, info.id) / 'content'
    original = content.read_bytes()
    content.write_bytes(b'wrong content')
    restored = CreationProjects(LocalProjects(projects.local.repository))
    for read in [lambda: restored.snapshot(project_id), lambda: restored.receipt(project_id, operation.commandId),
                 lambda: restored.changes(project_id), lambda: CreationAssets(restored).get(project_id, upload_asset_id(project_id, info.id))]:
        with pytest.raises(ProjectError):
            read()
    assert content.read_bytes() == b'wrong content'
    content.write_bytes(original)
    assert restored.execute(operation).status == 'applied'


def test_cancellation_and_abandoned_uploads_leave_no_project_fact(storage):
    projects, project_id, session = storage
    uploads, handle = CreationUploads(projects), uuid4()
    writer = uploads.begin(project_id, handle, session, 'frame.png')
    writer.write(png()[:10])
    writer.abort()
    folder = upload_directory(projects.state_dir, project_id, handle)
    assert not list(folder.glob('.partial-*'))
    assert uploads.cancel(project_id, handle, session).status == 'cancelled'
    assert projects.snapshot(project_id).assets == ()
    with pytest.raises(ProjectError, match='取消'):
        uploads.begin(project_id, handle, session, 'frame.png')
    cancelled = command(project_id, 'asset.import', uploadHandle=handle, name='frame.png', expectedKind='image')
    with pytest.raises(ProjectError, match='取消'):
        projects.execute(cancelled, session=session)


def test_wrong_kind_names_and_invalid_media_never_publish(storage):
    projects, project_id, session = storage
    for name, data in [('bad.txt', b'\xff'), ('nul.md', b'a\x00b'), ('bad.png', b'broken')]:
        with pytest.raises(ProjectError):
            upload(storage, name, data)
    with pytest.raises(ProjectError):
        upload(storage, '../outside.png')
    info = upload(storage)
    wrong = command(project_id, 'asset.import', uploadHandle=info.id, name=info.name, expectedKind='audio')
    assert projects.execute(wrong, session=session).status == 'rejected'
    assert projects.snapshot(project_id).assets == ()


def test_text_limits_use_utf8(storage):
    projects, project_id, session = storage
    large_text = command(project_id, 'asset.writeText', name='large.txt', text='字' * 400_000)
    with pytest.raises(ProjectError) as error:
        projects.execute(large_text, session=session)
    assert error.value.status == 413
    assert projects.snapshot(project_id).assets == ()


def test_handle_scope_and_expired_sessions_are_enforced(storage):
    projects, project_id, session = storage
    info = upload(storage)
    second_id, second_session = uuid4(), str(uuid4())
    projects.execute(command(second_id, name='Other'))
    projects.open(second_id, second_session)
    with pytest.raises(ProjectError):
        projects.execute(import_command(second_id, info), session=second_session)
    projects.local.release(session)
    new_session = str(uuid4())
    projects.open(project_id, new_session)
    with pytest.raises(ProjectError, match='会话'):
        projects.execute(import_command(project_id, info), session=new_session)
    with pytest.raises(ProjectError):
        CreationUploads(projects).info(project_id, info.id, session)
    assert projects.snapshot(project_id).assets == ()


def test_text_revision_and_metadata_rename_preserve_original_bytes_and_sources(storage):
    projects, project_id, session = storage
    write = command(project_id, 'asset.writeText', name='script.md', text='# First')
    receipt = projects.execute(write, session=session)
    first = projects.snapshot(project_id).assets[0]
    edit = parse_command(dict(type='asset.writeText', commandId=uuid4(), projectId=project_id,
        payload=dict(name='script.md', text='# Second', previousAsset=ref(first).model_dump(mode='json')),
        expectedVersions=[dict(objectType='asset', id=first.id, revision=1)]))
    assert projects.execute(edit, session=session).status == 'applied'
    second = projects.snapshot(project_id).assets[-1]
    assert first.id != second.id and second.provenance.sources == (ref(first),)
    rename = parse_command(dict(type='asset.updateMetadata', commandId=uuid4(), projectId=project_id,
        payload=dict(assetId=first.id, name='Renamed original.md'), expectedVersions=[dict(objectType='asset', id=first.id, revision=1)]))
    assert projects.execute(rename, session=session).status == 'applied'
    after = projects.snapshot(project_id)
    assert after.assets[0].revision == 2 and after.assets[0].fingerprint == first.fingerprint
    assert after.assets[-1].provenance.sources == (ref(first),)
    for asset, content in [(first, b'# First'), (second, b'# Second')]:
        stream, _ = CreationAssets(projects).open_media(project_id, asset.id)
        assert stream.read() == content
        stream.close()
    assert projects.execute(write, session=session) == receipt
    stale = parse_command({**edit.model_dump(), 'commandId': uuid4()})
    assert projects.execute(stale, session=session).issues[0].code == 'revision_conflict'


def test_missing_and_changed_files_never_return_empty_or_wrong_content(storage):
    projects, project_id, _ = storage
    asset, _, _ = import_asset(storage)
    service = CreationAssets(projects)
    stream, _ = service.open_media(project_id, asset.id)
    stream.close()  # populate verification cache
    file = project_dir(projects, project_id) / asset.path
    file.write_bytes(b'x' * asset.metadata.size)
    with pytest.raises(ProjectError, match='内容已变化'):
        service.open_media(project_id, asset.id)
    file.unlink()
    with pytest.raises(ProjectError, match='文件缺失'):
        service.open_media(project_id, asset.id)
    assert service.get(project_id, asset.id) == asset


def test_symlinked_content_and_asset_paths_are_rejected_without_external_writes(storage, tmp_path):
    import os

    from process_helpers import directory_link
    projects, project_id, session = storage
    info = upload(storage)
    staged = upload_directory(projects.state_dir, project_id, info.id) / 'content'
    outside = tmp_path / 'outside'
    outside.write_bytes(png())
    staged.unlink()
    if os.name == 'nt':
        # A junction redirects the upload directory without requiring the
        # optional Windows privilege for file symlinks.
        redirected = tmp_path / 'outside-upload'
        staged.parent.rename(redirected)
        (redirected / 'content').write_bytes(outside.read_bytes())
        directory_link(staged.parent, redirected)
    else:
        staged.symlink_to(outside)
    with pytest.raises(ProjectError):
        projects.execute(import_command(project_id, info), session=session)
    assert outside.read_bytes() == png()
    if os.name == 'nt':
        assert (redirected / 'content').read_bytes() == png()
        # A redirected ancestor is rejected during staging validation, before
        # journaling. The POSIX final-file symlink fails during installation.
        assert not (projects.intents / f'{project_id}.json').exists()
        assert not projects.snapshot(project_id).assets
    else:
        assert (projects.intents / f'{project_id}.json').exists()


@pytest.mark.skipif(not shutil.which('ffprobe'), reason='requires local FFmpeg')
def test_audio_metadata_comes_from_real_file_and_survives_registration(storage):
    buffer = BytesIO()
    with wave.open(buffer, 'wb') as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8000)
        output.writeframes(b'\x00\x00' * 4000)
    asset, _, _ = import_asset(storage, 'voice.wav', buffer.getvalue())
    assert asset.kind == 'audio' and asset.metadata.mimeType == 'audio/wav'
    assert asset.metadata.durationSeconds == pytest.approx(0.5)
    assert asset.metadata.sampleRate == 8000 and asset.metadata.channels == 1


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires local FFmpeg')
def test_video_metadata_uses_actual_dimensions_duration_and_audio_tracks(storage, tmp_path):
    file = tmp_path / 'sample.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=64x48:r=10', '-t', '0.5',
                    '-c:v', 'mpeg4', '-an', str(file)], check=True)
    asset, _, _ = import_asset(storage, 'sample.mp4', file.read_bytes())
    assert asset.kind == 'video' and (asset.metadata.width, asset.metadata.height) == (64, 48)
    assert asset.metadata.durationSeconds == pytest.approx(0.5)
    assert asset.metadata.frameRate == 10 and asset.metadata.hasAudio is False


def test_trusted_agent_text_records_actual_run_without_a_fictitious_job(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    storage = make_storage_case(tmp_path)
    check_trusted_agent_text_records_actual_run_without_a_fictitious_job(storage)
    tmp_path = tmp_path_factory.mktemp('case')
    storage = make_storage_case(tmp_path)
    check_trusted_editor_output_is_registered_with_document_version_and_source_asset(storage, tmp_path)


def check_trusted_agent_text_records_actual_run_without_a_fictitious_job(storage):
    projects, project_id, session = storage
    from opendirector.domain.creation.models import ModelSnapshot
    model = ModelSnapshot(modelConfigId=uuid4(), kind='agent', modelId='agent', url='http://model.test/v1', protocol='openai', connectionType='api')
    provenance = AssetProvenance(source='agent_written', agentRunId=uuid4(), modelSnapshot=model, prompt='Write a script')
    operation = command(project_id, 'asset.writeText', name='script.md', text='Real assistant text')
    receipt = CreationAssets(projects).execute(operation, session=session, source='agent', provenance=provenance)
    assert receipt.status == 'applied'
    snapshot = projects.snapshot(project_id)
    assert snapshot.assets[0].provenance == provenance and snapshot.jobs == ()


def check_trusted_editor_output_is_registered_with_document_version_and_source_asset(storage, tmp_path):
    projects, project_id, session = storage
    original, _, _ = import_asset(storage)
    doc_id = uuid4()
    document = dict(id=doc_id, projectId=project_id, revision=1, kind='media_edit', data=dict(tool='crop', sources=[ref(original)]))
    save_doc = command(project_id, 'editor.create', document=document)
    projects.commit(save_doc, lambda before: ProjectSnapshot.model_validate({**before.model_dump(), 'editorDocuments': [document]}), session=session)
    output, handle = tmp_path / 'output.png', uuid4()
    output.write_bytes(png())
    service = CreationAssets(projects)
    info = service.stage_output(project_id, handle, 'output.png', output, expected_kind='image')
    operation = import_command(project_id, info)
    provenance = AssetProvenance(source='edited', editorDocumentId=doc_id, editorRevision=1, sources=(ref(original),))
    assert service.register(operation, source='background', provenance=provenance).status == 'applied'
    asset = projects.snapshot(project_id).assets[-1]
    assert asset.provenance == provenance and asset.id != original.id


def test_generated_file_and_job_result_are_recovered_in_one_commit(storage, tmp_path):
    from opendirector.domain.creation.generation import ImageGenerationSpec, InputSnapshot, Job, ResultVersion
    from opendirector.domain.creation.models import ModelSnapshot
    projects, project_id, session = storage
    model_id, spec_id, job_id = uuid4(), uuid4(), uuid4()
    spec = ImageGenerationSpec(id=spec_id, projectId=project_id, kind='image', purpose='generation', modelConfigId=model_id, prompt='A mountain')
    model = ModelSnapshot(modelConfigId=model_id, kind='image', modelId='demo', url='https://model.test/v1', protocol='openai', connectionType='api')
    snapshot = InputSnapshot(spec=spec, model=model)
    job = Job(id=job_id, projectId=project_id, inputSnapshot=snapshot, inputFingerprint=snapshot.fingerprint(), execution=dict(kind='image', size='2K'))
    seed = command(project_id, 'generationSpec.create', spec=spec)
    projects.commit(seed, lambda before: ProjectSnapshot.model_validate({**before.model_dump(), 'generationSpecs': [spec], 'jobs': [job]}), session=session)
    handle, output = uuid4(), tmp_path / 'generated.png'
    output.write_bytes(png())
    service = CreationAssets(projects)
    info = service.stage_output(project_id, handle, 'generated.png', output, expected_kind='image')
    operation = parse_command({**import_command(project_id, info).model_dump(), 'expectedVersions': [dict(objectType='job', id=job_id, revision=1)]})
    provenance = AssetProvenance(source='generated', jobId=job_id, inputFingerprint=snapshot.fingerprint())
    def complete(before, asset):
        data = before.model_dump()
        data['assets'] = [asset]
        data['jobs'][0].update(revision=2, status='succeeded', phase='complete', recovery='done', asset=ref(asset))
        data['results'] = [ResultVersion(id=uuid4(), projectId=project_id, specId=spec_id, jobId=job_id,
                                        asset=ref(asset), inputFingerprint=snapshot.fingerprint())]
        return ProjectSnapshot.model_validate(data)
    def fail(stage):
        if stage == 'files_installed':
            raise OSError('crash after bytes, before job result publication')
    projects._checkpoint = fail
    with pytest.raises(OSError):
        service.register(operation, source='background', provenance=provenance, apply=complete)
    restored = CreationProjects(LocalProjects(projects.local.repository))
    after = restored.snapshot(project_id)
    assert after.jobs[0].status == 'succeeded' and after.jobs[0].asset == ref(after.assets[0])
    assert after.results[0].asset == ref(after.assets[0]) and after.assets[0].provenance == provenance
    assert after.generationSpecs[0].currentResultId is None  # completion is separate from adoption
    assert restored.execute(operation).status == 'applied'


def test_large_project_file_is_not_restricted_by_chat_attachment_limit(storage):
    projects, project_id, session = storage
    uploads, handle = CreationUploads(projects), uuid4()
    writer = uploads.begin(project_id, handle, session, 'large.bin')
    try:
        block = b'x' * (1024 * 1024)
        for _ in range(51):
            writer.write(block)
        info = writer.finish()
    finally:
        writer.abort()
    assert info.metadata.size == 51 * 1024 * 1024
    operation = import_command(project_id, info)
    assert projects.execute(operation, session=session).status == 'applied'
    assert (project_dir(projects, project_id) / 'assets' / str(upload_asset_id(project_id, handle))).stat().st_size == info.metadata.size


@contextmanager
def make_api_case(storage):
    projects, project_id, session = storage
    with TestClient(create_app(projects.local), headers={'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': session}) as client:
        yield client, f'/api/creation/projects/{project_id}', projects, project_id


@pytest.fixture
def api(storage):
    with make_api_case(storage) as value:
        yield value


def api_upload(client, base, *, data=None, name='frame.png'):
    handle = str(uuid4())
    response = client.put(base + '/uploads/' + handle, content=png() if data is None else data, headers={'X-Asset-Name': name})
    assert response.status_code == 200, response.text
    info = response.json()
    body = dict(type='asset.import', commandId=str(uuid4()), projectId=base.rsplit('/', 1)[-1],
                payload=dict(uploadHandle=handle, name=name, expectedKind=info['kind']))
    response = client.post(base + '/commands', json=body)
    assert response.status_code == 200 and response.json()['status'] == 'applied', response.text
    return info, body, response.json()['changed'][0]['id']


def upload_document(client, base, data, name='留灯.docx', locale='zh-CN'):
    handle = uuid4()
    response = client.put(base + '/uploads/' + str(handle), content=data, headers={
        'X-Asset-Name': quote(name, safe=''), 'X-Asset-Kind': 'file', 'X-Chat-Document': 'true', 'Accept-Language': locale})
    return handle, response


def test_docx_upload_and_read_agree(tmp_path_factory):
    for options in [{'encoding': 'utf-16'}, {'cp437_extra_without_utf8_flag': True}]:
        tmp_path = tmp_path_factory.mktemp('case')
        storage = make_storage_case(tmp_path)
        with make_api_case(storage) as api:
            check_docx_upload_and_read_agree(api, options)


def check_docx_upload_and_read_agree(api, options):
    client, base, projects, project_id = api
    data = docx_bytes('<w:p><w:r><w:t>第二场 老林：爸，回家吧。</w:t></w:r></w:p>', **options)
    if options.get('cp437_extra_without_utf8_flag'):
        with ZipFile(BytesIO(data)) as package:
            assert package.getinfo('legacy-é-note.txt').flag_bits & 0x800 == 0
    handle, response = upload_document(client, base, data, locale='en-US')
    assert response.status_code == 200, response.text
    info = response.json()
    assert info['kind'] == 'file'
    assert info['metadata']['mimeType'] == 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    assert info['metadata']['size'] == len(data)
    source = projects.snapshot(project_id).assets
    assert source == ()
    imported = client.post(base + '/commands', json=dict(
        type='asset.import', commandId=str(uuid4()), projectId=str(project_id),
        payload=dict(uploadHandle=str(handle), name=info['name'], expectedKind='file')))
    assert imported.status_code == 200 and imported.json()['status'] == 'applied', imported.text
    asset_id = imported.json()['changed'][0]['id']
    before = projects.snapshot(project_id)
    expected = {'text': '第二场 老林：爸，回家吧。', 'skippedTables': 0}
    assert CreationAssets(projects).read_text(project_id, asset_id) == expected
    assert client.get(f'{base}/assets/{asset_id}/text').json() == expected
    assert client.get(f'{base}/assets/{uuid4()}/text').status_code == 404
    assert projects.snapshot(project_id) == before


def test_docx_upload_admission_rejects_invalid_content_in_both_languages(tmp_path_factory):
    for case, code, status, chinese, english in [
        ('corrupt', 'docx_invalid', 422, ('无法解析此文件', '另存为未加密的副本'), ('Cannot parse this file', 'unencrypted DOCX')),
        ('spoof', 'docx_invalid', 422, ('无法解析此文件', '另存为未加密的副本'), ('Cannot parse this file', 'unencrypted DOCX')),
        ('nested', 'docx_invalid', 422, ('无法解析此文件', '另存为未加密的副本'), ('Cannot parse this file', 'unencrypted DOCX')),
        ('empty', 'docx_empty', 422, ('未找到可读的正文段落', '转为正文'), ('No readable DOCX body paragraphs', 'body paragraphs')),
        ('text_limit', 'docx_text_limit', 413, ('文档读取结果超过 65,536 字节', '按场次拆分'), ('DOCX content exceeds 64 KiB', 'Split the script by scene')),
        ('xml_limit', 'docx_size_limit', 413, ('内部数据超出读取限制', '压缩图片或拆分'), ('internal XML exceeds the read limit', 'Compress images or split')),
        ('file_limit', 'docx_size_limit', 413, ('超出读取限制', '压缩图片或拆分'), ('exceeds the read limit', 'Compress images or split')),
    ]:
        tmp_path = tmp_path_factory.mktemp('case')
        storage = make_storage_case(tmp_path)
        with make_api_case(storage) as api:
            check_docx_upload_admission_rejects_invalid_content_in_both_languages(api, case, code, status, chinese, english)


def check_docx_upload_admission_rejects_invalid_content_in_both_languages(api, case, code, status, chinese, english):
    client, base, projects, project_id = api
    if case == 'corrupt':
        data = b'not a DOCX archive'
    elif case == 'spoof':
        buffer = BytesIO()
        with ZipFile(buffer, 'w') as package:
            package.writestr('readme.txt', 'spoof')
        data = buffer.getvalue()
    else:
        data = {
            'nested': lambda: docx_bytes('<w:p><w:r><w:t>Nested</w:t></w:r></w:p>', nested=True),
            'empty': lambda: docx_bytes('<w:p><w:r><w:drawing/></w:r></w:p>'),
            'text_limit': lambda: docx_bytes('<w:p><w:r><w:t>' + '汉' * 21846 + '</w:t></w:r></w:p>'),
            'xml_limit': lambda: docx_bytes(' ' * (4 * 1024 * 1024)),
            'file_limit': lambda: b'x' * (8 * 1024 * 1024 + 1),
        }[case]()
    for locale, phrases in [('zh-CN', chinese), ('en-US', english)]:
        handle, response = upload_document(client, base, data, name=f'{case}.docx', locale=locale)
        assert response.status_code == status, response.text
        body = response.json()
        assert body['code'] == code
        for phrase in phrases:
            assert phrase in body['detail'], (locale, body)
        assert projects.snapshot(project_id).assets == ()
        assert client.get(base + '/uploads/' + str(handle)).json()['status'] == 'uploading'


def test_asset_read_rejects_media_in_both_languages(api):
    client, base, _, _ = api
    _, _, asset_id = api_upload(client, base)
    for locale, phrase in [('zh-CN', '请选择'), ('en-US', 'Choose')]:
        response = client.get(f'{base}/assets/{asset_id}/text', headers={'Accept-Language': locale})
        assert response.status_code == 400
        assert response.json()['code'] == 'asset_not_readable'
        assert phrase in response.json()['detail']


def test_table_only_docx_upload(api):
    client, base, _, _ = api
    content = docx_bytes('<w:tbl><w:tr><w:tc><w:p><w:r><w:t>0007</w:t></w:r></w:p></w:tc></w:tr></w:tbl>')
    _, response = upload_document(client, base, content)
    assert response.status_code == 200, response.text
    assert response.json()['kind'] == 'file'


def test_chat_csv_validates_before_media_signature_detection(tmp_path_factory):
    for first_field in [b'true', b'GIF89a']:
        tmp_path = tmp_path_factory.mktemp('case')
        storage = make_storage_case(tmp_path)
        with make_api_case(storage) as api:
            client, base, _, _ = api
            _, response = upload_document(client, base, first_field + b',07,07\nfalse,08,08\n', 'audio.CSV')
            assert response.status_code == 200, response.text
            assert response.json()['metadata']['mimeType'] == 'text/csv'


def test_spreadsheet_upload_validates_before_registration(api):
    client, base, projects, project_id = api
    data = BytesIO()
    xlsx(data, '')
    for name, content, code, status, zh, en in [
        ('shots.XLSX', b'broken', 'xlsx_invalid', 422, '未加密', 'unencrypted'),
        ('shots.XLSX', docx_bytes('<w:p/>'), 'xlsx_invalid', 422, '未加密', 'unencrypted'),
        ('shots.XLSX', data.getvalue(), 'xlsx_empty', 422, '取消隐藏', 'unhide'),
        ('shots.XLSX', b'x' * (8 * 1024 * 1024 + 1), 'xlsx_limit', 413, '拆分', 'split'),
        ('audio.CSV', b'\xff,07', 'csv_encoding', 422, 'utf-8', 'utf-8'),
        ('audio.csv', b'07,"unfinished', 'csv_invalid', 422, '引号', 'quotes'),
        ('audio.csv', b'', 'csv_empty', 422, '添加数据', 'add data'),
        ('audio.csv', b'x' * 65537, 'csv_limit', 413, '较小', 'split'),
        ('audio.csv', b'07\n' * 2000, 'csv_limit', 413, '较小', 'split'),
    ]:
        for locale, hint in [('zh-CN', zh), ('en-US', en)]:
            _, response = upload_document(client, base, content, name, locale)
            assert response.status_code == status, response.text
            assert response.json()['code'] == code
            assert hint in response.json()['detail'].lower()
            assert projects.snapshot(project_id).assets == ()


def test_csv_page_boundaries_and_revision(api, tmp_path_factory):
    client, base, projects, pid = api
    data = ('id,note\r\n' + '07,\r\n' * 98 + '07,"早,安\r\n灯"\r\n07,tail').encode('utf-8-sig')
    _, _, aid = api_upload(client, base, data=data, name='list.CSV')
    _, _, other = api_upload(client, base, data=b'other\n' * 101, name='other.csv')
    url = f'{base}/assets/{aid}/text'
    before = projects.snapshot(pid)
    first = client.get(url, params={'csvPage': 'first'}).json()
    assert first['records'][-1] == dict(startLine=100, endLine=101, fields=['07', '早,安\r\n灯'])
    cursor = first['nextCursor']
    last = client.get(url, params={'csvPage': cursor}).json()
    assert last == dict(startRecord=101, endRecord=101, totalRecords=101, nextCursor=None,
                        records=[dict(startLine=102, endLine=102, fields=['07', 'tail'])])
    assert first['records'] + last['records'] == client.get(url).json()['records']
    for target, token in [(url.replace(aid, other), cursor), (url, 'bad'), (url, ''), (url, cursor + '0')]:
        error = client.get(target, params={'csvPage': token}, headers={'Accept-Language': 'en-US'})
        assert error.status_code == 422 and error.json()['code'] == 'csv_cursor'
        assert 'first page' in error.json()['detail']
    assert client.get(url, params={'csvPage': 'first', 'canvas': True}).json()['code'] == 'csv_page_input'
    assert projects.snapshot(pid) == before
    with make_api_case(make_storage_case(tmp_path_factory.mktemp('other'))) as (peer, root, store, project):
        _, _, copy = api_upload(peer, root, data=data, name='list.CSV')
        original = store.snapshot(project)
        rejected = peer.get(f'{root}/assets/{copy}/text', params={'csvPage': cursor})
        assert rejected.status_code == 422 and rejected.json()['code'] == 'csv_cursor'
        assert store.snapshot(project) == original
    renamed = client.post(base + '/commands', json=dict(type='asset.updateMetadata', commandId=str(uuid4()),
        projectId=str(pid), payload=dict(assetId=aid, name='revised.csv'),
        expectedVersions=[dict(objectType='asset', id=aid, revision=1)]))
    assert renamed.json()['status'] == 'applied'
    stale = client.get(url, params={'csvPage': cursor}, headers={'Accept-Language': 'zh-CN'})
    assert stale.status_code == 422 and '第一页' in stale.json()['detail']
    fresh = client.get(url, params={'csvPage': 'first'}).json()
    assert fresh['nextCursor'] != cursor and fresh['records'] == first['records']


def test_csv_page_byte_budget_and_invalid_tail(api):
    client, base, projects, pid = api
    field = '\\' * 17000
    _, _, aid = api_upload(client, base, data=(field + '\n' + field).encode(), name='escaped.csv')
    url = f'{base}/assets/{aid}/text'
    first = client.get(url, params={'csvPage': 'first'}).json()
    last = client.get(url, params={'csvPage': first['nextCursor']}).json()
    for page in [first, last]:
        assert len(json.dumps(page, ensure_ascii=False).encode()) <= 65536
        assert [r['fields'] for r in page['records']] == [[field]]
    assert first['endRecord'] == 1 and last['startRecord'] == 2 and last['nextCursor'] is None
    for name, data, code in [
        ('large.csv', b'x' * 65536, 'csv_record_limit'),
        ('invalid.csv', b'07\n' * 101 + b'"open', 'csv_invalid'),
        ('plain.txt', b'07', 'csv_page_input'),
    ]:
        _, _, aid = api_upload(client, base, data=data, name=name)
        before = projects.snapshot(pid)
        error = client.get(f'{base}/assets/{aid}/text', params={'csvPage': 'first'})
        assert error.json()['code'] == code
        assert projects.snapshot(pid) == before


def test_document_canvas_text_preserves_order_and_literal_cells(api):
    client, base, projects, pid = api
    book = BytesIO()
    xlsx(book, '<row r="12"><c r="H12"><f>2+2</f><v>4</v></c><c r="B12" t="s"><v>0</v></c></row>')
    script = docx_bytes('<w:p><w:r><w:t>A</w:t><w:br/><w:t>B</w:t></w:r></w:p>'
                        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>C</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
                        '<w:p><w:r><w:t>D</w:t></w:r></w:p>')
    for name, content, expected in [
        ('script.docx', script, 'A\n\nB\n\n| C |\n|---|\n\nD'),
        ('shots.xlsx', book.getvalue(), '## 分镜\n\n|  | B | H |\n|---|---|---|\n| 12 | 07 | 4 |\n\n'
         '## 道具\n\n|  | B |\n|---|---|\n| 12 | 钥匙 |'),
        ('sound.csv', b'id,line\n07,"one|two,\nthree"', '| id | line |\n|---|---|\n| 07 | one\\|two,<br>three |'),
    ]:
        _, _, aid = api_upload(client, base, data=content, name=name)
        before = projects.snapshot(pid)
        assert client.get(f'{base}/assets/{aid}/text?canvas=true').json() == expected
        assert projects.snapshot(pid) == before


def test_table_only_docx_keeps_adjacent_tables_without_a_phantom_paragraph(api):
    client, base, _, _ = api
    table = '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>{}</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
    data = docx_bytes(table.format('0007') + table.format('0008'))
    _, _, aid = api_upload(client, base, data=data, name='shots.docx')
    url = f'{base}/assets/{aid}/text'
    assert client.get(url + '?canvas=true').json() == '| 0007 |\n|---|\n\n| 0008 |\n|---|'
    assert client.get(url).json() == {
        'text': '', 'skippedTables': 0,
        'tables': [{'afterParagraph': 0, 'rows': [[value]]} for value in ('0007', '0008')],
    }


def test_document_canvas_rejects_skipped_tables(api):
    client, base, _, _ = api
    data = docx_bytes('<w:p><w:r><w:t>Scene</w:t></w:r></w:p><w:tbl><w:tbl/></w:tbl>')
    _, _, aid = api_upload(client, base, data=data, name='script.docx')
    url = f'{base}/assets/{aid}/text'
    assert client.get(url).json()['skippedTables'] == 1
    assert client.get(url + '?canvas=true').status_code == 422


def test_document_canvas_rejects_missing_formula_result(api):
    client, base, _, _ = api
    book = BytesIO()
    xlsx(book, '<row r="1"><c r="A1"><f>1+1</f></c></row>')
    _, _, aid = api_upload(client, base, data=book.getvalue(), name='sheet.xlsx')
    response = client.get(f'{base}/assets/{aid}/text?canvas=true', headers={'Accept-Language': 'en-US'})
    assert response.status_code == 422 and 'save formula results' in response.text


def test_canvas_thumbnail_retains_local_protection_and_project_scope(api):
    client, base, _, pid = api
    _, _, aid = api_upload(client, base)
    url = f'{base}/assets/{aid}/canvas-thumbnail'
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers['content-type'] == 'image/webp'
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert response.headers['cache-control'] == 'private, no-cache'
    assert response.content == client.get(f'{base}/assets/{aid}/thumbnail').content
    assert client.get(url, headers={'X-OpenDirector-Request': ''}).status_code == 403
    assert client.get(url, headers={'Origin': 'https://unrelated.invalid'}).status_code == 403
    other = uuid4()
    created = client.post(f'/api/creation/projects/{other}/commands', json={
        'projectId': str(other), 'commandId': str(uuid4()), 'type': 'project.create', 'payload': {'name': 'Other'},
    })
    assert created.json()['status'] == 'applied'
    assert client.get(url.replace(str(pid), str(other))).status_code == 404


def test_project_cover_is_a_protected_read_without_switching_projects(api):
    client, base, projects, pid = api
    url = base + '/cover'
    session = client.headers['X-OpenDirector-Session']
    assert client.get(url).status_code == 204
    write = command(pid, 'asset.writeText', name='script.md', text='Opening shot')
    assert projects.execute(write, session=session).status == 'applied'
    assert client.get(url).status_code == 204

    _, _, aid = api_upload(client, base)
    thumbnail = client.get(f'{base}/assets/{aid}/canvas-thumbnail')
    assert thumbnail.status_code == 200
    before = projects.snapshot(pid)
    assert not before.canvasItems
    active = uuid4()
    projects.execute(command(active, name='Active'))
    projects.open(active, session)

    assert client.get(url, headers={'X-OpenDirector-Request': ''}).status_code == 403
    assert client.get(url, headers={'Origin': 'https://unrelated.invalid'}).status_code == 403
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers['content-type'] == 'image/webp'
    assert response.headers['cache-control'] == 'private, no-cache'
    assert response.content == thumbnail.content
    assert projects.snapshot(pid) == before
    assert projects.editing_state(active, session)['mode'] == 'edit'
    assert projects.editing_state(pid, session, report_idle=True) == {'mode': 'preview', 'available': True}


def test_project_cover_prefers_visible_assets_and_rechecks_cached_media(api):
    client, base, projects, pid = api
    session = client.headers['X-OpenDirector-Session']

    def show(asset):
        item = dict(id=uuid4(), projectId=pid, kind=asset.kind, binding=dict(role='material', objectRef=ref(asset)))
        assert projects.execute(command(pid, 'canvas.show', item=item), session=session).status == 'applied'

    first, _, _ = import_asset((projects, pid, session))
    show(first)
    data = BytesIO()
    Image.new('RGB', (24, 16), 'green').save(data, format='PNG')
    second, _, _ = import_asset((projects, pid, session), 'second.png', data.getvalue())
    first_poster = client.get(f'{base}/assets/{first.id}/canvas-thumbnail').content
    second_poster = client.get(f'{base}/assets/{second.id}/canvas-thumbnail').content
    assert first_poster != second_poster
    assert client.get(base + '/cover').content == first_poster
    show(second)
    assert client.get(base + '/cover').content == second_poster
    (project_dir(projects, pid) / second.path).write_bytes(b'corrupt')
    assert client.get(base + '/cover').content == first_poster


def test_project_cover_does_not_treat_hidden_group_contents_as_unplaced_imports(api):
    client, base, projects, pid = api
    session = client.headers['X-OpenDirector-Session']
    asset, _, _ = import_asset((projects, pid, session))
    group = dict(id=uuid4(), projectId=pid, kind='group')
    child = dict(id=uuid4(), projectId=pid, kind='image', parentId=group['id'],
                 binding=dict(role='material', objectRef=ref(asset)))
    show = command(pid, 'creation.batch', operations=[
        dict(type='canvas.show', payload=dict(item=group)),
        dict(type='canvas.show', payload=dict(item=child, positionSpace='parent')),
    ])
    assert projects.execute(show, session=session).status == 'applied'
    assert client.get(base + '/cover').status_code == 200
    hide = parse_command(dict(projectId=pid, commandId=uuid4(), type='canvas.hide', payload=dict(itemId=group['id']),
                              expectedVersions=[dict(objectType='canvas_item', id=group['id'], revision=1)]))
    assert projects.execute(hide, session=session).status == 'applied'
    response = client.get(base + '/cover')
    assert response.status_code == 204 and response.headers['cache-control'] == 'no-store'


def test_project_cover_limits_file_reads_and_never_probes_external_originals(storage, monkeypatch):
    projects, pid, _ = storage
    assets = [import_asset(storage, f'{i}.png')[0] for i in range(4)]
    folder = project_dir(projects, pid)
    service = CreationAssets(projects)
    monkeypatch.setattr(projects, 'linked_command_id', lambda *_: pytest.fail('unexpected linked media lookup'))
    for asset in assets[-2:]:
        (folder / asset.path).unlink()
    assert service.canvas_cover(pid)[1].id == assets[1].id
    (folder / assets[1].path).unlink()
    assert service.canvas_cover(pid) is None


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires local FFmpeg')
def test_project_cover_uses_a_video_poster(api, tmp_path):
    client, base, _, _ = api
    client.headers['X-Asset-Kind'] = 'video'
    _, _, aid = api_upload(client, base, name='sample.mp4', data=_sample_mp4(tmp_path))
    response = client.get(base + '/cover')
    assert response.status_code == 200
    assert response.headers['content-type'] == 'image/webp'
    assert response.content == client.get(f'{base}/assets/{aid}/canvas-thumbnail').content


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires local FFmpeg')
def test_project_cover_skips_opening_fade_without_changing_the_video_thumbnail(api, tmp_path):
    client, base, _, _ = api
    source = tmp_path / 'portrait.mp4'
    subprocess.run([
        'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=orange:s=90x160:r=12:d=4',
        '-vf', 'fade=in:0:6', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(source),
    ], check=True)
    client.headers['X-Asset-Kind'] = 'video'
    _, _, aid = api_upload(client, base, name=source.name, data=source.read_bytes())
    thumbnail = f'{base}/assets/{aid}/canvas-thumbnail'
    original = client.get(thumbnail).content
    cover = client.get(base + '/cover').content
    with Image.open(BytesIO(original)) as start, Image.open(BytesIO(cover)) as poster:
        assert poster.size == start.size == (90, 160)
        assert start.convert('RGB').getpixel((45, 80))[0] < 10
        assert poster.convert('RGB').getpixel((45, 80))[0] > 200
    assert client.get(thumbnail).content == original


def test_public_upload_metadata_content_ranges_and_replay(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    storage = make_storage_case(tmp_path)
    with make_api_case(storage) as api:
        check_public_upload_metadata_content_ranges_and_replay(api)
    tmp_path = tmp_path_factory.mktemp('case')
    storage = make_storage_case(tmp_path)
    with make_api_case(storage) as api:
        check_public_sources_and_file_paths_cannot_be_forged(api)


def check_public_upload_metadata_content_ranges_and_replay(api):
    client, base, projects, _ = api
    info, body, asset_id = api_upload(client, base)
    asset = client.get(base + '/assets/' + asset_id).json()
    assert asset['metadata']['width'] == 13 and asset['metadata']['height'] == 7
    assert asset['fingerprint'] == info['fingerprint']
    url = base + '/assets/' + asset_id + '/content'
    response = client.get(url)
    assert response.status_code == 200 and response.content == png()
    assert response.headers['content-type'] == 'image/png'
    assert response.headers['x-content-type-options'] == 'nosniff'
    partial = client.get(url, headers={'Range': 'bytes=2-9'})
    assert partial.status_code == 206 and partial.content == png()[2:10]
    assert partial.headers['content-range'] == f'bytes 2-9/{len(png())}'
    assert client.get(url, headers={'Range': 'bytes=-8'}).content == png()[-8:]
    assert client.get(url, headers={'Range': 'bytes=8-'}).content == png()[8:]
    for invalid in ['bytes=900000-', 'bytes=9-1', 'bytes=-0', 'bytes=0-1,3-4', 'not-a-range']:
        assert client.get(url, headers={'Range': invalid}).status_code == 416
    assert client.get(url, headers={'If-None-Match': response.headers['etag']}).status_code == 304
    assert client.get(base + '/uploads/' + info['id']).json()['assetId'] == asset_id
    assert client.delete(base + '/uploads/' + info['id']).json()['status'] == 'cancelled'
    assert client.post(base + '/commands', json=body).json()['status'] == 'applied'
    assert client.get(url).content == png()
    assert len(client.get(base + '/assets').json()) == 1


def check_public_sources_and_file_paths_cannot_be_forged(api):
    client, base, projects, _ = api
    project_id = base.rsplit('/', 1)[-1]
    for extra in [dict(provenance=dict(source='generated', jobId=str(uuid4()))), dict(path='/etc/passwd'), dict(apiKey='private-test-key')]:
        body = dict(type='asset.writeText', projectId=project_id, commandId=str(uuid4()), payload=dict(name='note.txt', text='text', **extra))
        response = client.post(base + '/commands', json=body)
        assert response.status_code == 422 and 'private-test-key' not in response.text
    assert client.get(base + '/assets').json() == []
    assert client.put(base + '/uploads/' + str(uuid4()), content=png(), headers={'X-Asset-Name': 'wrong.png', 'X-Asset-Kind': 'video'}).status_code == 400


def test_copy_stages_another_projects_asset_on_the_server(tmp_path_factory):
    for name, kind, data in [
        ('frame.png', 'image', None),
        ('archive.csv', 'file', b'07,shot\n' * 10000),
    ]:
        tmp_path = tmp_path_factory.mktemp('case')
        storage = make_storage_case(tmp_path)
        with make_api_case(storage) as api:
            check_copy_stages_another_projects_asset_on_the_server(api, name, kind, data)


def check_copy_stages_another_projects_asset_on_the_server(api, name, kind, data):
    client, base, projects, source_id = api
    content = png() if data is None else data
    client.headers['X-Asset-Kind'] = kind
    info, _, source_asset = api_upload(client, base, name=name, data=content)
    if kind == 'file':
        assert info['metadata']['mimeType'] == 'application/octet-stream'
    target_id = uuid4()
    projects.execute(command(target_id, name='Target'))
    session = client.headers['X-OpenDirector-Session']
    projects.open(target_id, session)
    target = f'/api/creation/projects/{target_id}'
    handle = str(uuid4())
    fingerprint = client.get(base + '/assets/' + source_asset).json()['fingerprint']
    source = dict(projectId=str(source_id), assetId=source_asset, fingerprint=fingerprint)
    response = client.put(target + '/uploads/' + handle + '/copy', json=source)
    assert response.status_code == 200, response.text
    info = response.json()
    assert info['status'] == 'ready' and info['name'] == name and info['kind'] == kind
    # A retry of the same copy answers with the same staged upload.
    assert client.put(target + '/uploads/' + handle + '/copy', json=source).json() == info
    body = dict(type='asset.import', commandId=str(uuid4()), projectId=str(target_id),
                payload=dict(uploadHandle=handle, name=info['name'], expectedKind=info['kind']))
    receipt = client.post(target + '/commands', json=body).json()
    assert receipt['status'] == 'applied', receipt
    copied = client.get(target + '/assets/' + receipt['changed'][0]['id']).json()
    assert copied['projectId'] == str(target_id) and copied['provenance']['source'] == 'upload'
    assert copied['fingerprint'] == fingerprint
    assert client.get(target + '/assets/' + copied['id'] + '/content').content == content
    assert len(client.get(base + '/assets').json()) == 1


def test_copy_requires_an_existing_source_and_an_open_target(api):
    client, base, projects, source_id = api
    _, _, source_asset = api_upload(client, base)
    _, _, other = api_upload(client, base, data=png()[:-1] + b'\x00', name='other.png')
    target_id = uuid4()
    projects.execute(command(target_id, name='Target'))
    target = f'/api/creation/projects/{target_id}/uploads/'
    source = dict(projectId=str(source_id), assetId=source_asset)
    # The target must be open in this session, as for a browser upload.
    assert client.put(target + str(uuid4()) + '/copy', json=source).status_code == 409
    projects.open(target_id, client.headers['X-OpenDirector-Session'])
    missing = dict(projectId=str(source_id), assetId=str(uuid4()))
    assert client.put(target + str(uuid4()) + '/copy', json=missing).status_code == 404
    assert client.put(target + str(uuid4()) + '/copy', json={**source, 'path': '/etc/passwd'}).status_code == 422
    assert client.put(target + str(uuid4()) + '/copy', json={**source, 'fingerprint': 'sha256:' + '0' * 64}).status_code == 409
    # A handle used for one source cannot be reused for different content.
    handle = str(uuid4())
    assert client.put(target + handle + '/copy', json=source).status_code == 200
    assert client.put(target + handle + '/copy', json=dict(projectId=str(source_id), assetId=other)).status_code == 409


def test_upload_response_loss_and_request_retry_keep_same_handle(api, monkeypatch):
    from opendirector.infrastructure import creation_uploads
    client, base, _, _ = api
    handle = str(uuid4())
    original = creation_uploads.durable_json
    fired = []
    def lose_response(path, value):
        original(path, value)
        if path.name == 'ready.json' and not fired:
            fired.append(True)
            raise OSError('lost upload response')
    monkeypatch.setattr(creation_uploads, 'durable_json', lose_response)
    url, headers = base + '/uploads/' + handle, {'X-Asset-Name': 'frame.png'}
    assert client.put(url, content=png(), headers=headers).status_code == 503
    assert client.get(url).json()['status'] == 'ready'
    retried = client.put(url, content=png(), headers=headers)
    assert retried.status_code == 200 and retried.json()['id'] == handle
    assert client.put(url, content=b'other', headers={'X-Asset-Name': 'frame.png'}).status_code == 400
    assert client.get(base + '/assets').json() == []


def test_empty_text_and_generic_files_have_safe_content_access(api):
    client, base, _, project_id = api
    body = dict(type='asset.writeText', projectId=str(project_id), commandId=str(uuid4()), payload=dict(name='empty.txt', text=''))
    receipt = client.post(base + '/commands', json=body).json()
    asset_id = receipt['changed'][0]['id']
    url = base + '/assets/' + asset_id + '/content'
    assert client.get(url).status_code == 200 and client.get(url).content == b''
    assert client.get(url, headers={'Range': 'bytes=0-'}).status_code == 416
    _, _, file_id = api_upload(client, base, data=b'<script>example</script>', name='page.html')
    response = client.get(base + '/assets/' + file_id + '/content')
    assert response.headers['content-type'] == 'application/octet-stream'
    assert response.headers['content-disposition'].startswith('attachment;')


def test_an_srt_upload_becomes_a_subtitle_asset(api):
    client, base, _, project_id = api
    lines = '1\n00:00:00,000 --> 00:00:02,000\n你好\n\n'.encode()
    info, _, asset_id = api_upload(client, base, data=lines, name='lines.srt')
    assert info['kind'] == 'text' and info['metadata']['mimeType'] == 'application/x-subrip'
    assert client.get(base + '/assets/' + asset_id + '/content').content == lines


def test_clipboard_image_without_suffix_is_inspected_from_its_bytes(api):
    client, base, _, _ = api
    info, _, asset_id = api_upload(client, base, name='clipboard')
    assert info['kind'] == 'image' and info['metadata']['mimeType'] == 'image/png'
    assert client.get(base + '/assets/' + asset_id + '/content').content == png()


def test_interrupted_http_upload_releases_lock_and_partial_bytes(storage):
    import asyncio

    import httpx
    from starlette.requests import ClientDisconnect
    projects, project_id, session = storage
    handle = uuid4()
    app = create_app(projects.local)
    async def run():
        async def chunks():
            yield png()[:10]
            raise ClientDisconnect()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver',
                headers={'X-OpenDirector-Request': '1', 'X-OpenDirector-Session': session, 'X-Asset-Name': 'frame.png'}) as client:
            with pytest.raises(ClientDisconnect):
                await client.put(f'/api/creation/projects/{project_id}/uploads/{handle}', content=chunks())
    asyncio.run(run())
    folder = upload_directory(projects.state_dir, project_id, handle)
    assert not list(folder.glob('.partial-*')) and not (folder / 'ready.json').exists()
    assert projects.snapshot(project_id).assets == ()
    # The request's handle lock was also released, so the original upload can retry.
    writer = CreationUploads(projects).begin(project_id, handle, session, 'frame.png')
    try:
        writer.write(png())
        assert writer.finish().status == 'ready'
    finally:
        writer.abort()


def age_upload_staging(projects, project_id, handle, age_seconds):
    folder = upload_directory(projects.state_dir, project_id, handle)
    lock = projects.state_dir / f'creation-upload-{project_id}-{handle}.lock'
    if not lock.exists():
        lock.write_bytes(b'')
    stamp = time.time() - age_seconds
    for path in (lock, folder, *folder.iterdir()):
        os.utime(path, (stamp, stamp))
    os.utime(folder, (stamp, stamp))


def test_expired_upload_staging_and_locks_are_swept_on_startup(storage):
    projects, project_id, session = storage
    asset, _, imported = import_asset(storage)
    unused = upload(storage, 'unused.png')
    (upload_directory(projects.state_dir, project_id, unused.id) / '.partial-leftover').write_bytes(b'partial')
    cancelled_handle = uuid4()
    writer = CreationUploads(projects).begin(project_id, cancelled_handle, session, 'cancelled.png')
    writer.write(png()[:10])
    writer.abort()
    assert CreationUploads(projects).cancel(project_id, cancelled_handle, session).status == 'cancelled'
    orphan_handle = uuid4()
    orphan_lock = projects.state_dir / f'creation-upload-{project_id}-{orphan_handle}.lock'
    orphan_lock.write_bytes(b'')
    age_upload_staging(projects, project_id, imported.id, 8 * 86400)
    age_upload_staging(projects, project_id, unused.id, 8 * 86400)
    age_upload_staging(projects, project_id, cancelled_handle, 8 * 86400)
    stamp = time.time() - 8 * 86400
    os.utime(orphan_lock, (stamp, stamp))

    restored = CreationProjects(LocalProjects(projects.local.repository))

    for handle in (imported.id, unused.id, cancelled_handle, orphan_handle):
        assert not upload_directory(projects.state_dir, project_id, handle).exists()
        assert not (projects.state_dir / f'creation-upload-{project_id}-{handle}.lock').exists()
    stream, returned = CreationAssets(restored).open_media(project_id, asset.id)
    with stream:
        assert stream.read() == png()
    assert returned == asset
    assert (project_dir(restored, project_id) / asset.path).is_file()


def test_upload_lock_file_lifecycle_is_owned_by_retention(storage):
    projects, project_id, _ = storage
    handle = uuid4()
    lock = CreationUploads(projects).lock(project_id, handle)
    lock_path = projects.state_dir / f'creation-upload-{project_id}-{handle}.lock'
    with lock:
        assert lock_path.is_file()
    assert lock_path.is_file()


def test_upload_staging_sweep_respects_cross_process_handle_lock(storage):
    projects, project_id, _ = storage
    info = upload(storage, 'cross-process.png')
    age_upload_staging(projects, project_id, info.id, 8 * 86400)
    folder = upload_directory(projects.state_dir, project_id, info.id)
    lock = projects.state_dir / f'creation-upload-{project_id}-{info.id}.lock'

    with held_file_lock(lock):
        CreationProjects(LocalProjects(projects.local.repository))
        assert (folder / 'content').is_file()
        assert lock.is_file()

    CreationProjects(LocalProjects(projects.local.repository))
    assert not folder.exists()
    assert not lock.exists()


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows open-handle sharing semantics')
def test_project_trash_probe_preserves_upload_lock_with_open_content_on_windows(storage):
    projects, project_id, session = storage
    info = upload(storage, 'trash-open.png')
    folder = upload_directory(projects.state_dir, project_id, info.id)
    lock = projects.state_dir / f'creation-upload-{project_id}-{info.id}.lock'
    stamp = time.time() - 8 * 86400
    os.utime(lock, (stamp, stamp))
    before = lock.stat()
    projects.local.release(session)
    trash = parse_command(dict(projectId=project_id, commandId=uuid4(), type='project.trash', payload={},
                               expectedVersions=[dict(objectType='project', id=project_id, revision=1)]))

    with (folder / 'content').open('rb'):
        projects.execute(trash)
        assert (folder / 'content').is_file()
        assert folder.is_dir()
        after = lock.stat()
        assert after.st_ino == before.st_ino
        assert after.st_mtime_ns == before.st_mtime_ns


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows open-handle sharing semantics')
def test_upload_staging_sweep_retains_open_content_on_windows(storage):
    projects, project_id, _ = storage
    info = upload(storage, 'open-content.png')
    age_upload_staging(projects, project_id, info.id, 8 * 86400)
    folder = upload_directory(projects.state_dir, project_id, info.id)
    lock = projects.state_dir / f'creation-upload-{project_id}-{info.id}.lock'
    content = folder / 'content'

    with content.open('rb'):
        CreationProjects(LocalProjects(projects.local.repository))
        assert content.is_file()
        assert folder.is_dir()
        assert lock.is_file()

    age_upload_staging(projects, project_id, info.id, 8 * 86400)
    CreationProjects(LocalProjects(projects.local.repository))
    assert not folder.exists()
    assert not lock.exists()


def test_upload_staging_sweep_respects_active_locks_and_configurable_ttl(storage, monkeypatch):
    projects, project_id, session = storage
    active = upload(storage, 'active.png')
    recent = upload(storage, 'recent.png')
    age_upload_staging(projects, project_id, active.id, 8 * 86400)
    age_upload_staging(projects, project_id, recent.id, 2 * 86400)
    active_lock = CreationUploads(projects).lock(project_id, active.id)
    active_lock.acquire()
    try:
        monkeypatch.delenv('OPENDIRECTOR_CREATION_UPLOAD_RETENTION_DAYS', raising=False)
        CreationProjects(LocalProjects(projects.local.repository))
        assert upload_directory(projects.state_dir, project_id, active.id).exists()
        assert (projects.state_dir / f'creation-upload-{project_id}-{active.id}.lock').exists()
        assert upload_directory(projects.state_dir, project_id, recent.id).exists()
        assert (projects.state_dir / f'creation-upload-{project_id}-{recent.id}.lock').exists()
    finally:
        active_lock.release()

    monkeypatch.setenv('OPENDIRECTOR_CREATION_UPLOAD_RETENTION_DAYS', 'invalid')
    CreationProjects(LocalProjects(projects.local.repository))
    assert upload_directory(projects.state_dir, project_id, recent.id).exists()

    monkeypatch.setenv('OPENDIRECTOR_CREATION_UPLOAD_RETENTION_DAYS', '1')
    CreationProjects(LocalProjects(projects.local.repository))
    for handle in (active.id, recent.id):
        assert not upload_directory(projects.state_dir, project_id, handle).exists()
        assert not (projects.state_dir / f'creation-upload-{project_id}-{handle}.lock').exists()


def test_project_trash_clears_unoccupied_upload_staging_and_locks(storage):
    projects, project_id, session = storage
    ready = upload(storage, 'ready.png')
    cancelled_handle = uuid4()
    writer = CreationUploads(projects).begin(project_id, cancelled_handle, session, 'cancelled.png')
    writer.write(png()[:10])
    writer.abort()
    CreationUploads(projects).cancel(project_id, cancelled_handle, session)
    for handle in (ready.id, cancelled_handle):
        (projects.state_dir / f'creation-upload-{project_id}-{handle}.lock').touch(exist_ok=True)
    projects.local.release(session)
    trash = parse_command(dict(projectId=project_id, commandId=uuid4(), type='project.trash', payload={},
                               expectedVersions=[dict(objectType='project', id=project_id, revision=1)]))
    receipt = projects.execute(trash)
    assert receipt.status == 'noop'
    assert not (projects.state_dir / 'creation-uploads' / str(project_id)).exists()
    assert not list(projects.state_dir.glob(f'creation-upload-{project_id}-*.lock'))


def test_upload_staging_sweep_leaves_an_unremovable_lock_and_continues(storage, monkeypatch):
    projects, project_id, session = storage
    info = upload(storage, 'locked.png')
    age_upload_staging(projects, project_id, info.id, 8 * 86400)
    lock = projects.state_dir / f'creation-upload-{project_id}-{info.id}.lock'
    original = Path.unlink

    def deny_lock(self, *args, **kwargs):
        if self == lock:
            raise PermissionError('lock is open')
        return original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', deny_lock)
        CreationProjects(LocalProjects(projects.local.repository))
        assert not upload_directory(projects.state_dir, project_id, info.id).exists()
        assert lock.exists()
    CreationProjects(LocalProjects(projects.local.repository))
    assert not lock.exists()


def test_upload_staging_sweep_uses_pre_acquire_lock_mtime(storage, monkeypatch):
    from opendirector.infrastructure import creation_uploads_retention

    projects, project_id, _ = storage
    handle = uuid4()
    lock = projects.state_dir / f'creation-upload-{project_id}-{handle}.lock'
    lock.write_bytes(b'')
    stamp = time.time() - 8 * 86400
    os.utime(lock, (stamp, stamp))
    original = creation_uploads_retention._acquire_lock

    def refreshing(path):
        acquired = original(path)
        if acquired is not None and path == lock:
            path.write_bytes(b'')
            os.utime(path, None)
        return acquired

    monkeypatch.setattr(creation_uploads_retention, '_acquire_lock', refreshing)
    CreationProjects(LocalProjects(projects.local.repository))
    assert not lock.exists()


def test_startup_sweep_preserves_staging_referenced_by_pending_commit(storage):
    projects, project_id, session = storage
    info = upload(storage, 'recover.png')
    operation = import_command(project_id, info)

    def crash(stage):
        if stage == 'journaled':
            raise OSError('simulated shutdown')

    projects._checkpoint = crash
    with pytest.raises(OSError):
        projects.execute(operation, session=session)
    assert (projects.intents / f'{project_id}.json').exists()
    age_upload_staging(projects, project_id, info.id, 8 * 86400)
    blocking = projects._publication_lock(project_id)
    blocking.acquire()
    try:
        blocked = CreationProjects(LocalProjects(projects.local.repository))
        folder = upload_directory(projects.state_dir, project_id, info.id)
        assert (folder / 'content').read_bytes() == png()
        assert blocked.snapshot(project_id).assets == ()
    finally:
        blocking.release()

    restored = CreationProjects(LocalProjects(projects.local.repository))
    asset = restored.snapshot(project_id).assets[0]
    stream, returned = CreationAssets(restored).open_media(project_id, asset.id)
    with stream:
        assert stream.read() == png()
    assert returned == asset
    assert restored.receipt(project_id, operation.commandId).status == 'applied'


def test_startup_sweep_preserves_orphan_lock_referenced_by_pending_commit(storage):
    projects, project_id, session = storage
    info = upload(storage, 'orphan.png')
    operation = import_command(project_id, info)

    def crash(stage):
        if stage == 'journaled':
            raise OSError('simulated shutdown')

    projects._checkpoint = crash
    with pytest.raises(OSError):
        projects.execute(operation, session=session)
    folder = upload_directory(projects.state_dir, project_id, info.id)
    shutil.rmtree(folder)
    lock = projects.state_dir / f'creation-upload-{project_id}-{info.id}.lock'
    lock.write_bytes(b'')
    stamp = time.time() - 8 * 86400
    os.utime(lock, (stamp, stamp))
    blocking = projects._publication_lock(project_id)
    blocking.acquire()
    try:
        CreationProjects(LocalProjects(projects.local.repository))
        assert lock.exists()
        assert not folder.exists()
    finally:
        blocking.release()


def test_startup_sweep_preserves_staging_for_invalid_schema_journal(storage):
    projects, project_id, session = storage
    info = upload(storage, 'blocked.png')
    age_upload_staging(projects, project_id, info.id, 8 * 86400)
    (projects.intents / f'{project_id}.json').write_text('[]', encoding='utf-8')

    restored = CreationProjects(LocalProjects(projects.local.repository))

    assert str(project_id) in restored._blocked
    folder = upload_directory(projects.state_dir, project_id, info.id)
    assert (folder / 'content').read_bytes() == png()
    assert (projects.state_dir / f'creation-upload-{project_id}-{info.id}.lock').exists()


def test_startup_sweep_preserves_staging_for_symlink_journal(storage, tmp_path):
    projects, project_id, session = storage
    info = upload(storage, 'linked.png')
    age_upload_staging(projects, project_id, info.id, 8 * 86400)
    target = tmp_path / 'journal.json'
    target.write_text('[]', encoding='utf-8')
    journal = projects.intents / f'{project_id}.json'
    try:
        journal.symlink_to(target)
    except OSError:
        if os.name == 'nt':
            pytest.skip('file symlinks require an optional Windows privilege')
        raise

    restored = CreationProjects(LocalProjects(projects.local.repository))

    assert str(project_id) in restored._blocked
    folder = upload_directory(projects.state_dir, project_id, info.id)
    assert (folder / 'content').read_bytes() == png()
    assert (projects.state_dir / f'creation-upload-{project_id}-{info.id}.lock').exists()


def test_sweep_skips_expiry_when_pending_journal_enumeration_fails(storage, monkeypatch):
    from opendirector.infrastructure import creation_uploads_retention

    projects, project_id, session = storage
    info = upload(storage, 'unreadable-journal-dir.png')
    age_upload_staging(projects, project_id, info.id, 8 * 86400)
    original = creation_uploads_retention.os.scandir

    def deny_intents(path):
        if Path(path) == projects.intents:
            raise PermissionError('journal directory is unreadable')
        return original(path)

    monkeypatch.setattr(creation_uploads_retention.os, 'scandir', deny_intents)
    result = creation_uploads_retention.sweep_expired_uploads(projects.state_dir)

    assert result == {'handles': 0, 'locks': 0}
    folder = upload_directory(projects.state_dir, project_id, info.id)
    assert (folder / 'content').read_bytes() == png()
    assert (projects.state_dir / f'creation-upload-{project_id}-{info.id}.lock').exists()


@pytest.mark.parametrize('kind', ['file', 'symlink'])
def test_sweep_skips_expiry_when_pending_journal_path_is_invalid(storage, tmp_path, kind):
    from opendirector.infrastructure.creation_uploads_retention import sweep_expired_uploads

    projects, project_id, session = storage
    info = upload(storage, f'invalid-journal-{kind}.png')
    age_upload_staging(projects, project_id, info.id, 8 * 86400)
    projects.intents.rmdir()
    if kind == 'file':
        projects.intents.write_text('[]', encoding='utf-8')
    else:
        target = tmp_path / 'intents-target'
        target.mkdir()
        try:
            projects.intents.symlink_to(target, target_is_directory=True)
        except OSError:
            if os.name == 'nt':
                pytest.skip('directory symlinks require an optional Windows privilege')
            raise

    result = sweep_expired_uploads(projects.state_dir)

    assert result == {'handles': 0, 'locks': 0}
    folder = upload_directory(projects.state_dir, project_id, info.id)
    assert (folder / 'content').read_bytes() == png()
    assert (projects.state_dir / f'creation-upload-{project_id}-{info.id}.lock').exists()


def test_sweep_removes_expired_staging_when_pending_journal_dir_absent(storage):
    from opendirector.infrastructure.creation_uploads_retention import sweep_expired_uploads

    projects, project_id, session = storage
    info = upload(storage, 'no-journal-dir.png')
    age_upload_staging(projects, project_id, info.id, 8 * 86400)
    projects.intents.rmdir()

    result = sweep_expired_uploads(projects.state_dir)

    assert result == {'handles': 1, 'locks': 1}
    assert not upload_directory(projects.state_dir, project_id, info.id).exists()
    assert not (projects.state_dir / f'creation-upload-{project_id}-{info.id}.lock').exists()


def test_upload_begin_recreates_project_parent_removed_by_sweep(storage, monkeypatch):
    from opendirector.infrastructure import creation_uploads
    from opendirector.infrastructure.creation_uploads_retention import sweep_expired_uploads

    projects, project_id, session = storage
    root = projects.state_dir / 'creation-uploads'
    original = creation_uploads.sync_directory
    swept = []

    def race(path):
        original(path)
        if path == root and not swept:
            swept.append(path)
            sweep_expired_uploads(projects.state_dir)

    monkeypatch.setattr(creation_uploads, 'sync_directory', race)
    handle = uuid4()
    writer = CreationUploads(projects).begin(project_id, handle, session, 'raced.png')
    try:
        writer.write(png())
        info = writer.finish()
    finally:
        writer.abort()

    assert swept
    assert info.status == 'ready'
    assert upload_directory(projects.state_dir, project_id, handle).is_dir()


def test_cleanup_unreadable_clears_upload_staging_without_media_bindings(storage, monkeypatch):
    from opendirector.infrastructure import creation_projects

    monkeypatch.setattr(creation_projects.recycle, 'remove',
                        lambda path, *, recoverable: shutil.rmtree(path))
    projects, project_id, session = storage
    info = upload(storage, 'unreadable.png')
    lock = projects.state_dir / f'creation-upload-{project_id}-{info.id}.lock'
    lock.touch(exist_ok=True)
    head = projects.head(project_id)
    (project_dir(projects, project_id) / 'commits' / f'{head}.json').write_text('{broken')
    projects.local.release(session)
    assert projects.media_bindings is None

    result = projects.cleanup_unreadable()

    assert len(result['removed']) == 1 and result['failed'] == []
    assert not upload_directory(projects.state_dir, project_id, info.id).exists()
    assert not (projects.state_dir / 'creation-uploads' / str(project_id)).exists()
    assert not lock.exists()


def test_canvas_thumbnail_uses_the_committed_head_but_checks_asset_bytes(storage, monkeypatch):
    projects, pid, _ = storage
    asset, _, _ = import_asset(storage)
    cold = CreationProjects(LocalProjects(projects.local.repository))

    def reject_history(*args, **kwargs):
        pytest.fail('canvas thumbnail waited for ancestry replay')

    monkeypatch.setattr(cold, '_history', reject_history)
    service = CreationAssets(cold)
    value, returned = service.canvas_thumbnail(pid, asset.id)
    with Image.open(BytesIO(value)) as image:
        image.load()
        assert image.format == 'WEBP' and image.size == (13, 7)
    assert returned.fingerprint == asset.fingerprint

    with pytest.raises(ProjectError) as missing:
        service.canvas_thumbnail(pid, uuid4())
    assert missing.value.status == 404

    (project_dir(projects, pid) / asset.path).write_bytes(b'wrong asset bytes')
    with pytest.raises(ProjectError, match='内容已变化'):
        service.canvas_thumbnail(pid, asset.id)


def test_canvas_thumbnail_pins_across_rename_and_retries_external_move(tmp_path_factory):
    for external_move in [True, False]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp('case')
            storage = make_storage_case(tmp_path)
            check_canvas_thumbnail_pins_across_rename_and_retries_external_move(storage, monkeypatch, external_move)


def check_canvas_thumbnail_pins_across_rename_and_retries_external_move(storage, monkeypatch, external_move):
    projects, pid, session = storage
    asset, _, _ = import_asset(storage)
    revision = projects.snapshot(pid).project.revision
    old_path, _ = projects._published_manifest(pid)
    projects.local.release(session)
    service = CreationAssets(CreationProjects(LocalProjects(projects.local.repository)))
    pin = service._pin_asset_file
    checked = []

    def move_then_pin(path, asset):
        checked.append(path)
        if len(checked) == 1:
            if external_move:
                path.rename(path.with_name('Moved Assets'))
            else:
                rename = parse_command(dict(projectId=pid, commandId=uuid4(), type='project.rename',
                    payload={'name': 'Moved Assets'},
                    expectedVersions=[{'objectType': 'project', 'id': pid, 'revision': revision}]))
                assert projects.execute(rename).status == 'applied'
        return pin(path, asset)

    monkeypatch.setattr(service, '_pin_asset_file', move_then_pin)
    _, returned = service.canvas_thumbnail(pid, asset.id)
    current_path, _ = service.projects._published_manifest(pid)
    assert returned.fingerprint == asset.fingerprint
    if external_move:
        assert old_path != current_path
        assert checked == [old_path, current_path]
    else:
        assert projects.snapshot(pid).project.name == 'Moved Assets'
        assert old_path == current_path == projects.root / str(pid)
        assert checked == [old_path]


def test_canvas_thumbnail_does_not_authorize_reading_originals_or_writes_on_a_broken_chain(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    storage = make_storage_case(tmp_path)
    check_canvas_thumbnail_does_not_authorize_reading_originals_or_writes_on_a_broken_chain(storage)
    tmp_path = tmp_path_factory.mktemp('case')
    storage = make_storage_case(tmp_path)
    check_thumbnail_is_bounded_cached_and_revalidates_source(storage)


def check_canvas_thumbnail_does_not_authorize_reading_originals_or_writes_on_a_broken_chain(storage):
    projects, pid, session = storage
    folder, original = projects._published_manifest(pid)
    asset, _, _ = import_asset(storage)
    (folder / 'commits' / f'{original.head}.json').write_bytes(b'invalid ancestor')
    cold = CreationProjects(LocalProjects(projects.local.repository))
    service = CreationAssets(cold)

    assert service.canvas_thumbnail(pid, asset.id)[1].id == asset.id
    with pytest.raises(ProjectError, match='工程提交记录缺失或损坏'):
        service.open_media(pid, asset.id)
    with pytest.raises(ProjectError, match='工程提交记录缺失或损坏'):
        service.thumbnail(pid, asset.id)
    revision = cold.canvas_read_basis(pid)[0].project.revision
    rename = parse_command(dict(projectId=pid, commandId=uuid4(), type='project.rename',
                                payload={'name': 'Must not save'},
                                expectedVersions=[{'objectType': 'project', 'id': pid, 'revision': revision}]))
    with pytest.raises(ProjectError, match='工程提交记录缺失或损坏'):
        cold.execute(rename, session=session)
    assert cold.canvas_read_basis(pid)[0].project.name == 'Assets'


def check_thumbnail_is_bounded_cached_and_revalidates_source(storage):
    projects, pid, _ = storage
    output = BytesIO()
    Image.new('RGB', (1800, 1200), 'orange').save(output, format='PNG')
    asset, _, _ = import_asset(storage, data=output.getvalue())
    service = CreationAssets(projects)
    preview, returned = service.thumbnail(pid, asset.id)
    assert returned == asset
    with Image.open(BytesIO(preview)) as image:
        assert image.format == 'WEBP' and image.size == (480, 320)
    assert service.thumbnail(pid, asset.id)[0] is preview
    (project_dir(projects, pid) / asset.path).write_bytes(b'tampered')
    with pytest.raises(ProjectError, match='内容已变化'):
        service.thumbnail(pid, asset.id)


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires local FFmpeg')
def test_cold_large_video_thumbnail_seeks_without_a_temporary_copy(storage, tmp_path, monkeypatch):
    if os.name == 'nt':
        protocols = subprocess.check_output(['ffmpeg', '-hide_banner', '-protocols'], text=True)
        if 'fd' not in protocols.split():
            pytest.skip('seekable FFmpeg descriptors are unavailable on this Windows build')
    source = tmp_path / 'sample.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=64x48:r=10',
                    '-t', '0.5', '-c:v', 'mpeg4', '-an', str(source)], check=True)
    content = source.read_bytes()
    moov = content.rfind(b'moov') - 4
    assert content.index(b'mdat') < moov
    padding = 32 * 1024 * 1024
    free_box = padding.to_bytes(4, 'big') + b'free' + bytes(padding - 8)
    asset, _, _ = import_asset(storage, 'large.mp4', content[:moov] + free_box + content[moov:])
    projects, pid, _ = storage

    def no_temporary_copy(*args, **kwargs):
        pytest.fail('first poster must not create a temporary video copy')

    monkeypatch.setattr('opendirector.application.library.creation_assets.TemporaryDirectory', no_temporary_copy)
    preview, returned = CreationAssets(projects).thumbnail(pid, asset.id)
    assert returned == asset
    with Image.open(BytesIO(preview)) as image:
        image.load()
        assert image.format == 'WEBP' and image.size == (64, 48)


def test_media_read_basis_cannot_cross_projects(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    storage = make_storage_case(tmp_path)
    check_media_read_basis_cannot_cross_projects(storage)
    tmp_path = tmp_path_factory.mktemp('case')
    storage = make_storage_case(tmp_path)
    check_media_reads_replay_a_chain_once_and_keep_rejecting_a_damaged_ancestor(storage)


def check_media_read_basis_cannot_cross_projects(storage):
    projects, pid, _ = storage
    asset, _, _ = import_asset(storage)
    snapshot = projects.snapshot(pid)
    with pytest.raises(ProjectError, match='不属于'):
        CreationAssets(projects).open_media(uuid4(), asset.id, snapshot=snapshot)


def test_imported_assets_record_the_archive_source_they_came_from():
    """An archive is evidence: it may say the bytes were generated, but the
    claim has to be explicit and cannot leak onto ordinary assets."""
    imported = AssetProvenance(source='imported', importedFrom='generated')
    assert imported.importedFrom == 'generated'
    assert AssetProvenance(source='imported', importedFrom='edited').importedFrom == 'edited'

    # Without the original source the record would be an unexplained import.
    with pytest.raises(ValueError, match='record the source'):
        AssetProvenance(source='imported')
    # Only imported assets may carry an archive source.
    with pytest.raises(ValueError, match='Only imported'):
        AssetProvenance(source='upload', importedFrom='generated')
    # A generated asset still needs real job evidence, not just a claim.
    with pytest.raises(ValueError, match='job and input identity'):
        AssetProvenance(source='generated', importedFrom='generated')


def check_media_reads_replay_a_chain_once_and_keep_rejecting_a_damaged_ancestor(storage):
    from opendirector.infrastructure.creation_commit_log import HISTORY_INDEX_NAME
    projects, project_id, _ = storage
    asset, *_ = import_asset(storage)
    (project_dir(projects, project_id) / HISTORY_INDEX_NAME).unlink(missing_ok=True)
    replays = []
    fresh = CreationProjects(LocalProjects(projects.local.repository))
    fresh._schedule_warm = lambda *args: None
    original_fresh = fresh._history
    fresh._history = lambda *args: (replays.append(1), original_fresh(*args))[1]
    reader = CreationAssets(fresh)
    for _ in range(3):
        stream, _asset = reader.open_media(project_id, asset.id)
        stream.close()
    assert len(replays) == 1
    directory = project_dir(projects, project_id)
    root = directory / 'commits'
    head = json.loads((directory / 'project.json').read_text())['head']
    ancestor = next(path for path in root.iterdir() if path.stem != head)
    ancestor.write_bytes(ancestor.read_bytes().replace(b'Assets', b'Corrupt', 1))
    cold = CreationProjects(LocalProjects(projects.local.repository))
    cold._schedule_warm = lambda *args: None
    with pytest.raises(ProjectError) as damaged:
        CreationAssets(cold).open_media(project_id, asset.id)
    assert damaged.value.code == 'storage_unavailable'


def _sample_mp4(tmp_path, name='sample.mp4'):
    source = tmp_path / name
    subprocess.run([
        'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x96:r=12',
        '-t', '1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
        '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', str(source),
    ], check=True)
    return source.read_bytes()


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires local FFmpeg')
@pytest.mark.parametrize('blocked_encoders', [
    frozenset({'libwebp'}),
    frozenset({'libwebp', 'png'}),
])
def test_video_thumbnail_falls_back_when_ffmpeg_lacks_libwebp(api, tmp_path, monkeypatch, blocked_encoders):
    client, base, _, _ = api
    mp4_bytes = _sample_mp4(tmp_path)
    client.headers['X-Asset-Kind'] = 'video'
    info, _, asset_id = api_upload(client, base, name='sample.mp4', data=mp4_bytes)
    real_run = subprocess.run
    seen_encoders = []

    def simulated_run(cmd, *args, **kwargs):
        if '-c:v' in cmd:
            encoder = cmd[cmd.index('-c:v') + 1]
            seen_encoders.append(encoder)
            if encoder in blocked_encoders:
                raise subprocess.CalledProcessError(
                    1, cmd, output=b'', stderr=f"Unknown encoder '{encoder}'\n".encode(),
                )
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr('opendirector.application.library.creation_assets.subprocess.run', simulated_run)
    response = client.get(f'{base}/assets/{asset_id}/canvas-thumbnail')
    assert response.status_code == 200, response.text
    assert response.headers['content-type'] == 'image/webp'
    with Image.open(BytesIO(response.content)) as image:
        image.load()
        assert image.format == 'WEBP' and image.size == (160, 96)
    assert seen_encoders[0] == 'libwebp'
    assert seen_encoders[-1] not in blocked_encoders
    assert client.get(f'{base}/assets/{asset_id}/thumbnail').content == response.content
    assert client.get(f'{base}/assets/{asset_id}/content').content == mp4_bytes
    assert client.get(f'{base}/assets/{asset_id}').json()['fingerprint'] == info['fingerprint']


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires local FFmpeg')
def test_video_thumbnail_fallback_preserves_timeout_and_resource_limits(storage, tmp_path, monkeypatch):
    projects, pid, _ = storage
    asset, _, _ = import_asset(storage, 'sample.mp4', _sample_mp4(tmp_path))
    real_run = subprocess.run
    recorded = []

    def simulated_run(cmd, *args, **kwargs):
        recorded.append((list(cmd), kwargs.get('timeout')))
        if '-c:v' in cmd and cmd[cmd.index('-c:v') + 1] == 'libwebp':
            raise subprocess.CalledProcessError(1, cmd, output=b'', stderr=b"Unknown encoder 'libwebp'\n")
        return real_run(cmd, *args, **kwargs)

    def no_temporary_copy(*args, **kwargs):
        pytest.fail('POSIX video thumbnail fallback must not create a temporary copy')

    monkeypatch.setattr('opendirector.application.library.creation_assets.subprocess.run', simulated_run)
    if os.name != 'nt':
        monkeypatch.setattr('opendirector.application.library.creation_assets.TemporaryDirectory', no_temporary_copy)
    preview, _ = CreationAssets(projects).canvas_thumbnail(pid, asset.id)
    with Image.open(BytesIO(preview)) as image:
        image.load()
        assert image.format == 'WEBP' and image.size == (160, 96)
    assert len(recorded) == 2
    for cmd, timeout in recorded:
        assert '-nostdin' in cmd
        assert '-threads' in cmd and cmd[cmd.index('-threads') + 1] == '1'
        assert '-filter_threads' in cmd and cmd[cmd.index('-filter_threads') + 1] == '1'
        assert '-protocol_whitelist' in cmd
        assert '-frames:v' in cmd and cmd[cmd.index('-frames:v') + 1] == '1'
        assert timeout is not None and 0 < timeout <= 30


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires local FFmpeg')
def test_video_thumbnail_distinguishes_undecodable_media_from_missing_runtime(api, tmp_path, monkeypatch):
    real_run = subprocess.run
    client, base, _, _ = api
    client.headers['X-Asset-Kind'] = 'video'
    _, _, valid_id = api_upload(client, base, name='valid.mp4', data=_sample_mp4(tmp_path))

    def missing_ffmpeg(cmd, *args, **kwargs):
        raise FileNotFoundError('ffmpeg')

    monkeypatch.setattr('opendirector.application.library.creation_assets.subprocess.run', missing_ffmpeg)
    zh = client.get(f'{base}/assets/{valid_id}/canvas-thumbnail', headers={'Accept-Language': 'zh-CN'})
    en = client.get(f'{base}/assets/{valid_id}/canvas-thumbnail', headers={'Accept-Language': 'en-US'})
    assert zh.status_code == 503 and zh.json()['code'] == 'video_thumbnail_runtime_unavailable'
    assert 'FFmpeg' in zh.json()['detail']
    assert en.status_code == 503 and en.json()['code'] == 'video_thumbnail_runtime_unavailable'
    assert 'ffmpeg' in en.json()['detail'].lower()

    def missing_all_encoders(cmd, *args, **kwargs):
        encoder = cmd[cmd.index('-c:v') + 1]
        raise subprocess.CalledProcessError(1, cmd, output=b'', stderr=f"Unknown encoder '{encoder}'\n".encode())

    monkeypatch.setattr('opendirector.application.library.creation_assets.subprocess.run', missing_all_encoders)
    no_enc = client.get(f'{base}/assets/{valid_id}/canvas-thumbnail', headers={'Accept-Language': 'en-US'})
    assert no_enc.status_code == 503 and no_enc.json()['code'] == 'video_thumbnail_runtime_unavailable'

    def no_libwebp(cmd, *args, **kwargs):
        if '-c:v' in cmd and cmd[cmd.index('-c:v') + 1] == 'libwebp':
            raise subprocess.CalledProcessError(1, cmd, output=b'', stderr=b"Unknown encoder 'libwebp'\n")
        return real_run(cmd, *args, **kwargs)

    from PIL import features as pil_features
    monkeypatch.setattr('opendirector.application.library.creation_assets.subprocess.run', no_libwebp)
    monkeypatch.setattr(pil_features, 'check', lambda feature: False if feature == 'webp' else True)
    no_pil_webp = client.get(f'{base}/assets/{valid_id}/canvas-thumbnail', headers={'Accept-Language': 'en-US'})
    assert no_pil_webp.status_code == 503 and no_pil_webp.json()['code'] == 'video_thumbnail_runtime_unavailable'

    def timed_out(cmd, *args, **kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout=30)

    monkeypatch.setattr('opendirector.application.library.creation_assets.subprocess.run', timed_out)
    zh_to = client.get(f'{base}/assets/{valid_id}/canvas-thumbnail', headers={'Accept-Language': 'zh-CN'})
    en_to = client.get(f'{base}/assets/{valid_id}/canvas-thumbnail', headers={'Accept-Language': 'en-US'})
    assert zh_to.status_code == 504 and zh_to.json()['code'] == 'video_thumbnail_timeout'
    assert '超时' in zh_to.json()['detail']
    assert en_to.status_code == 504 and en_to.json()['code'] == 'video_thumbnail_timeout'
    assert 'timed out' in en_to.json()['detail'].lower()

    monkeypatch.undo()
    corrupt_path = tmp_path / 'corrupt.mp4'
    corrupt_path.write_bytes(b'\x00\x00\x00\x18ftypmp42not-a-valid-video-stream')
    # Bypass upload-time ffprobe by importing a valid video and corrupting its decode in ffmpeg.
    # Also verify a genuine undecodable file directly through _video_thumbnail.
    def corrupt_decode(cmd, *args, **kwargs):
        raise subprocess.CalledProcessError(1, cmd, output=b'', stderr=b'Invalid data found when processing input\n')

    monkeypatch.setattr('opendirector.application.library.creation_assets.subprocess.run', corrupt_decode)
    zh_bad = client.get(f'{base}/assets/{valid_id}/canvas-thumbnail', headers={'Accept-Language': 'zh-CN'})
    en_bad = client.get(f'{base}/assets/{valid_id}/canvas-thumbnail', headers={'Accept-Language': 'en-US'})
    assert zh_bad.status_code == 422 and zh_bad.json()['code'] == 'video_decode'
    assert '无法读取视频素材' in zh_bad.json()['detail']
    assert en_bad.status_code == 422 and en_bad.json()['code'] == 'video_decode'
    assert 'could not be decoded' in en_bad.json()['detail'].lower()

    def no_libwebp_real_corrupt(cmd, *args, **kwargs):
        if '-c:v' in cmd and cmd[cmd.index('-c:v') + 1] == 'libwebp':
            raise subprocess.CalledProcessError(1, cmd, output=b'', stderr=b"Unknown encoder 'libwebp'\n")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr('opendirector.application.library.creation_assets.subprocess.run', no_libwebp_real_corrupt)
    with corrupt_path.open('rb') as bad_stream:
        with pytest.raises(ProjectError) as caught:
            CreationAssets._video_thumbnail(bad_stream)
    assert caught.value.status == 422 and caught.value.code == 'video_decode'


# Asset names

def test_output_name_does_not_append_an_existing_extension():
    for name, suffix, expected in [
        ('原版', 'mp4', '原版.mp4'),
        ('原版.mp4', 'mp4', '原版.mp4'),
        ('原版.mp4.mp4', 'mp4', '原版.mp4'),
        ('女王.JPG.jpg', 'jpg', '女王.jpg'),
        ('notes.v1', 'md', 'notes.v1.md'),
        ('', 'png', '素材.png'),
    ]:
        assert with_extension(name, suffix) == expected
