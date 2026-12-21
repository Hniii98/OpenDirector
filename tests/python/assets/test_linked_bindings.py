"""Desktop-only access and recovery of verified original media."""
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

from opendirector.application.library.creation_assets import CreationAssets
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.creation_projects import CreationProjects
from opendirector.infrastructure.creation_uploads import upload_asset_id
from opendirector.infrastructure.linked_bindings import MediaBindings, open_original
from opendirector.infrastructure.local_projects import LocalProjects
from test_linked_registration import linked, delete_asset

pytestmark = pytest.mark.cpu


def test_activated_binding_is_machine_local_and_repository_scoped(linked, tmp_path):
    store, session, cmd, record, side = linked
    profile = tmp_path / 'profile'
    source = tmp_path / 'frame.png'
    db = MediaBindings(store, profile)
    aid = upload_asset_id(cmd.projectId, cmd.payload.uploadHandle)
    with db.registration(cmd, record, source):
        assert db.binding(cmd.projectId, aid) is None
        receipt = CreationAssets(store).register_linked(cmd, record, session=session)
        assert receipt.status == 'applied'
        assert db.binding(cmd.projectId, aid) is None
        assert db.activate(cmd.projectId, cmd.commandId)
    binding = db.binding(cmd.projectId, aid)
    assert binding.path == source and binding.command_id == cmd.commandId
    assert binding.binding_version == 1 and binding.grant_ref is None
    assert (profile / 'linked-media.sqlite3').is_file()
    assert not list(store.local.repository.rglob('linked-media.sqlite3'))
    for path in [side, *side.parent.glob('commits/*.json')]:
        assert json.dumps(str(source)) not in path.read_text(encoding='utf-8')
    other = CreationProjects(LocalProjects(tmp_path / 'other'))
    assert MediaBindings(other, profile).binding(cmd.projectId, aid) is None
    assert MediaBindings(store, tmp_path / 'other-profile').binding(cmd.projectId, aid) is None
    assert MediaBindings(store, profile).binding(cmd.projectId, aid) == binding


@pytest.mark.parametrize('state', ['unpublished', 'inflight', 'committed', 'deleted', 'managed', 'missing'])
def test_recovery_only_activates_current_published_link(linked, tmp_path, state):
    store, session, cmd, record, side = linked
    source = tmp_path / 'frame.png'
    profile = tmp_path / 'profile'
    db = MediaBindings(store, profile)
    pid = cmd.projectId
    aid = upload_asset_id(pid, cmd.payload.uploadHandle)
    with db.registration(cmd, record, source):
        if state != 'unpublished':
            assert CreationAssets(store).register_linked(cmd, record, session=session).status == 'applied'
        if state == 'inflight':
            MediaBindings(store, profile).recover()
            assert db.binding(pid, aid) is None
        if state == 'deleted':
            assert delete_asset(store, session, store.snapshot(pid).assets[0]).status == 'applied'
        if state == 'managed':
            target = side.parent / 'assets' / str(aid)
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(source.read_bytes())
        if state == 'missing':
            source.rename(source.with_name('moved.png'))
    before = side.read_bytes() if side.exists() else None
    snapshot = store.snapshot(pid)
    store.local.release(session)
    restored = CreationProjects(LocalProjects(store.local.repository))
    recovery = MediaBindings(restored, profile)
    recovery.recover()
    assert restored.snapshot(pid) == snapshot
    assert (side.read_bytes() if side.exists() else None) == before
    assert bool(recovery.binding(pid, aid)) == (state in ('inflight', 'committed'))
    if state == 'missing':
        source.with_name('moved.png').rename(source)
        recovery.recover()
        assert recovery.binding(pid, aid).path == source


def test_mismatched_preparation_cannot_overwrite_verified_identity(linked, tmp_path):
    store, _, cmd, record, _ = linked
    bindings = MediaBindings(store, tmp_path / 'profile')
    source = tmp_path / 'frame.png'
    with bindings.registration(cmd, record, source):
        pass
    changed = record.model_copy(update={'fingerprint': 'sha256:' + 'a' * 64})
    with pytest.raises(ProjectError) as error:
        with bindings.registration(cmd, changed, source):
            pytest.fail('accepted changed content')
    assert error.value.code == 'command_conflict'


def test_external_open_only_reads_regular_files_without_links(tmp_path):
    directory = tmp_path / 'original'
    directory.mkdir()
    source = directory / 'test.mp4'
    source.write_bytes(b'abc')
    with open_original(source) as stream:
        assert stream.read() == b'abc' and not stream.writable()
    link = tmp_path / 'alias'
    if sys.platform == 'win32':
        subprocess.run(['cmd.exe', '/c', 'mklink', '/J', str(link), str(directory)], check=True)
    else:
        link.symlink_to(directory, target_is_directory=True)
    for bad in [directory, link / source.name, Path('relative.mp4'), directory / '..' / directory.name / source.name]:
        with pytest.raises(ProjectError):
            with open_original(bad):
                pytest.fail('accepted out-of-scope input')
    assert source.read_bytes() == b'abc'
