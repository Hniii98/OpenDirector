"""Desktop-only handoff of user-authorized media and session-scoped import operations."""
from hmac import compare_digest
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from opendirector.domain.projects import ProjectError
from opendirector_api.creation import media_response, preview_until_disconnect


class SelectedMedia(BaseModel):
    model_config = ConfigDict(extra='forbid')
    files: list[str] = Field(min_length=1, repr=False)
    expectedKind: Literal['image', 'audio', 'video'] | None = None


def linked_routes(imports, token, generation):
    router = APIRouter(prefix='/api/creation/projects/{project_id}')

    def authorize(value):
        if not value or not compare_digest(value.encode(), token.encode()):
            raise HTTPException(404)

    @router.get('/linked-media')
    def status_list(project_id: UUID):
        return imports.bindings.status(project_id)

    @router.post('/linked-imports')
    def start(project_id: UUID, value: SelectedMedia, x_opendirector_session: UUID = Header(),
              x_opendirector_media: str | None = Header(default=None)):
        authorize(x_opendirector_media)
        return imports.start(project_id, str(x_opendirector_session), value.files, value.expectedKind)

    @router.get('/linked-imports')
    def statuses(project_id: UUID, x_opendirector_session: UUID = Header()):
        return imports.statuses(project_id, str(x_opendirector_session))

    @router.get('/linked-imports/{import_id}')
    def status(project_id: UUID, import_id: UUID, x_opendirector_session: UUID = Header()):
        return imports.status(project_id, str(x_opendirector_session), import_id)

    @router.delete('/linked-imports/{import_id}')
    def cancel(project_id: UUID, import_id: UUID, x_opendirector_session: UUID = Header()):
        return imports.cancel(project_id, str(x_opendirector_session), import_id)

    @router.post('/linked-imports/{import_id}/retry')
    def retry(project_id: UUID, import_id: UUID, x_opendirector_session: UUID = Header()):
        return imports.retry(project_id, str(x_opendirector_session), import_id)

    @router.get('/linked-imports/{import_id}/content')
    def preview(project_id: UUID, import_id: UUID, x_opendirector_session: UUID = Header(),
                range_header: str | None = Header(default=None, alias='Range')):
        stream, metadata, check, close = imports.preview(project_id, str(x_opendirector_session), import_id)
        headers = {'Cache-Control': 'no-store', 'Accept-Ranges': 'bytes', 'X-Content-Type-Options': 'nosniff'}
        return media_response(stream, metadata, headers, range_header, close=close, check=check)

    return router
