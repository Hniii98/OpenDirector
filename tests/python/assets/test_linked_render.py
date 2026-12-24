"""The client can read only the objects verified for this render."""
import os
import subprocess
from threading import Event
from uuid import uuid4

import pytest

from opendirector.application.creation.creation_canvas import asset_ref
from opendirector.application.library.linked_imports import LinkedImports
from opendirector.application.media_tools.creation_tool_assets import CreationToolAssets
from opendirector.domain.creation.assets import AssetProvenance
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.linked_bindings import MediaBindings
from test_linked_reads import published
from test_linked_registration import command, linked


pytestmark = pytest.mark.cpu


@pytest.fixture
def timeline(published, monkeypatch):
    if os.name != 'nt':
        monkeypatch.setattr(MediaBindings, '_is_pinned_drive', staticmethod(lambda _path: True))
    service, session, asset, source, _ = published
    store, pid = service.projects, asset.projectId
    document = dict(id=uuid4(), projectId=pid, kind='timeline', data=dict(width=64, height=64, fps=24,
        tracks=[dict(id='visual', title='Visual', kind='visual', clips=[
            dict(id='clip', inPoint=0, outPoint=2, resource=dict(asset=asset_ref(asset), title='Source'))])]))
    batch = command(pid, 'creation.batch', operations=[
        dict(type='editor.create', payload=dict(document=document)),
        dict(type='canvas.show', payload=dict(item=dict(id=uuid4(), projectId=pid, kind='timeline',
            binding=dict(role='editor', objectRef=dict(id=document['id'], kind='timeline')))))])
    assert store.execute(batch, session=session).status == 'applied'
    imports = LinkedImports(store, lambda *args: None)
    renders = imports.bindings.renders
    try:
        yield renders, (pid, session, uuid4()), document['id'], asset, source
    finally:
        imports.close()


def start(renders, key, editor_id):
    renders.begin(key, editor_id, 1)
    renders._get(key).future.result(timeout=10)
    return renders.status(key)


def test_overwritten_same_signature_fails_e2_even_with_preview_cache(timeline):
    renders, key, editor_id, asset, source = timeline
    original = source.stat()
    source.write_bytes(b'!' * original.st_size)
    os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
    with pytest.raises(ProjectError) as error:
        start(renders, key, editor_id)
    assert error.value.code == 'content_changed'
    source.unlink()


def test_pinned_ranges_and_revocation(timeline):
    renders, key, editor_id, asset, source = timeline
    data = source.read_bytes()
    assert start(renders, key, editor_id) == dict(status='ready', sizes={str(asset.id): len(data)})
    if os.name == 'nt':
        with pytest.raises(PermissionError):
            source.write_bytes(b'blocked')
    a, _ = renders.reader(key, asset.id)
    b, _ = renders.reader(key, asset.id)
    b.seek(len(data) - 3)
    assert a.read(3) == data[:3] and b.read(3) == data[-3:] and a.read(4) == data[3:7]
    with pytest.raises(ProjectError):
        renders.reader((key[0], str(uuid4()), key[2]), asset.id)
    db = renders.projects.media_bindings
    binding = db.binding(key[0], asset.id)
    db.forget(key[0], asset.id, binding.command_id, binding.binding_version)
    with pytest.raises(ProjectError):
        a.read(1)
    with pytest.raises(ProjectError):
        renders.finish(key)
    source.unlink()


def test_cancel_closes_handles_even_after_verification(timeline):
    renders, key, editor_id, asset, source = timeline
    start(renders, key, editor_id)
    renders.release(key=key)
    source.unlink()
    with pytest.raises(ProjectError):
        renders.reader(key, asset.id)


def test_publish_requires_e2_reads_pinned_input_and_replays(timeline):
    renders, key, editor_id, asset, source = timeline
    store = renders.projects
    pid, session, operation = key
    original = source.read_bytes()
    start(renders, key, editor_id)
    reader, _ = renders.reader(key, asset.id)
    assert reader.read(len(original)) == original
    renders.finish(key)
    assert renders.active_count() == 0
    with pytest.raises(ProjectError):
        renders.reader(key, asset.id)
    data = subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:s=64x64:r=24',
        '-t', '2', '-threads', '1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
        '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', 'pipe:1'], check=True, capture_output=True).stdout
    tools = CreationToolAssets(store)
    row = tools.import_file(pid, uuid4(), 'out.mp4', data, session, provenance=AssetProvenance(source='upload'))
    output = tools.assets.get(pid, row['id'])
    snapshot = store.snapshot(pid)
    doc, item = snapshot.editorDocuments[0], snapshot.canvasItems[0]
    versions = [dict(objectType=kind, id=obj.id, revision=obj.revision) for kind, obj in
                [('canvas_item', item), ('editor_document', doc), ('asset', output)]]
    payload = dict(itemId=item.id, editorId=doc.id, asset=asset_ref(output), outputId=uuid4(), title='Rendered')
    cmd = parse_command(dict(commandId=operation, projectId=pid, type='timeline.publishRender',
                             expectedVersions=versions, payload=payload))
    with pytest.raises(ProjectError):
        store.execute(cmd, session=session, source='agent')
    renders.attach(key, asset_ref(output))
    renders.attach(key, asset_ref(output))
    receipt = store.execute(cmd, session=session, source='agent')
    assert receipt.status == 'applied', receipt
    assert key not in renders.active
    assert renders.active_count() == 0
    source.unlink()
    assert store.execute(cmd, session=session, source='agent') == receipt
    assert tools.assets.get(pid, output.id).provenance.sources == (asset_ref(asset),)


def test_publish_without_render_record_fails_closed_for_linked_timeline(timeline):
    renders, key, editor_id, asset, source = timeline
    store = renders.projects
    pid, session, _ = key
    data = subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:s=64x64:r=24',
        '-t', '2', '-threads', '1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
        '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', 'pipe:1'], check=True, capture_output=True).stdout
    tools = CreationToolAssets(store)
    row = tools.import_file(pid, uuid4(), 'out.mp4', data, session, provenance=AssetProvenance(source='upload'))
    output = tools.assets.get(pid, row['id'])
    snapshot = store.snapshot(pid)
    doc, item = snapshot.editorDocuments[0], snapshot.canvasItems[0]
    versions = [dict(objectType=kind, id=obj.id, revision=obj.revision) for kind, obj in
                [('canvas_item', item), ('editor_document', doc), ('asset', output)]]
    cmd = parse_command(dict(commandId=uuid4(), projectId=pid, type='timeline.publishRender',
                             expectedVersions=versions,
                             payload=dict(itemId=item.id, editorId=doc.id, asset=asset_ref(output),
                                          outputId=uuid4(), title='Unverified')))
    with pytest.raises(ProjectError) as error:
        store.execute(cmd, session=session, source='agent')
    assert error.value.code == 'render_stale'


def test_single_pass_verification_reports_progress_and_cancels_cleanly(timeline, monkeypatch):
    from opendirector.infrastructure import linked_bindings

    renders, key, editor_id, asset, source = timeline
    started, proceed = Event(), Event()
    original = linked_bindings.stream_identity
    calls = []

    def hold(stream, *, check):
        calls.append(1)
        check()
        started.set()
        assert proceed.wait(10)
        return original(stream, check=check)

    monkeypatch.setattr(linked_bindings, 'stream_identity', hold)
    renders.begin(key, editor_id, 1)
    task = renders._get(key)
    try:
        assert started.wait(5)
        assert renders.active_count() == 1
        renders.release(key=key)
        assert not task.streams
    finally:
        proceed.set()
    with pytest.raises(ProjectError) as error:
        task.future.result(timeout=5)
    assert error.value.code == 'render_stale'
    assert len(calls) == 1
    assert not renders.projects.media_bindings._verification_errors
    renders.close()
    assert renders.active_count() == 0
    source.unlink()


def test_single_pass_hashes_only_once(timeline, monkeypatch):
    from opendirector.infrastructure import linked_bindings

    renders, key, editor_id, asset, source = timeline
    original = linked_bindings.stream_identity
    calls = []

    def count(stream, *, check):
        calls.append(1)
        return original(stream, check=check)

    monkeypatch.setattr(linked_bindings, 'stream_identity', count)
    result = start(renders, key, editor_id)
    assert result == dict(status='ready', sizes={str(asset.id): source.stat().st_size})
    assert len(calls) == 1
    assert renders._get(key).progress == source.stat().st_size


def test_release_during_snapshot_cannot_resurrect_render(timeline, monkeypatch):
    renders, key, editor_id, _, source = timeline
    snapshot = renders.projects.snapshot

    def cancel_before_registration(pid):
        renders.release(key=key)
        return snapshot(pid)

    monkeypatch.setattr(renders.projects, 'snapshot', cancel_before_registration)
    with pytest.raises(ProjectError):
        renders.begin(key, editor_id, 1)
    assert not renders.active and not renders.starting
    source.unlink()


@pytest.mark.parametrize('during_read', [False, True])
def test_takeover_revokes_existing_range_and_releases_file(timeline, monkeypatch, during_read):
    renders, key, editor_id, asset, source = timeline
    start(renders, key, editor_id)
    reader, _ = renders.reader(key, asset.id)
    assert reader.read(1) == source.read_bytes()[:1]
    stream = renders._get(key).streams[asset.id]
    read = stream.read

    def take_over(size):
        assert during_read, 'read after takeover'
        data = read(size)
        renders.projects.take_edit_ownership(key[0], str(uuid4()))
        return data

    monkeypatch.setattr(stream, 'read', take_over)
    if not during_read:
        renders.projects.take_edit_ownership(key[0], str(uuid4()))
    with pytest.raises(ProjectError) as lost:
        reader.read(1)
    assert lost.value.code == 'session_expired'
    with pytest.raises(ProjectError):
        renders.finish(key)
    source.unlink()


def test_cancelling_queued_verification_clears_active_count_and_unblocks_close(timeline):
    renders, key, editor_id, _, source = timeline
    pool = renders.projects.media_bindings.verifiers
    gate = Event()
    started = [Event() for _ in range(pool._max_workers)]

    def hold(event):
        event.set()
        gate.wait(10)

    blockers = [pool.submit(hold, event) for event in started]
    try:
        for event in started:
            assert event.wait(5)
        renders.begin(key, editor_id, 1)
        assert renders.active_count() == 1
        renders.release(key=key)
        assert renders.active_count() == 0
    finally:
        gate.set()
        for blocker in blockers:
            blocker.result(timeout=5)
    renders.close()
    assert renders.active_count() == 0
    source.unlink()


@pytest.mark.parametrize('failed', [False, True])
def test_precompleted_verifier_future_does_not_deadlock(timeline, monkeypatch, failed):
    from concurrent.futures import Future

    renders, key, editor_id, asset, source = timeline
    pool = renders.projects.media_bindings.verifiers

    def submit_done(fn, *args, **kwargs):
        future = Future()
        if failed:
            future.set_exception(ProjectError('missing media', 409, code='content_changed'))
        else:
            future.set_result(fn(*args, **kwargs))
        return future

    monkeypatch.setattr(pool, 'submit', submit_done)
    if failed:
        with pytest.raises(ProjectError) as error:
            renders.begin(key, editor_id, 1)
        assert error.value.code == 'content_changed'
    else:
        status = renders.begin(key, editor_id, 1)
        assert status == dict(status='ready', sizes={str(asset.id): source.stat().st_size})
    assert not renders._running
    renders.release(key=key)
    renders.close()
    assert renders.active_count() == 0
    source.unlink()


def test_rebegin_same_key_while_prior_worker_unwinding_tracks_both_workers(timeline, monkeypatch):
    from threading import Thread
    import time
    from opendirector.infrastructure import linked_bindings

    renders, key, editor_id, _, source = timeline
    first_started, first_proceed = Event(), Event()
    second_started, second_proceed = Event(), Event()
    original = linked_bindings.stream_identity
    calls = 0

    def hold(stream, *, check):
        nonlocal calls
        calls += 1
        index = calls
        if index == 1:
            first_started.set()
            assert first_proceed.wait(10)
        else:
            second_started.set()
            assert second_proceed.wait(10)
        return original(stream, check=check)

    monkeypatch.setattr(linked_bindings, 'stream_identity', hold)
    renders.begin(key, editor_id, 1)
    first = renders._get(key)
    closed = Event()
    try:
        assert first_started.wait(5)
        renders.release(key=key)
        renders.begin(key, editor_id, 1)
        second = renders._get(key)
        assert second is not first
        assert second_started.wait(5)
        assert len(renders._running) == 2

        first_proceed.set()
        with pytest.raises(ProjectError):
            first.future.result(timeout=5)
        deadline = time.monotonic() + 5.0
        while first.worker in renders._running and time.monotonic() < deadline:
            time.sleep(0.01)
        assert second.worker in renders._running
        assert renders.active_count() == 1

        closer = Thread(target=lambda: (renders.close(), closed.set()), daemon=True)
        closer.start()
        deadline = time.monotonic() + 5.0
        while not second.cancelled.is_set() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert second.cancelled.is_set()
        time.sleep(0.05)
        assert closer.is_alive() and not closed.is_set()
    finally:
        first_proceed.set()
        second_proceed.set()
    with pytest.raises(ProjectError):
        second.future.result(timeout=5)
    closer.join(timeout=5)
    assert closed.is_set()
    assert not renders._running
    assert renders.active_count() == 0
    source.unlink()


def test_begin_during_and_after_close_is_rejected(timeline, monkeypatch):
    from threading import Thread
    import time
    from opendirector.infrastructure import linked_bindings

    renders, key, editor_id, _, source = timeline
    started, proceed = Event(), Event()
    original = linked_bindings.stream_identity

    def hold(stream, *, check):
        started.set()
        assert proceed.wait(10)
        return original(stream, check=check)

    monkeypatch.setattr(linked_bindings, 'stream_identity', hold)
    renders.begin(key, editor_id, 1)
    first = renders._get(key)
    closer = Thread(target=renders.close, daemon=True)
    try:
        assert started.wait(5)
        closer.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with renders.lock:
                if renders.closed:
                    break
            time.sleep(0.01)
        with renders.lock:
            assert renders.closed
        with pytest.raises(ProjectError) as during:
            renders.begin((key[0], key[1], uuid4()), editor_id, 1)
        assert during.value.code == 'render_stale'
        assert not renders.active and not renders.starting
    finally:
        proceed.set()
    with pytest.raises(ProjectError):
        first.future.result(timeout=5)
    closer.join(timeout=5)
    assert not closer.is_alive()
    with pytest.raises(ProjectError) as after:
        renders.begin((key[0], key[1], uuid4()), editor_id, 1)
    assert after.value.code == 'render_stale'
    assert renders.active_count() == 0
    assert not renders.active and not renders.starting and not renders._running
    source.unlink()
