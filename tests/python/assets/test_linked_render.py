"""The client can read only the objects verified for this render."""
import os
import subprocess
from uuid import uuid4

import pytest

from opendirector.application.creation.creation_canvas import asset_ref
from opendirector.application.library.linked_imports import LinkedImports
from opendirector.application.media_tools.creation_tool_assets import CreationToolAssets
from opendirector.domain.creation.assets import AssetProvenance
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.projects import ProjectError
from test_linked_reads import published
from test_linked_registration import command, linked


pytestmark = [pytest.mark.cpu, pytest.mark.skipif(os.name != 'nt', reason='Deny-write handle required')]


@pytest.fixture
def timeline(published):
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


def test_publish_requires_e2_and_registered_output_then_replays(timeline):
    renders, key, editor_id, asset, source = timeline
    store = renders.projects
    pid, session, operation = key
    start(renders, key, editor_id)
    renders.finish(key)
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
    source.unlink()
    assert store.execute(cmd, session=session, source='agent') == receipt
    assert tools.assets.get(pid, output.id).provenance.sources == (asset_ref(asset),)


def test_cancel_during_verification_only_closes_worker_owned_handles_on_exit(timeline, monkeypatch):
    from threading import Event
    from opendirector.application.timeline import linked_render

    renders, key, editor_id, asset, source = timeline
    started, proceed = Event(), Event()
    original = linked_render.stream_identity

    def hold(stream, *, check):
        started.set()
        assert proceed.wait(10)
        return original(stream, check=check)

    monkeypatch.setattr(linked_render, 'stream_identity', hold)
    renders.begin(key, editor_id, 1)
    task = renders._get(key)
    try:
        assert started.wait(5)
        renders.release(key=key)
        assert not task.streams
    finally:
        proceed.set()
    with pytest.raises(ProjectError):
        task.future.result(timeout=5)
    source.unlink()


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
