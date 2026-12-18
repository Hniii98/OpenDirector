"""Host-local LinkRegistry port for source grants, asset bindings, imports, and recovery."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from typing import Literal, Protocol
from uuid import UUID

from pydantic import Field

from opendirector.domain.creation.base import Contract, Fingerprint, MediaKind
from opendirector.ports.media_sources import SourceRoot


def _norm_rel(path: str) -> str:
    cleaned = path.replace('\\', '/').strip('/')
    return cleaned.casefold() if os.name == 'nt' else cleaned


class SourceGrant(Contract):
    """Project-scoped read-only authorization over selected files or a directory under a SourceRoot."""

    grantId: str = Field(min_length=1, max_length=128, description='Opaque grant identifier.')
    projectId: UUID = Field(description='Authorized project ID.')
    projectInstance: str = Field(min_length=1, max_length=256, description='Owning local project instance identity.')
    rootId: str = Field(min_length=1, max_length=128, description='Bound SourceRoot ID.')
    scopeKind: Literal['files', 'directory'] = Field(description='Whether the grant covers explicit files or a directory.')
    allowedPaths: tuple[str, ...] = Field(default=(), description='Relative paths for files scope, or directory prefixes (empty for entire root).')
    createdAt: datetime = Field(description='UTC creation timestamp.')
    revokedAt: datetime | None = Field(default=None, description='UTC revocation timestamp, if revoked.')
    expiresAt: datetime | None = Field(default=None, description='Optional UTC expiry timestamp.')

    def is_active(self, *, now: datetime | None = None) -> bool:
        current = now or datetime.now(timezone.utc)
        if self.revokedAt is not None:
            return False
        if self.expiresAt is not None:
            exp = self.expiresAt if self.expiresAt.tzinfo is not None else self.expiresAt.replace(tzinfo=timezone.utc)
            if exp <= current:
                return False
        return True

    def allows(self, relative_path: str, *, now: datetime | None = None) -> bool:
        if not self.is_active(now=now):
            return False
        target = _norm_rel(relative_path)
        if not target:
            return False
        if self.scopeKind == 'files':
            allowed = {_norm_rel(item) for item in self.allowedPaths}
            return target in allowed
        if not self.allowedPaths:
            return True
        for prefix in self.allowedPaths:
            norm_prefix = _norm_rel(prefix)
            if not norm_prefix or norm_prefix == '.' or target == norm_prefix or target.startswith(norm_prefix + '/'):
                return True
        return False


class VerificationRecord(Contract):
    """Persisted SHA-256 verification evidence tied to a source stat signature."""

    changeToken: str = Field(min_length=1, max_length=512, description='Verified source change token.')
    tokenStrength: Literal['strong', 'weak'] = Field(default='strong', description='Strength of the verified change token.')
    size: int = Field(strict=True, ge=0, description='Verified byte size.')
    sampleHash: str | None = Field(default=None, max_length=128, description='Multi-window sample hash.')
    verifiedFingerprint: Fingerprint = Field(description='Verified SHA-256 content fingerprint.')
    verifiedAt: datetime = Field(description='UTC verification timestamp.')


class AssetBinding(Contract):
    """Host-local binding from a project Asset to a SourceRoot and relative path."""

    projectId: UUID = Field(description='Owning project ID.')
    projectInstance: str = Field(min_length=1, max_length=256, description='Owning local project instance identity.')
    assetId: UUID = Field(description='Logical project Asset ID.')
    rootId: str = Field(min_length=1, max_length=128, description='Bound SourceRoot ID.')
    relativePath: str = Field(min_length=1, max_length=4096, description='Path relative to the SourceRoot.')
    grantId: str = Field(min_length=1, max_length=128, description='Authorizing SourceGrant ID.')
    bindingVersion: int = Field(default=1, strict=True, ge=1, description='Optimistic concurrency version.')
    verification: VerificationRecord | None = Field(default=None, description='Latest persisted SHA-256 verification.')
    deletedAt: datetime | None = Field(default=None, description='Soft-delete timestamp retained while undo history exists.')


class LinkedImportRecord(Contract):
    """Staged linked-media import record tracked during background probing and SHA-256 hashing."""

    importId: UUID = Field(description='Stable linked import handle ID.')
    operationId: UUID = Field(description='Stable operation ID shared with asset.linkImport.')
    projectId: UUID = Field(description='Owning project ID.')
    projectInstance: str = Field(min_length=1, max_length=256, description='Owning local project instance identity.')
    grantId: str = Field(min_length=1, max_length=128, description='Authorizing SourceGrant ID.')
    rootId: str = Field(min_length=1, max_length=128, description='Bound SourceRoot ID.')
    relativePath: str = Field(min_length=1, max_length=4096, description='Path relative to the SourceRoot.')
    originalName: str = Field(min_length=1, max_length=255, description='Original filename.')
    expectedKind: MediaKind = Field(description='Probed media kind.')
    status: Literal['probing', 'hashing', 'ready', 'committing', 'interrupted', 'registered', 'failed', 'cancelled'] = Field(description='Current staging state.')
    assetId: UUID | None = Field(default=None, description='Registered project Asset ID once committed.')
    fingerprint: Fingerprint | None = Field(default=None, description='Computed SHA-256 fingerprint once ready.')
    size: int | None = Field(default=None, strict=True, ge=0, description='Verified byte size.')
    bytesHashed: int = Field(default=0, strict=True, ge=0, description='Bytes hashed so far.')
    attemptGeneration: int = Field(default=1, strict=True, ge=1, description='Monotonic attempt generation for retry and reselect.')
    errorCode: str | None = Field(default=None, max_length=128, description='Failure error code when status is failed.')
    initialChangeToken: str | None = Field(default=None, max_length=512, description='Source changeToken captured at initial probe.')
    initialTokenStrength: Literal['strong', 'weak'] | None = Field(default=None, description='Strength of initialChangeToken.')
    sampleHash: str | None = Field(default=None, max_length=128, description='Boundary sample hash captured at initial probe.')
    metadataJson: str | None = Field(default=None, description='Serialized MediaMetadata probed from the initial handle.')
    createdAt: datetime = Field(description='UTC creation timestamp.')
    updatedAt: datetime = Field(description='UTC last update timestamp.')


class PendingOperation(Contract):
    """Prepared Host binding change paired by operationId with a project commit."""

    operationId: UUID = Field(description='Stable operation ID matching Command.commandId.')
    projectId: UUID = Field(description='Owning project ID.')
    projectInstance: str = Field(min_length=1, max_length=256, description='Owning local project instance identity.')
    kind: Literal['import', 'consolidate', 'consolidate_undo', 'remove', 'replace'] = Field(description='Cross-store operation kind.')
    assetId: UUID = Field(description='Target project Asset ID.')
    expectedBindingVersion: int | None = Field(default=None, strict=True, ge=1, description='Expected binding version at preparation.')
    payloadJson: str = Field(default='{}', description='Serialized preparation details for idempotent replay/recovery.')
    status: Literal['prepared', 'completed', 'discarded'] = Field(description='Reconciliation status.')


class LinkRegistry(Protocol):
    """Host-local persistence port for roots, grants, bindings, staged imports, and recovery."""

    def upsert_root(self, root: SourceRoot) -> SourceRoot: ...

    def get_root(self, root_id: str) -> SourceRoot | None: ...

    def create_grant(self, grant: SourceGrant) -> SourceGrant: ...

    def get_grant(self, grant_id: str, *, project_instance: str | None = None) -> SourceGrant | None: ...

    def list_grants(self, project_id: UUID, *, project_instance: str | None = None) -> tuple[SourceGrant, ...]: ...

    def revoke_grant(self, project_id: UUID, grant_id: str, *, project_instance: str) -> SourceGrant | None: ...

    def get_binding(self, project_id: UUID, asset_id: UUID, *, project_instance: str, include_deleted: bool = False) -> AssetBinding | None: ...

    def upsert_binding(
        self,
        binding: AssetBinding,
        *,
        expected_version: int | None = None,
        create_only: bool = False,
        require_active_grant: bool = False,
    ) -> AssetBinding: ...

    def update_verification(
        self,
        project_id: UUID,
        asset_id: UUID,
        verification: VerificationRecord,
        *,
        project_instance: str,
        expected_version: int | None = None,
        require_active_grant: bool = False,
    ) -> AssetBinding | None: ...

    def soft_delete_binding(self, project_id: UUID, asset_id: UUID, *, project_instance: str, expected_version: int | None = None) -> AssetBinding | None: ...

    def purge_deleted_bindings(self, project_id: UUID, active_asset_ids: set[UUID], *, project_instance: str) -> int: ...

    def save_import(self, record: LinkedImportRecord) -> LinkedImportRecord: ...

    def transition_import_status(
        self,
        project_id: UUID,
        import_id: UUID,
        *,
        project_instance: str,
        expected_statuses: tuple[str, ...],
        new_status: str,
        expected_generation: int | None = None,
        error_code: str | None = None,
        asset_id: UUID | None = None,
        fingerprint: str | None = None,
        size: int | None = None,
        bytes_hashed: int | None = None,
    ) -> LinkedImportRecord | None: ...

    def get_import(self, project_id: UUID, import_id: UUID, *, project_instance: str | None = None) -> LinkedImportRecord | None: ...

    def list_imports(self, project_id: UUID | None = None, *, project_instance: str | None = None, statuses: tuple[str, ...] | None = None) -> tuple[LinkedImportRecord, ...]: ...

    def prepare_operation(self, operation: PendingOperation) -> PendingOperation: ...

    def get_operation(self, operation_id: UUID, *, project_id: UUID | None = None, project_instance: str | None = None) -> PendingOperation | None: ...

    def list_pending_operations(self, project_id: UUID | None = None, *, project_instance: str | None = None) -> tuple[PendingOperation, ...]: ...

    def finish_operation(
        self,
        operation_id: UUID,
        status: Literal['completed', 'discarded'],
        *,
        project_id: UUID | None = None,
    ) -> PendingOperation | None: ...

    def begin_request(
        self,
        project_id: UUID,
        project_instance: str,
        operation_id: UUID,
        kind: str,
        request_digest: str,
        request_json: str,
    ) -> tuple[Literal['claimed', 'replayed', 'inflight'], str | None]: ...

    def complete_request(
        self,
        project_id: UUID,
        project_instance: str,
        operation_id: UUID,
        receipt_json: str,
        *,
        expected_digest: str | None = None,
    ) -> None: ...

    def abort_request(self, project_id: UUID, project_instance: str, operation_id: UUID) -> None: ...

    def list_incomplete_requests(self, project_id: UUID | None = None, *, project_instance: str | None = None) -> tuple[dict, ...]: ...
