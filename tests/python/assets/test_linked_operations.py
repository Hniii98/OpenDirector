"""Recovery, storage and binding changes do not rewrite project history."""
from uuid import uuid4

import pytest

from opendirector.domain.creation.commands import parse_command
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.creation_projects import CreationProjects
from opendirector.infrastructure.local_projects import LocalProjects
from opendirector.infrastructure.linked_operations import LinkedOperations
from test_linked_registration import delete_asset, linked
from test_linked_reads import published

pytestmark = pytest.mark.cpu


def params(published):
    service, session, asset, _, _ = published
    pid = asset.projectId
    db = service.projects.media_bindings
    command_id = service.projects.linked_command_id(asset)
    return LinkedOperations(db), (pid, asset.id, command_id, 1, uuid4(), session)


def test_moved_original_relink_requires_identical_bytes_and_replays_once(published):
    service, _, asset, source, _ = published
    operations, args = params(published)
    before = service.projects.snapshot(asset.projectId)
    moved = source.rename(source.with_name('moved.png'))
    source.write_bytes(b'x' * moved.stat().st_size)
    with pytest.raises(ProjectError) as error:
        operations.relink(*args, source)
    assert error.value.code == 'content_changed'
    assert operations.bindings.binding(*args[:2]).path == source
    args = (*args[:4], uuid4(), args[-1])
    receipt = operations.relink(*args, moved)
    assert receipt['bindingVersion'] == 2
    assert operations.relink(*args, moved) == receipt
    with pytest.raises(ProjectError) as error:
        operations.relink(*args, source)
    assert error.value.code == 'command_conflict'
    with pytest.raises(ProjectError):
        operations.relink(*args[:4], uuid4(), args[-1], moved)
    assert service.projects.snapshot(asset.projectId) == before
    stream, _ = service.open_media(asset.projectId, asset.id, purpose='display')
    with stream:
        assert stream.read() == moved.read_bytes()


def test_first_relink_can_only_insert_once(published):
    service, _, _, source, _ = published
    operations, args = params(published)
    operations.bindings.forget(*args[:4])
    receipt = operations.relink(*args[:3], None, *args[4:], source)
    assert receipt['bindingVersion'] == 1
    with pytest.raises(ProjectError):
        operations.relink(*args[:3], None, uuid4(), args[-1], source)
    assert service.projects.media_bindings.binding(*args[:2]).binding_version == 1


@pytest.mark.parametrize('interrupted', [True, False])
def test_consolidation_retry_never_needs_original_after_install(published, interrupted, monkeypatch):
    service, session, asset, source, side = published
    operations, args = params(published)
    store = service.projects
    name = parse_command(dict(type='asset.updateMetadata', projectId=asset.projectId, commandId=uuid4(),
        payload=dict(assetId=asset.id, name='new.png'),
        expectedVersions=[dict(objectType='asset', id=asset.id, revision=asset.revision)]))
    assert store.execute(name, session=session).status == 'applied'
    before = store.snapshot(asset.projectId)
    original = source.read_bytes()
    if interrupted:
        def crash(stage):
            if stage == 'linked_installed':
                raise OSError('simulated crash')
        with monkeypatch.context() as patch:
            patch.setattr(store, '_checkpoint', crash)
            with pytest.raises(OSError):
                operations.consolidate(*args)
        source.unlink()
        assert side.exists()
    result = operations.consolidate(*args)
    assert operations.consolidate(*args) == result
    assert result['storage'] == 'managed'
    assert store.snapshot(asset.projectId) == before
    assert not side.exists() and not operations.bindings.binding(*args[:2])
    assert (side.parent / asset.path).read_bytes() == original
    for revision in (1, 2):
        stream, checked = service.open_media(asset.projectId, asset.id, revision=revision)
        with stream:
            assert checked.revision == revision and stream.read() == original


def test_failed_consolidation_does_not_leave_a_temporary_or_drop_link(published, monkeypatch):
    service, _, asset, _, side = published
    operations, args = params(published)
    from opendirector.infrastructure import linked_operations

    def fail(chunks, output, **kwargs):
        output.write(next(chunks))
        raise OSError('simulated disk full')

    monkeypatch.setattr(linked_operations, 'copy_verified_asset', fail)
    with pytest.raises(OSError):
        operations.consolidate(*args)
    assert not list(service.projects.root.glob('.linked-*'))
    assert side.exists() and not (side.parent / asset.path).exists()
    assert operations.bindings.binding(*args[:2])


def test_delete_cleans_only_local_binding_and_never_touches_original(published):
    service, session, asset, source, side = published
    original = source.read_bytes()
    assert delete_asset(service.projects, session, asset).status == 'applied'
    assert not service.projects.media_bindings.binding(asset.projectId, asset.id)
    assert not side.exists() and source.read_bytes() == original


def test_activity_lock_prevents_another_host_deleting_project_after_release(published):
    service, session, asset, _, side = published
    operations, args = params(published)
    store = service.projects
    other = CreationProjects(LocalProjects(store.local.repository))
    pid = asset.projectId
    trash = parse_command(dict(type='project.trash', projectId=pid, commandId=uuid4(), payload={},
        expectedVersions=[dict(objectType='project', id=pid, revision=1)]))
    with operations._active(pid, args[4]):
        store.local.release(session)
        with pytest.raises(ProjectError) as error:
            other.execute(trash)
        assert error.value.code == 'storage_busy'
        assert side.exists()


def test_folder_relink_prefers_relative_match_and_refuses_ambiguous_matches(published, tmp_path):
    _, _, _, source, _ = published
    operations, args = params(published)
    root = tmp_path / 'moved'
    one, two = root / 'first' / source.name, root / 'second' / source.name
    for candidate in (one, two):
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(source.read_bytes())
    source.unlink()
    with pytest.raises(ProjectError) as error:
        operations.relink(*args, root, folder=True)
    assert error.value.code == 'source_ambiguous'
    assert operations.bindings.binding(*args[:2]).path == source
    result = operations.relink(*args[:4], uuid4(), args[-1], root, folder=True, preferred=two.relative_to(root))
    assert result['bindingVersion'] == 2
    assert operations.bindings.binding(*args[:2]).path == two


def test_linked_folder_grant_cannot_escape_to_another_directory(published, tmp_path):
    _, _, _, source, _ = published
    operations, args = params(published)
    root = tmp_path / 'folder'
    root.mkdir()
    with pytest.raises(ProjectError):
        operations.relink(*args, root, folder=True, preferred=source)
    assert operations.bindings.binding(*args[:2]).binding_version == 1


def test_rename_during_consolidation_installs_into_current_project(published, monkeypatch):
    from opendirector.infrastructure import linked_operations

    service, session, asset, source, side = published
    operations, args = params(published)
    original = linked_operations.copy_verified_asset
    pid = asset.projectId

    def rename_during_copy(*args, **kwargs):
        assert not service.projects._publication_lock(pid).is_locked
        original(*args, **kwargs)
        rename = parse_command(dict(projectId=pid, commandId=uuid4(), type='project.rename',
            payload=dict(name='Moved'), expectedVersions=[dict(objectType='project', id=pid, revision=1)]))
        assert service.projects.execute(rename, session=session).status == 'applied'

    monkeypatch.setattr(linked_operations, 'copy_verified_asset', rename_during_copy)
    assert operations.consolidate(*args)['storage'] == 'managed'
    current, _ = service.projects._published_manifest(pid)
    assert current == side.parent == service.projects.root / str(pid)
    assert service.projects.snapshot(pid).project.name == 'Moved'
    assert (current / asset.path).read_bytes() == source.read_bytes()
    assert not (current / side.name).exists()
