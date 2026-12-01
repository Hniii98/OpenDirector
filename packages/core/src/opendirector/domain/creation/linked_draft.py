"""Contracts for the single-video in-place editing slice (Issue #473 §19).

Separates the Host-local single-file binding (never persisted in project files)
from the project-scoped experimental clip record (which stores only stable IDs
and trim points in seconds, without faking an AssetRef fingerprint).
"""
from math import isfinite
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from .base import Contract, Identifier, NonNegative, Positive, PositiveInt

NonNegativeInt = Annotated[int, Field(strict=True, ge=0)]
LinkedSourceAvailability = Literal['online', 'offline', 'modified', 'unbound']


class LinkedVideoSourceInfo(Contract):
    sourceId: UUID = Field(description='Random host-local binding ID.')
    projectId: UUID = Field(description='Owning project ID.')
    title: str = Field(min_length=1, max_length=255, description='Display file name (no host path).')
    mimeType: str = Field(min_length=1, max_length=128, description='Detected video MIME type.')
    size: PositiveInt = Field(description='Observed source size in bytes at bind time.')
    modifiedAt: str = Field(min_length=1, description='Observed UTC ISO-8601 modification timestamp.')
    durationSeconds: Positive = Field(description='Probed video duration in seconds.')
    width: PositiveInt | None = Field(default=None, description='Video width in pixels, when known.')
    height: PositiveInt | None = Field(default=None, description='Video height in pixels, when known.')


class LinkedClipDraft(Contract):
    schemaVersion: Literal[1] = Field(default=1, description='Experimental record format version.')
    timelineId: Identifier = Field(description='Stable experimental timeline ID.')
    clipId: Identifier = Field(description='Stable experimental clip ID.')
    sourceId: UUID = Field(description='Host-local bound video source ID.')
    title: str = Field(min_length=1, max_length=255, description='Display name of the bound clip.')
    durationSeconds: Positive = Field(description='Known source duration in seconds.')
    start: NonNegative = Field(default=0.0, description='Clip start position on the timeline in seconds.')
    inPoint: NonNegative = Field(description='Source trim in-point in seconds.')
    outPoint: Positive = Field(description='Source trim out-point in seconds.')
    revision: PositiveInt = Field(default=1, description='Monotonic edit revision for CAS saves.')

    @model_validator(mode='after')
    def check_interval(self):
        for val in (self.durationSeconds, self.start, self.inPoint, self.outPoint):
            if not isfinite(val):
                raise ValueError('Clip timing values must be finite numbers')
        if self.inPoint < 0 or self.outPoint <= self.inPoint:
            raise ValueError('Clip trim points must satisfy 0 <= inPoint < outPoint')
        if self.outPoint > self.durationSeconds + 1e-6:
            raise ValueError('Clip outPoint cannot exceed source duration')
        return self


class LinkedClipSaveInput(Contract):
    timelineId: Identifier = Field(description='Stable experimental timeline ID.')
    clipId: Identifier = Field(description='Stable experimental clip ID.')
    sourceId: UUID = Field(description='Host-local bound video source ID.')
    title: str = Field(min_length=1, max_length=255, description='Display name of the bound clip.')
    durationSeconds: Positive = Field(description='Known source duration in seconds.')
    start: NonNegative = Field(default=0.0, description='Clip start position on the timeline in seconds.')
    inPoint: NonNegative = Field(description='Source trim in-point in seconds.')
    outPoint: Positive = Field(description='Source trim out-point in seconds.')
    expectedRevision: NonNegativeInt = Field(default=0, description='Expected current revision (0 when creating).')

    @model_validator(mode='after')
    def check_interval(self):
        for val in (self.durationSeconds, self.start, self.inPoint, self.outPoint):
            if not isfinite(val):
                raise ValueError('Clip timing values must be finite numbers')
        if self.inPoint < 0 or self.outPoint <= self.inPoint:
            raise ValueError('Clip trim points must satisfy 0 <= inPoint < outPoint')
        if self.outPoint > self.durationSeconds + 1e-6:
            raise ValueError('Clip outPoint cannot exceed source duration')
        return self


class LinkedDraftView(Contract):
    projectId: UUID = Field(description='Owning project ID.')
    source: LinkedVideoSourceInfo | None = Field(default=None, description='Current bound source metadata, when bound on this host.')
    availability: LinkedSourceAvailability = Field(description='Derived availability of the referenced source.')
    reasonCode: str | None = Field(default=None, description='Localizable status reason code when unavailable.')
    reason: str | None = Field(default=None, description='Localized human-readable status message when unavailable.')
    clip: LinkedClipDraft | None = Field(default=None, description='Saved experimental timeline clip record, if any.')
