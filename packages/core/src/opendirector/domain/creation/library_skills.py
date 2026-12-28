"""Contracts for the global skill library and its immutable versions.

User documents are validated as portable text or ZIP packages. Built-in and
project skill directories are read-only discovery layers with their complete
resource trees; only the portable import/export format enforces the stricter
user-document limits.
"""
from typing import Literal
from uuid import UUID

from pydantic import Field, JsonValue, model_validator

from .base import Contract, Digest, Fingerprint, PositiveInt, Revision

SkillSource = Literal['builtin', 'user', 'project']
SkillLayer = Literal['builtin', 'user', 'project', 'workspace']
SkillState = Literal['active', 'deleted']
SkillAction = Literal['create', 'update', 'copy', 'delete']
SkillInputFormat = Literal['auto', 'text', 'zip']
SkillContentEncoding = Literal['utf8', 'base64']

SKILL_MAX_INPUT_BYTES = 2 * 1024 * 1024
SKILL_MAX_ZIP_ENTRIES = 64
SKILL_MAX_RESOURCES = 32
SKILL_MAX_DOCUMENT_BYTES = 64 * 1024
SKILL_MAX_NORMALIZED_BYTES = 256 * 1024
SKILL_ALLOWED_EXTENSIONS = ('.md', '.txt', '.json', '.csv')


class SkillMetadata(Contract):
    name: str = Field(min_length=1, max_length=128, description='Normalized skill display name.')
    description: str = Field(min_length=1, max_length=20000, description='Skill summary from SKILL.md frontmatter.')
    requiredTools: tuple[str, ...] = Field(default=(), max_length=128, description='Declared tool names kept as metadata only.')
    extra: dict[str, JsonValue] = Field(default_factory=dict, description='Additional frontmatter fields preserved on export.')


class SkillResource(Contract):
    path: str = Field(min_length=1, max_length=512, description='POSIX path relative to the skill root.')
    digest: Digest = Field(description='SHA-256 hex digest of the stored resource bytes.')
    size: int = Field(ge=0, strict=True, description='Resource size in bytes.')


class SkillResourceContent(SkillResource):
    content: str = Field(description='Resource text content.')


class SkillVersionRecord(Contract):
    version: Revision = Field(description='Immutable version number of this skill entry.')
    createdAt: str = Field(description='Creation timestamp of this immutable version.')
    documentFingerprint: Fingerprint = Field(description='Stable fingerprint of normalized SKILL.md and resources.')
    metadata: SkillMetadata = Field(description='Normalized metadata parsed from SKILL.md frontmatter.')
    document: Digest = Field(description='SHA-256 blob identity of normalized SKILL.md bytes.')
    resources: tuple[SkillResource, ...] = Field(default=(), description='Immutable resource manifest stored for this version.')


class SkillEntry(Contract):
    id: UUID = Field(description='Stable user skill identity.')
    name: str = Field(min_length=1, max_length=128, description='Canonical user skill name.')
    state: SkillState = Field(default='active', description='Active or deleted user library entry state.')
    createdAt: str = Field(description='Creation timestamp of this skill entry.')
    updatedAt: str = Field(description='Last mutation timestamp of this skill entry.')
    deletedAt: str | None = Field(default=None, description='Deletion timestamp when the entry is no longer active.')
    versions: tuple[SkillVersionRecord, ...] = Field(min_length=1, description='Append-only immutable version history.')

    @model_validator(mode='after')
    def versions_are_contiguous(self):
        if [item.version for item in self.versions] != list(range(1, len(self.versions) + 1)):
            raise ValueError('Skill versions must be contiguous starting at 1')
        if (self.state == 'deleted') != (self.deletedAt is not None):
            raise ValueError('Deleted skill entries must record their deletion time')
        return self


class SkillOperationRecord(Contract):
    operationId: str = Field(min_length=1, max_length=200, description='Client-supplied mutation idempotency key.')
    action: SkillAction = Field(description='Mutation kind associated with this receipt.')
    requestFingerprint: Digest = Field(description='Canonical fingerprint of the original mutation request.')
    response: dict[str, JsonValue] = Field(description='Original successful response replayed for an identical request.')
    createdAt: str = Field(description='Commit timestamp of the stored receipt.')


class SkillIndex(Contract):
    version: Literal[1] = Field(default=1, description='Skill library index format version.')
    revision: Revision = Field(default=1, description='Monotonic revision of the skill library index.')
    entries: dict[UUID, SkillEntry] = Field(default_factory=dict, description='User skill entries, including deleted identities.')
    operations: dict[str, SkillOperationRecord] = Field(default_factory=dict, description='Durable operationId receipts committed with writes.')

    @model_validator(mode='after')
    def keys_match_identities(self):
        for key, entry in self.entries.items():
            if str(key) != str(entry.id):
                raise ValueError('Skill entry keys must equal skill IDs')
        for key, operation in self.operations.items():
            if key != operation.operationId:
                raise ValueError('Skill operation keys must equal operation IDs')
        return self


class SkillSummary(Contract):
    id: UUID = Field(description='Stable skill identity for this source layer.')
    source: SkillSource = Field(description='Library source category exposed by the management API.')
    layer: SkillLayer = Field(description='Concrete discovery layer, distinguishing project and workspace overlays.')
    state: SkillState = Field(default='active', description='Whether this entry is active or deleted.')
    name: str = Field(description='Normalized skill display name.')
    description: str = Field(description='Skill summary from metadata.')
    version: Revision = Field(description='Current or selected immutable version number.')
    documentFingerprint: Fingerprint = Field(description='Stable fingerprint of normalized skill content.')
    readOnly: bool = Field(description='Whether this skill comes from a read-only discovery layer.')
    effective: bool = Field(default=True, description='Whether this entry is the effective winner after source precedence.')
    shadowedSources: tuple[SkillSource, ...] = Field(default=(), description='Lower-priority source categories hidden by this entry.')
    shadowedLayers: tuple[SkillLayer, ...] = Field(default=(), description='Lower-priority layers hidden by this entry.')


class SkillList(Contract):
    items: tuple[SkillSummary, ...] = Field(default=(), description='Effective skill entries ordered by name then ID.')
    nextCursor: str | None = Field(default=None, description='Opaque cursor for the next page, or null on the final page.')


class SkillDetail(Contract):
    id: UUID = Field(description='Stable skill identity for this source layer.')
    source: SkillSource = Field(description='Library source category exposed by the management API.')
    layer: SkillLayer = Field(description='Concrete discovery layer for this skill.')
    state: SkillState = Field(default='active', description='Whether this entry is active or deleted.')
    name: str = Field(description='Normalized skill display name.')
    description: str = Field(description='Skill summary from metadata.')
    version: Revision = Field(description='Selected immutable version number.')
    createdAt: str = Field(description='Creation timestamp of the selected version.')
    documentFingerprint: Fingerprint = Field(description='Stable fingerprint of normalized skill content.')
    metadata: SkillMetadata = Field(description='Normalized metadata parsed from SKILL.md frontmatter.')
    document: str = Field(description='Normalized SKILL.md text.')
    resources: tuple[SkillResourceContent, ...] = Field(default=(), description='Normalized resource contents for this version.')
    readOnly: bool = Field(description='Whether this skill comes from a read-only discovery layer.')
    shadowedSources: tuple[SkillSource, ...] = Field(default=(), description='Lower-priority source categories hidden by this entry.')
    shadowedLayers: tuple[SkillLayer, ...] = Field(default=(), description='Lower-priority layers hidden by this entry.')
    versions: tuple[Revision, ...] = Field(default=(), description='Available immutable version numbers for this entry.')


class SkillDocumentRequest(Contract):
    content: str = Field(description='Skill document text or encoded archive content.')
    encoding: SkillContentEncoding = Field(default='utf8', description='Decode mode for content: raw UTF-8 text or base64 bytes.')
    format: SkillInputFormat = Field(default='auto', description='Input document format; auto detects ZIP archives by magic bytes.')


class SkillPreviewRequest(SkillDocumentRequest):
    projectId: UUID | None = Field(default=None, description='Optional project ID for project skill layer matches.')
    skillId: UUID | None = Field(default=None, description='Optional existing skill ID being considered as an update target.')


class SkillImportRequest(SkillDocumentRequest):
    operationId: str = Field(min_length=1, max_length=200, description='Idempotency key for this import or update.')
    skillId: UUID | None = Field(default=None, description='Existing user skill ID when explicitly updating a skill.')
    expectedVersion: PositiveInt | None = Field(default=None, description='Current version required for an explicit update.')


class SkillCopyRequest(Contract):
    operationId: str = Field(min_length=1, max_length=200, description='Idempotency key for this copy operation.')
    name: str = Field(min_length=1, max_length=128, description='New user skill name for the copied entry.')


class SkillDeleteRequest(Contract):
    operationId: str = Field(min_length=1, max_length=200, description='Idempotency key for this delete operation.')
    expectedVersion: PositiveInt = Field(description='Current version required for deletion.')


class SkillPreviewResult(Contract):
    metadata: SkillMetadata = Field(description='Normalized metadata parsed from the uploaded document.')
    document: str = Field(description='Normalized SKILL.md text.')
    documentFingerprint: Fingerprint = Field(description='Stable fingerprint of normalized skill content.')
    resources: tuple[SkillResource, ...] = Field(default=(), description='Normalized resource manifest.')
    matches: tuple[SkillSummary, ...] = Field(default=(), description='Same-name skills across discovery layers, including shadowed entries.')
    target: SkillSummary | None = Field(default=None, description='Existing user skill named by the preview request, if present.')


class SkillMutationReceipt(Contract):
    operationId: str = Field(description='Idempotency key that produced this receipt.')
    action: SkillAction = Field(description='Mutation action recorded by this receipt.')
    skillId: UUID = Field(description='Stable skill identity affected by the mutation.')
    version: Revision = Field(description='Immutable version produced or deleted by the mutation.')
    state: SkillState = Field(description='State of the skill entry after the mutation.')
    item: SkillSummary = Field(description='Summary of the skill entry after the mutation.')
