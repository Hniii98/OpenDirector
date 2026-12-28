"""Application-wide preferences shared by manual and background generation."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator


VideoLimit = Annotated[int, Field(strict=True, ge=1, le=1024)]
DEFAULT_VIDEO_LIMIT_MIB = 256
DEFAULT_CREATION_UPLOAD_RETENTION_DAYS = 7
MAX_CREATION_UPLOAD_RETENTION_DAYS = 3650
DEFAULT_TIMELINE_PACKAGE_IMPORT_TTL_DAYS = 7


class GeneralSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    removeWatermark: StrictBool = True
    generatedVideoMaxMiB: VideoLimit = DEFAULT_VIDEO_LIMIT_MIB


class GeneralSettingsPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    removeWatermark: StrictBool | None = None
    generatedVideoMaxMiB: VideoLimit | None = None

    @model_validator(mode='after')
    def concrete_patch(self):
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError('Expected a nonempty patch with concrete values.')
        return self


class SettingsRecord(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1] = 1
    removeWatermark: StrictBool = True
    generatedVideoMaxMiB: VideoLimit | None = None


class FolderBrowse(BaseModel):
    model_config = ConfigDict(extra='forbid')
    key: Literal['OPENDIRECTOR_ROOT', 'HF_HOME']
    path: Annotated[str, Field(min_length=1, max_length=32767)] | None = None


class FolderSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    key: Literal['OPENDIRECTOR_ROOT', 'HF_HOME']
    path: Annotated[str, Field(min_length=1, max_length=32767)] | None
