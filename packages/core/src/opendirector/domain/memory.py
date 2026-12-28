from __future__ import annotations

from hashlib import sha256
import json
import math
import re
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from opendirector.domain.creation.assets import AssetRef


MemoryKind = Literal['constraint', 'preference', 'decision', 'fact', 'observation', 'correction']
MemoryStatus = Literal['candidate', 'active', 'superseded', 'suppressed', 'tombstone']
MemorySource = Literal['preference-change', 'published-asset', 'revision', 'decision', 'remember', 'observation-record', 'observation-confirm', 'observation-attribute']
FINGERPRINT_PATTERN = r'^sha256:[0-9a-f]{64}$'
TOOLS_DIGEST = 'sha256:' + sha256(b'opendirector:agent-tools:v1').hexdigest()
MEMORY_SECTION_NAMES = ('rules', 'observations', 'decisions')
RENDERER_VERSION = 'opendirector:memory-render:v3'
MEDIA_CARD_ROLES = ('reference', 'first_frame', 'output', 'adopted', 'rejected')
MEDIA_CARD_STATUSES = ('current', 'stale', 'missing', 'tombstone')
OBSERVATION_STRUCTURED_MAX_BYTES = 2048
OBSERVATION_STRUCTURED_MAX_STRING = 512
OBSERVATION_STRUCTURED_MAX_DEPTH = 6
_BASE64_LIKE = re.compile(r'^[A-Za-z0-9+/]{128,}={0,2}$')


class MemoryModel(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class MemoryScope(MemoryModel):
    type: Literal['project'] = 'project'


class MemoryEvidence(MemoryModel):
    turnId: UUID
    conversationId: UUID
    assetRef: AssetRef | None = None
    assetName: str | None = Field(default=None, max_length=255)
    assetRole: str | None = Field(default=None, max_length=64)
    configFingerprint: str = Field(pattern=FINGERPRINT_PATTERN)
    source: MemorySource
    observationId: UUID | None = None
    attributeKey: str | None = Field(default=None, max_length=512)
    attributeDigest: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


class MemoryRecord(MemoryModel):
    v: Literal[1] = 1
    seq: int = Field(ge=1)
    id: UUID
    projectId: UUID
    kind: MemoryKind
    status: MemoryStatus
    scope: MemoryScope = Field(default_factory=MemoryScope)
    subject: str = Field(min_length=1, max_length=512)
    text: str = Field(min_length=1, max_length=4000)
    summary: str = Field(min_length=1, max_length=1000)
    evidence: tuple[MemoryEvidence, ...] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    source: str = Field(min_length=1, max_length=128)
    supersedes: UUID | None = None
    createdAt: str = Field(min_length=1, max_length=64)
    updatedAt: str = Field(min_length=1, max_length=64)
    tombstonedAt: str | None = Field(default=None, max_length=64)


def _validate_observation_text(value: str) -> str:
    text = str(value or '').strip()
    if not text:
        raise ValueError('must not be blank')
    return text


def canonical_observation_structured(structured: dict) -> str:
    """Validate and serialize one bounded observation payload deterministically."""
    if not isinstance(structured, dict) or not structured:
        raise ValueError('structured observation must be a non-empty object')

    def walk(value, depth: int) -> None:
        if depth > OBSERVATION_STRUCTURED_MAX_DEPTH:
            raise ValueError('structured observation is nested too deeply')
        if value is None or isinstance(value, bool):
            return
        if isinstance(value, int):
            return
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError('structured observation values must be finite')
            return
        if isinstance(value, str):
            if len(value) > OBSERVATION_STRUCTURED_MAX_STRING:
                raise ValueError('structured observation strings must be at most 512 characters')
            if value.lstrip().lower().startswith('data:'):
                raise ValueError('structured observation must not embed data URIs or bytes')
            if len(value) >= 128 and _BASE64_LIKE.fullmatch(value):
                raise ValueError('structured observation must not embed encoded bytes')
            return
        if isinstance(value, list):
            for item in value:
                walk(item, depth + 1)
            return
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError('structured observation keys must be strings')
                if len(key) > OBSERVATION_STRUCTURED_MAX_STRING:
                    raise ValueError('structured observation keys must be at most 512 characters')
                walk(item, depth + 1)
            return
        raise ValueError('structured observation contains a non-JSON value')

    walk(structured, 0)
    try:
        encoded = json.dumps(
            structured, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False,
        )
    except (TypeError, ValueError) as error:
        raise ValueError('structured observation must be valid JSON') from error
    if len(encoded.encode('utf-8')) > OBSERVATION_STRUCTURED_MAX_BYTES:
        raise ValueError('structured observation must be at most 2048 canonical bytes')
    return encoded


class ObservationRecordInput(MemoryModel):
    assetRef: AssetRef
    purpose: str = Field(min_length=1, max_length=120)
    structured: dict[str, JsonValue] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    method: str = Field(min_length=1, max_length=64)

    @field_validator('purpose', 'method')
    @classmethod
    def _clean_text(cls, value: str) -> str:
        return _validate_observation_text(value)

    @field_validator('structured')
    @classmethod
    def _bounded_structured(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        canonical_observation_structured(value)
        return value


class MemoryJournalEntry(MemoryModel):
    v: Literal[1] = 1
    id: UUID
    seq: int = Field(ge=1)
    at: str = Field(min_length=1, max_length=64)
    conversationId: UUID
    turnId: UUID
    type: Literal['turn'] = 'turn'
    status: str = Field(min_length=1, max_length=64)
    preferences: dict = Field(default_factory=dict)
    refs: tuple[dict, ...] = ()
    publishedAssets: tuple[dict, ...] = ()
    decisionIds: tuple[str, ...] = ()
    revised: bool = False


class MemoryObservationEntry(MemoryModel):
    v: Literal[1] = 1
    id: UUID
    seq: int = Field(ge=1)
    at: str = Field(min_length=1, max_length=64)
    conversationId: UUID
    turnId: UUID
    type: Literal['observation'] = 'observation'
    assetRef: AssetRef
    assetName: str | None = Field(default=None, max_length=255)
    purpose: str = Field(min_length=1, max_length=120)
    structured: dict[str, JsonValue] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    method: str = Field(min_length=1, max_length=64)
    configFingerprint: str = Field(pattern=FINGERPRINT_PATTERN)

    @field_validator('purpose', 'method')
    @classmethod
    def _clean_text(cls, value: str) -> str:
        return _validate_observation_text(value)

    @field_validator('structured')
    @classmethod
    def _bounded_structured(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        canonical_observation_structured(value)
        return value


JournalEntry = MemoryJournalEntry | MemoryObservationEntry


class MemoryCounts(MemoryModel):
    active: int = 0
    candidate: int = 0
    superseded: int = 0
    suppressed: int = 0
    tombstone: int = 0


class MemoryConversationState(MemoryModel):
    lastTurnId: UUID | None = None
    lastInjectedVersion: str | None = Field(default=None, pattern=FINGERPRINT_PATTERN)
    journalEvents: int = Field(default=0, ge=0)


class MemoryState(MemoryModel):
    v: Literal[1] = 1
    seq: int = Field(default=0, ge=0)
    version: str = Field(pattern=FINGERPRINT_PATTERN)
    counts: MemoryCounts = Field(default_factory=MemoryCounts)
    conversations: dict[str, MemoryConversationState] = Field(default_factory=dict)
    configFingerprint: str | None = Field(default=None, pattern=FINGERPRINT_PATTERN)


def normalize_text(value: str) -> str:
    return ' '.join(str(value).split()).casefold()


def content_hash(text: str) -> str:
    return sha256(normalize_text(text).encode('utf-8')).hexdigest()


def record_id(project_id: UUID | str, kind: str, subject: str, text: str) -> UUID:
    key = f'opendirector:memory:record:{UUID(str(project_id))}:{kind}:{subject}:{content_hash(text)}'
    return uuid5(NAMESPACE_URL, key)


def journal_id(turn_id: UUID | str, rule: str, kind: str, index: int, text: str) -> UUID:
    key = f'opendirector:memory:journal:{UUID(str(turn_id))}:{rule}:{kind}:{index}:{content_hash(text)}'
    return uuid5(NAMESPACE_URL, key)


def config_fingerprint(
    *,
    runtime: str,
    engine_version: str | None = None,
    model_config_id: str | None = None,
    model_id: str | None = None,
    provider_id: str | None = None,
    protocol: str | None = None,
    input_modalities: tuple[str, ...] | list[str] = (),
    capability_version: str = '',
    image_input: bool | None = None,
    image_input_reason: str = '',
    image_transport: str = '',
    image_transport_version: str = '',
    skills_digest: str = '',
    tools_digest: str = TOOLS_DIGEST,
) -> str:
    payload = {
        'runtime': runtime,
        'engineVersion': engine_version,
        'modelConfigId': model_config_id,
        'modelId': model_id,
        'providerId': provider_id,
        'protocol': protocol,
        'inputModalities': sorted(str(item) for item in input_modalities),
        'capabilityVersion': capability_version,
        'effectiveCapability': {
            'imageInput': image_input,
            'reason': image_input_reason,
            'transport': image_transport,
            'transportVersion': image_transport_version,
        },
        'skillsDigest': skills_digest,
        'toolsDigest': tools_digest,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return 'sha256:' + sha256(encoded).hexdigest()
