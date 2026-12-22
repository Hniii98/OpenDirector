"""Accepted linked inputs are immutable and only authorized for the user's operation."""
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from PIL import Image

from opendirector.application.creation.creation_canvas import asset_ref
from opendirector.application.creation.creation_generation import CreationGeneration
from opendirector.application.library.creation_assets import CreationAssets
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.linked_bindings import MediaBindings
from opendirector.infrastructure.model_configs import ModelConfigs
from test_creation_canvas_service import project, media, send, ver
from test_creation_generation_service import Provider

pytestmark = pytest.mark.cpu


@pytest.fixture
def generation_input(project, tmp_path):
    store, pid, session = project
    bindings = store.media_bindings = MediaBindings(store, tmp_path / 'profile')
    configs = ModelConfigs(store.local.repository)
    config = configs.save('image', 'http://127.0.0.1:12345/v1', 'fixture-image', '',
        connection_type='self_hosted', protocol='openai', auth_mode='none', capability_auto_check=False)
    target, spec = media(project, kind='image')
    spec = spec.model_copy(update={'modelConfigId': UUID(config['id']), 'prompt': 'Paint it'})
    assert send(store, pid, 'generationSpec.update', session=session,
                versions=[ver('generation_spec', spec)], spec=spec).status == 'applied'
    path = tmp_path / 'image.png'
    Image.new('RGB', (256, 256), 'blue').save(path)
    kind, metadata, signature = bindings.probe(path)
    record = bindings.verified_record(kind=kind, metadata=metadata,
        fingerprint='sha256:' + sha256(path.read_bytes()).hexdigest())
    cmd = parse_command(dict(type='asset.import', projectId=pid, commandId=uuid4(),
                             payload=dict(uploadHandle=uuid4(), name=path.name, expectedKind=kind)))
    with bindings.registration(cmd, record, path):
        CreationAssets(store).register_linked(cmd, record, session=session)
        assert bindings.activate(pid, cmd.commandId, verified_signature=signature)
    snapshot = store.snapshot(pid)
    asset = snapshot.assets[0]
    receipt = send(store, pid, 'reference.add', session=session,
                   versions=[ver('canvas_item', target), ver('generation_spec', snapshot.generationSpecs[0])],
                   reference=dict(id=uuid4(), projectId=pid, binding='pinned',
                                  source=asset_ref(asset), targetSpecId=spec.id))
    assert receipt.status == 'applied', receipt
    snapshot = store.snapshot(pid)
    target, spec = snapshot.canvasItems[0], snapshot.generationSpecs[0]
    command = parse_command(dict(commandId=uuid4(), projectId=pid, type='generation.submit',
        expectedVersions=[ver('canvas_item', target), ver('generation_spec', spec)],
        payload=dict(specId=spec.id, expectedSpecRevision=spec.revision, originItemId=target.id)))
    return CreationGeneration(store, configs, Provider()), command, path, asset


def test_offline_precheck_and_submit_do_not_consume_command_id(project, generation_input):
    store, pid, session = project
    runner, command, path, asset = generation_input
    path.unlink()
    before = store.snapshot(pid)
    item, = runner.precheck(before, (command.payload.specId,))['items']
    assert not item['ready'] and item['issues'][0]['code'] == 'source_offline'
    with pytest.raises(ProjectError) as error:
        runner.prepare(command, session=session)
    assert error.value.code == 'source_offline'
    assert store.replay(command) is None and store.snapshot(pid) == before
    assert not runner.provider.calls


def test_submit_freezes_verified_input_outside_lock_and_rechecks_authorization(project, generation_input):
    store, pid, session = project
    runner, command, path, asset = generation_input
    before = path.read_bytes()
    seen = []

    def prepare_inputs(project_id, task, config):
        assert not store._publication_lock(pid).is_locked
        content, metadata = runner.store.asset(project_id, str(asset.id))
        assert content == before and metadata['fingerprint'] == asset.fingerprint
        seen.append(content)

    runner.provider.prepare_inputs = prepare_inputs
    item, = runner.precheck(store.snapshot(pid), (command.payload.specId,))['items']
    assert item['ready'], item
    with pytest.raises(ProjectError) as denied:
        runner.prepare(command, session=session)
    assert denied.value.code == 'media_consent_required'
    assert not store.snapshot(pid).jobs and not store.replay(command)
    scope = runner.media_scope(command)
    assert str(path.parent) not in str(scope)
    runner.media_inputs.confirm(session, command, scope)
    accepted = runner.prepare(command, session=session)
    assert accepted.status == 'accepted', accepted
    job, = store.snapshot(pid).jobs
    path.unlink()
    assert runner.prepare(command, session=session) == accepted
    assert len(seen) == 2
    with runner.media_inputs.execution(job, runner.configs.resolve(str(job.inputSnapshot.model.modelConfigId), 'image')):
        data, _ = runner.store.asset(pid, asset.id)
        assert data == before
    restarted = CreationGeneration(store, runner.configs, Provider())
    with pytest.raises(ProjectError) as denied:
        with restarted.media_inputs.execution(job, runner.configs.resolve(str(job.inputSnapshot.model.modelConfigId), 'image')):
            pytest.fail('restart silently renewed consent')
    assert denied.value.code == 'media_consent_required'


def test_queued_pipeline_retains_link_scope_after_consolidation_and_restart(project, generation_input):
    from opendirector.application.creation.creation_pipeline import PipelineExecutor
    from opendirector.domain.creation.commands import command_fingerprint

    store, pid, session = project
    runner, submit, path, asset = generation_input
    pipelines = runner.pipelines = PipelineExecutor(store, runner, runner.configs)
    start = parse_command(dict(commandId=uuid4(), projectId=pid, type='pipeline.start',
        payload=dict(scope=dict(kind='selection', itemIds=[submit.payload.originItemId]), cachePolicy='force_all')))
    scope = runner.disclosure(start)
    runner.media_inputs.confirm(session, start, scope)
    record = pipelines._accept_start(pid, start.payload, start.commandId, session, command_fingerprint(start))
    assert record['linkedInputs'] == scope
    assert not store.snapshot(pid).jobs
    assert str(path.parent) not in str(record)
    binding = store.media_bindings.binding(pid, asset.id)
    store.media_bindings.operations.consolidate(pid, asset.id, binding.command_id, 1, uuid4(), session)
    path.unlink()
    restored = CreationGeneration(store, runner.configs, Provider())
    other = PipelineExecutor(store, restored, runner.configs)
    recovered = other._read(other._path(pid, start.commandId))
    retained = recovered['linkedInputs'][str(submit.payload.originItemId)]
    assert not runner.media_scope(submit)
    with pytest.raises(ProjectError) as error:
        restored.media_inputs.authorize_step(start.commandId, submit, retained)
    assert error.value.code == 'media_consent_required'
    runner.media_inputs.authorize_step(start.commandId, submit, retained)
    assert runner.prepare(submit, source='background', retained_media=retained).status == 'accepted'


def test_verification_wait_never_queues_an_implicit_submission(project, generation_input, monkeypatch):
    import os
    from threading import Event

    store, pid, session = project
    runner, command, path, asset = generation_input
    bindings = store.media_bindings
    started, finish = Event(), Event()
    called = []
    verify = bindings._verify

    def hold(*args):
        called.append(True)
        started.set()
        assert finish.wait(15)
        verify(*args)

    monkeypatch.setattr(bindings, '_verify', hold)
    previous = path.stat()
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1000000000))
    try:
        item, = runner.precheck(store.snapshot(pid), (command.payload.specId,))['items']
        assert not item['ready'] and item['issues'][0]['code'] == 'media_verifying'
        assert item['issues'][0]['assetId'] == str(asset.id)
        assert started.wait(5)
        status, = bindings.status(pid)
        assert status['status'] == 'verifying' and status['bytesRead'] == 0
        with pytest.raises(ProjectError) as blocked:
            runner.prepare(command, session=session)
        assert blocked.value.code == 'media_verifying'
        assert store.replay(command) is None
        _, future = next(iter(bindings._inflight.values()))
    finally:
        finish.set()
    future.result(timeout=5)
    assert bindings.status(pid)[0]['status'] == 'online'
    assert called == [True] and not runner.provider.calls and not store.snapshot(pid).jobs
    scope = runner.media_scope(command)
    runner.media_inputs.confirm(session, command, scope)
    assert runner.prepare(command, session=session).status == 'accepted'
    assert called == [True]


def test_missing_freeze_after_consolidation_never_dispatches(project, generation_input):
    import asyncio
    store, pid, session = project
    runner, command, path, asset = generation_input
    runner.media_inputs.confirm(session, command, runner.media_scope(command))
    assert runner.prepare(command, session=session).status == 'accepted'
    job, = store.snapshot(pid).jobs
    binding = store.media_bindings.binding(pid, asset.id)
    store.media_bindings.operations.consolidate(pid, asset.id, binding.command_id, 1, uuid4(), session)
    runner.media_inputs.discard(runner.media_inputs._folder(pid, job.id))
    restarted = CreationGeneration(store, runner.configs, Provider())
    restarted.provider.finish.set()
    asyncio.run(restarted.recover(str(pid), str(job.id), wait=True))
    current, = store.snapshot(pid).jobs
    assert not restarted.provider.calls
    assert current.status == 'interrupted' and not current.resumeAllowed
    with pytest.raises(ProjectError):
        asyncio.run(restarted.recover(str(pid), str(job.id), explicit=True, wait=True))


def test_original_submission_can_renew_consent_but_pipeline_cannot_replace_it(project, generation_input):
    import asyncio
    from opendirector.application.creation.creation_pipeline import PipelineExecutor

    store, pid, session = project
    runner, command, path, asset = generation_input
    runner.media_inputs.confirm(session, command, runner.media_scope(command))
    assert runner.prepare(command, session=session).status == 'accepted'
    job, = store.snapshot(pid).jobs
    restarted = CreationGeneration(store, runner.configs, Provider())
    asyncio.run(restarted.recover(str(pid), str(job.id), wait=True))
    paused, = store.snapshot(pid).jobs
    assert paused.status == 'interrupted' and paused.recovery == 'submit' and paused.resumeAllowed
    assert paused.errorDetails.providerCode == 'media_consent_required'
    assert not restarted.provider.calls
    step = dict(status='failed', command=command.model_dump(mode='json'))
    PipelineExecutor(store, restarted, runner.configs)._reconcile_retry(dict(projectId=str(pid), steps=[step]))
    assert step['jobId'] == str(job.id) and step['status'] == 'pending'
    recover = parse_command(dict(commandId=uuid4(), projectId=pid, type='job.recover',
        expectedVersions=[ver('job', paused)], payload=dict(jobId=job.id)))
    with pytest.raises(ProjectError) as error:
        asyncio.run(restarted.execute(recover, session=session))
    assert error.value.code == 'media_consent_required' and not store.replay(recover)
    restarted.media_inputs.confirm(session, recover, restarted.disclosure(recover))
    restarted.provider.finish.set()

    async def resume():
        await restarted.execute(recover, session=session)
        await restarted.jobs[str(job.id)].future

    asyncio.run(resume())
    assert len(restarted.provider.calls) == 1 and len(store.snapshot(pid).jobs) == 1


def test_cancel_queued_input_removes_only_its_frozen_bytes_and_consent(project, generation_input):
    import asyncio
    store, pid, session = project
    runner, command, path, asset = generation_input
    runner.media_inputs.confirm(session, command, runner.media_scope(command))
    assert runner.prepare(command, session=session).status == 'accepted'
    job, = store.snapshot(pid).jobs
    cancel = parse_command(dict(commandId=uuid4(), projectId=pid, type='job.cancel',
        expectedVersions=[ver('job', job)], payload=dict(jobId=job.id)))
    assert asyncio.run(runner.execute(cancel, session=session)).status == 'applied'
    assert not runner.media_inputs._folder(pid, job.id).exists()
    assert (pid, job.id) not in runner.media_inputs.authorizations and path.exists()


def test_linked_dispatch_failure_cannot_resubmit_on_receipt_replay(project, generation_input, monkeypatch):
    import asyncio
    store, pid, session = project
    runner, command, _, _ = generation_input
    runner.media_inputs.confirm(session, command, runner.media_scope(command))

    async def fail_dispatch(*args, **kwargs):
        raise OSError('dispatch unavailable')

    async def submit():
        with monkeypatch.context() as patch:
            patch.setattr(runner, 'recover', fail_dispatch)
            receipt = await runner.execute(command, session=session)
        assert receipt.status == 'accepted'
        job, = store.snapshot(pid).jobs
        assert job.status == 'interrupted' and job.resumeAllowed and job.errorDetails.stage == 'prepare'
        assert await runner.execute(command, session=session) == receipt
        assert not runner.jobs and not runner.provider.calls

    asyncio.run(submit())


def test_linked_batch_pins_every_job_before_dispatch_and_replay(project, generation_input):
    import asyncio
    store, pid, session = project
    runner, command, path, asset = generation_input
    command = command.model_copy(update={'payload': command.payload.model_copy(
        update={'batchId': uuid4(), 'batchCount': 2})})
    runner.media_inputs.confirm(session, command, runner.media_scope(command))
    receipt = runner.prepare(command, session=session)
    assert receipt.status == 'accepted' and len(receipt.jobIds) == 2
    original = path.read_bytes()
    path.unlink()
    for job in store.snapshot(pid).jobs:
        assert (runner.media_inputs._folder(pid, job.id) / str(asset.id)).read_bytes() == original
        assert (pid, job.id) in runner.media_inputs.authorizations

    async def dispatch():
        runner.provider.finish.set()
        assert await runner.execute(command, session=session) == receipt
        for job_id in receipt.jobIds:
            await runner.wait_for_job(pid, job_id)
        assert await runner.execute(command, session=session) == receipt
        await runner.close()

    asyncio.run(dispatch())
    assert len(runner.provider.calls) == 2


@pytest.mark.parametrize('caller', ['agent', 'cli'])
def test_agent_requires_trusted_confirmation_of_exact_generation(project, generation_input, caller):
    import asyncio
    store, pid, session = project
    runner, command, _, asset = generation_input
    asked = []

    async def confirm(scope):
        asked.append(scope)
        return len(asked) == 2

    runner.confirm_media = confirm
    runner.provider.finish.set()
    if caller == 'cli':
        store.local.release(session)
        store.open(pid, session, kind='cli')
    source = 'ui' if caller == 'cli' else caller

    async def submit():
        with pytest.raises(ProjectError) as error:
            await runner.execute(command, session=session, source=source)
        assert error.value.code == 'media_consent_required'
        assert not runner.provider.calls and not store.replay(command)
        receipt = await runner.execute(command, session=session, source=source)
        assert receipt.status == 'accepted'
        await runner.jobs[str(receipt.jobIds[0])].future
        assert await runner.execute(command, session=session, source=source) == receipt

    asyncio.run(submit())
    assert len(asked) == 2 and asked[0] == asked[1]
    assert asked[1]['inputs'][0]['assetId'] == str(asset.id)
    assert len(runner.provider.calls) == 1


def test_pipeline_retry_rejects_submit_interruption_without_error_details(project, generation_input):
    import asyncio
    from opendirector.application.creation.creation_pipeline import PipelineExecutor
    from test_pipeline import _wait_pipeline

    store, pid, session = project
    runner, command, _, _ = generation_input
    pipelines = runner.pipelines = PipelineExecutor(store, runner, runner.configs)

    async def interrupt(config, task, submitted):
        runner.provider.calls.append(task)
        raise asyncio.CancelledError()

    async def run():
        runner.provider.generate = interrupt
        start = parse_command(dict(type='pipeline.start', projectId=pid, commandId=uuid4(),
            payload=dict(scope=dict(kind='selection', itemIds=[command.payload.originItemId]), cachePolicy='force_all')))
        runner.media_inputs.confirm(session, start, runner.disclosure(start))
        try:
            await runner.execute(start, session=session)
            failed = await _wait_pipeline(pipelines, pid, start.commandId)
            assert failed['status'] == 'failed'
            job, = store.snapshot(pid).jobs
            assert (job.phase, job.recovery, job.resumeAllowed, job.errorDetails) == ('submit', 'review', False, None)
            retry = parse_command(dict(type='pipeline.retry', projectId=pid, commandId=uuid4(),
                                       payload=dict(executionId=start.commandId)))
            runner.media_inputs.confirm(session, retry, runner.disclosure(retry))
            with pytest.raises(ProjectError) as denied:
                await runner.execute(retry, session=session)
            assert denied.value.code == 'pipeline_invalid_state'
            saved = pipelines._read(pipelines._path(pid, start.commandId))
            assert saved['steps'][0]['attempt'] == 1 and len(runner.provider.calls) == 1
            assert [j.id for j in store.snapshot(pid).jobs] == [job.id]
        finally:
            await pipelines.close()
            await runner.close()
    asyncio.run(run())


def test_desktop_pipeline_can_resolve_new_upstream_outputs(project, tmp_path):
    import asyncio
    from test_pipeline import _make_text_node, _link, _make_runtime, _wait_pipeline, StubProvider
    store, pid, session = project
    store.media_bindings = MediaBindings(store, tmp_path / 'profile')

    async def run():
        provider = StubProvider()
        generation, pipelines, config = _make_runtime(project, provider)
        await generation.start()
        await pipelines.start()
        try:
            source, _ = _make_text_node(project, config, 'source')
            merge, spec = _make_text_node(project, config, 'merge')
            _link(project, source, merge, spec)
            cmd = parse_command(dict(type='pipeline.start', projectId=pid, commandId=uuid4(),
                payload=dict(scope=dict(kind='selection', itemIds=[source.id, merge.id]))))
            await generation.execute(cmd, session=session)
            result = await _wait_pipeline(pipelines, pid, cmd.commandId)
            assert result['status'] == 'succeeded', result
            assert provider.calls == ['source', 'merge']
        finally:
            await pipelines.close()
            await generation.close()
    asyncio.run(run())


def test_unrelated_job_during_freeze_is_preserved(project, generation_input, monkeypatch):
    store, pid, session = project
    runner, command, _, _ = generation_input
    config = runner.configs.save('video', 'http://127.0.0.1:12345/v1', 'standard-video-fixture', '',
        connection_type='self_hosted', protocol='vllm_omni', auth_mode='none', video_adapter='standard',
        video_capabilities={'outputs': [{'resolution': '480P', 'width': 832, 'height': 480, 'durations': [5]}],
                            'defaultResolution': '480P', 'defaultDuration': 5, 'dimensionStep': 2})
    item, spec = media(project, 'video', purpose='generation')
    spec = spec.model_copy(update={'prompt': 'A blue sky', 'modelConfigId': UUID(config['id']),
        'parameters': spec.parameters.model_copy(update={'videoMode': 'reference', 'resolution': '480P'})})
    assert send(store, pid, 'generationSpec.update', session=session,
                versions=[ver('generation_spec', spec)], spec=spec).status == 'applied'
    spec = next(s for s in store.snapshot(pid).generationSpecs if s.id == spec.id)
    sibling = parse_command(dict(commandId=uuid4(), projectId=pid, type='generation.submit',
        expectedVersions=[ver('canvas_item', item), ver('generation_spec', spec)],
        payload=dict(specId=spec.id, expectedSpecRevision=spec.revision, originItemId=item.id)))
    runner.media_inputs.confirm(session, command, runner.media_scope(command))
    copy = CreationAssets.copy_input
    jobs = []

    def submit_sibling(*args, **kwargs):
        result = copy(*args, **kwargs)
        assert runner.prepare(sibling, session=session).status == 'accepted'
        jobs.extend(store.snapshot(pid).jobs)
        return result

    monkeypatch.setattr(CreationAssets, 'copy_input', submit_sibling)
    receipt = runner.prepare(command, session=session)
    assert receipt.status == 'accepted'
    assert runner.prepare(command, session=session) == receipt
    other, accepted = store.snapshot(pid).jobs
    assert jobs == [other] and accepted.id == receipt.jobIds[0]
    assert store.replay(sibling).jobIds == (other.id,)


def test_same_spec_submission_during_freeze_still_conflicts(project, generation_input, monkeypatch):
    store, pid, session = project
    runner, command, _, _ = generation_input
    sibling = command.model_copy(update={'commandId': uuid4()})
    for request in (command, sibling):
        runner.media_inputs.confirm(session, request, runner.media_scope(request))
    copy = CreationAssets.copy_input

    def submit_sibling(*args, **kwargs):
        result = copy(*args, **kwargs)
        monkeypatch.setattr(CreationAssets, 'copy_input', copy)
        assert runner.prepare(sibling, session=session).status == 'accepted'
        return result

    monkeypatch.setattr(CreationAssets, 'copy_input', submit_sibling)
    with pytest.raises(ProjectError) as error:
        runner.prepare(command, session=session)
    assert error.value.code == 'revision_conflict'
    assert store.replay(command) is None
    assert len(store.snapshot(pid).jobs) == 1
