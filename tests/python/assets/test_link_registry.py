"""Tests for SqliteLinkRegistry persistence, projectInstance isolation, and CAS versions."""
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.link_registry import SqliteLinkRegistry
from opendirector.ports.link_registry import AssetBinding, SourceGrant, VerificationRecord
from opendirector.ports.media_sources import SourceRoot


def test_link_registry_isolates_grants_and_bindings_by_project_instance(tmp_path: Path):
    reg = SqliteLinkRegistry(tmp_path / 'state')
    pid = uuid4()
    aid = uuid4()
    inst_a = 'win:root-a:100:200'
    inst_b = 'win:root-a:100:999'  # Copied folder with same projectId!

    root = SourceRoot(rootId='r1', providerId='local_fs', displayName='clips', location=str(tmp_path))
    reg.upsert_root(root)
    grant = SourceGrant(
        grantId='g-1',
        projectId=pid,
        projectInstance=inst_a,
        rootId='r1',
        scopeKind='files',
        allowedPaths=('a.mp4',),
        createdAt=datetime.now(timezone.utc),
    )
    reg.create_grant(grant)
    binding = AssetBinding(
        projectId=pid,
        projectInstance=inst_a,
        assetId=aid,
        rootId='r1',
        relativePath='a.mp4',
        grantId='g-1',
        verification=VerificationRecord(
            changeToken='tok1',
            tokenStrength='strong',
            size=123,
            sampleHash='sha256:' + 'a' * 64,
            verifiedFingerprint='sha256:' + 'b' * 64,
            verifiedAt=datetime.now(timezone.utc),
        ),
    )
    reg.upsert_binding(binding, create_only=True, require_active_grant=True)

    assert reg.get_binding(pid, aid, project_instance=inst_a) is not None
    assert reg.get_binding(pid, aid, project_instance=inst_b) is None
    assert reg.get_grant('g-1', project_instance=inst_b) is None
    assert reg.list_grants(pid, project_instance=inst_b) == ()


def test_link_registry_enforces_binding_version_and_soft_delete_retention(tmp_path: Path):
    reg = SqliteLinkRegistry(tmp_path / 'state')
    pid, aid, inst = uuid4(), uuid4(), 'win:root:1:2'
    reg.upsert_root(SourceRoot(rootId='r1', providerId='local_fs', displayName='clips', location=str(tmp_path)))
    reg.create_grant(SourceGrant(
        grantId='g-1',
        projectId=pid,
        projectInstance=inst,
        rootId='r1',
        scopeKind='files',
        allowedPaths=('a.mp4', 'b.mp4'),
        createdAt=datetime.now(timezone.utc),
    ))
    b1 = reg.upsert_binding(
        AssetBinding(projectId=pid, projectInstance=inst, assetId=aid, rootId='r1', relativePath='a.mp4', grantId='g-1'),
        create_only=True,
        require_active_grant=True,
    )
    assert b1.bindingVersion == 1

    with pytest.raises(ProjectError) as conflict:
        reg.upsert_binding(
            AssetBinding(projectId=pid, projectInstance=inst, assetId=aid, rootId='r1', relativePath='b.mp4', grantId='g-1'),
            expected_version=99,
        )
    assert conflict.value.code == 'revision_conflict'

    b2 = reg.upsert_binding(
        AssetBinding(projectId=pid, projectInstance=inst, assetId=aid, rootId='r1', relativePath='b.mp4', grantId='g-1'),
        expected_version=1,
    )
    assert b2.bindingVersion == 2

    deleted = reg.soft_delete_binding(pid, aid, project_instance=inst, expected_version=2)
    assert deleted is not None and deleted.deletedAt is not None
    assert reg.get_binding(pid, aid, project_instance=inst) is None
    assert reg.get_binding(pid, aid, project_instance=inst, include_deleted=True) == deleted
    assert reg.purge_deleted_bindings(pid, {aid}, project_instance=inst) == 0
    assert reg.purge_deleted_bindings(pid, set(), project_instance=inst) == 1
    assert reg.get_binding(pid, aid, project_instance=inst, include_deleted=True) is None
