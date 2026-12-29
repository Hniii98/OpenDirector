"""Desktop-only handoff of user-authorized media and session-scoped import operations."""
import asyncio
from hmac import compare_digest
from threading import Event
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from opendirector.application.library.linked_changes import ChangeMedia, LinkedRequest
from opendirector.domain.creation.assets import AssetRef
from opendirector.domain.creation.commands import Command
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.canvas_archive import CanvasArchives
from opendirector_api.creation import media_response, preview_until_disconnect


class SelectedMedia(BaseModel):
    model_config = ConfigDict(extra='forbid')
    files: list[str] = Field(min_length=1, repr=False)
    expectedKind: Literal['image', 'audio', 'video'] | None = None
    selectionId: UUID | None = None


class RelinkFolder(BaseModel):
    model_config = ConfigDict(extra='forbid')
    folder: str = Field(min_length=1, repr=False)
    targets: list[ChangeMedia] = Field(min_length=1)


class RelinkMedia(ChangeMedia):
    candidate: str = Field(min_length=1, repr=False)


class MediaDisclosure(BaseModel):
    model_config = ConfigDict(extra='forbid')
    command: Command
    confirmed: dict | None = None


class TimelineInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    editorId: UUID
    revision: int = Field(ge=1, strict=True)


class ArchiveSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: str = Field(repr=False)


class ArchiveExport(ArchiveSelection):
    canvas: str
    manifest: dict
    sources: dict[str, list[dict[str, str]]]


class ArchiveUpload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    token: UUID
    name: str
    kind: Literal['image', 'video', 'audio', 'file', 'text']


def linked_routes(imports, token, generation=None):
    router = APIRouter(prefix='/api/creation/projects/{project_id}')

    def authorize(value):
        if not token or not value or not compare_digest(value.encode(), token.encode()):
            raise HTTPException(404)

    @router.post('/linked-media/disclosure')
    def disclose(project_id: UUID, value: MediaDisclosure, x_opendirector_session: UUID = Header(),
                 x_opendirector_media: str | None = Header(default=None)):
        authorize(x_opendirector_media)
        command = value.command
        if command.projectId != project_id:
            raise HTTPException(404)
        session = str(x_opendirector_session)
        imports.projects.verify_session(project_id, session)
        scope = generation.disclosure(command)
        if value.confirmed is not None:
            if not scope or value.confirmed != scope:
                raise ProjectError('生成依据已变化，请重新检查。', 409, code='revision_conflict')
            generation.media_inputs.confirm(session, command, scope)
            return {'confirmed': True}
        return {'scope': scope}

    @router.post('/linked-media/actions')
    async def linked_action(project_id: UUID, value: LinkedRequest, x_opendirector_session: UUID = Header()):
        return await imports.request(project_id, str(x_opendirector_session), value)

    @router.get('/linked-media')
    def status_list(project_id: UUID):
        return imports.bindings.status(project_id)

    @router.post('/linked-media/relink')
    def relink(project_id: UUID, value: RelinkMedia, x_opendirector_session: UUID = Header(),
               x_opendirector_media: str | None = Header(default=None)):
        authorize(x_opendirector_media)
        return imports.changes.submit(project_id, str(x_opendirector_session), value.change(value.candidate))

    @router.post('/linked-media/relink-folder')
    def relink_folder(project_id: UUID, value: RelinkFolder, x_opendirector_session: UUID = Header(),
                      x_opendirector_media: str | None = Header(default=None)):
        authorize(x_opendirector_media)
        return imports.changes.submit_folder(project_id, str(x_opendirector_session),
                                             [target.change(value.folder) for target in value.targets])

    @router.post('/linked-media/consolidate')
    def consolidate(project_id: UUID, value: ChangeMedia, x_opendirector_session: UUID = Header()):
        return imports.changes.submit(project_id, str(x_opendirector_session), value.change())

    @router.get('/linked-media/operations/{operation_id}')
    def operation(project_id: UUID, operation_id: UUID, x_opendirector_session: UUID = Header()):
        return imports.changes.status(project_id, str(x_opendirector_session), operation_id)

    @router.post('/linked-imports')
    def start(project_id: UUID, value: SelectedMedia, x_opendirector_session: UUID = Header(),
              x_opendirector_media: str | None = Header(default=None)):
        authorize(x_opendirector_media)
        return imports.start(project_id, str(x_opendirector_session), value.files, value.expectedKind, value.selectionId)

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
    def preview(project_id: UUID, import_id: UUID, previewId: UUID | None = None,
                x_opendirector_session: UUID = Header(),
                range_header: str | None = Header(default=None, alias='Range')):
        stream, metadata, check, close = imports.preview(project_id, str(x_opendirector_session), import_id, previewId)
        headers = {'Cache-Control': 'no-store', 'Accept-Ranges': 'bytes', 'X-Content-Type-Options': 'nosniff'}
        return media_response(stream, metadata, headers, range_header, close=close, check=check)

    renders = imports.bindings.renders
    render = '/linked-media/renders/{operation_id}'

    @router.post(render)
    def begin_render(project_id: UUID, operation_id: UUID, value: TimelineInput,
                     x_opendirector_session: UUID = Header()):
        return renders.begin((project_id, str(x_opendirector_session), operation_id), value.editorId, value.revision)

    @router.get(render)
    def render_status(project_id: UUID, operation_id: UUID, x_opendirector_session: UUID = Header()):
        return renders.status((project_id, str(x_opendirector_session), operation_id))

    @router.get(render + '/inputs/{asset_id}')
    def render_input(project_id: UUID, operation_id: UUID, asset_id: UUID, x_opendirector_session: UUID = Header(),
                     range_header: str | None = Header(default=None, alias='Range')):
        stream, metadata = renders.reader((project_id, str(x_opendirector_session), operation_id), asset_id)
        headers = {'Cache-Control': 'no-store', 'Accept-Ranges': 'bytes', 'X-Content-Type-Options': 'nosniff'}
        return media_response(stream, metadata, headers, range_header, close=lambda: None)

    @router.post(render + '/finish')
    def finish_render(project_id: UUID, operation_id: UUID, x_opendirector_session: UUID = Header()):
        renders.finish((project_id, str(x_opendirector_session), operation_id))

    @router.post(render + '/output')
    def attach_render(project_id: UUID, operation_id: UUID, value: AssetRef,
                      x_opendirector_session: UUID = Header()):
        renders.attach((project_id, str(x_opendirector_session), operation_id), value)

    @router.delete(render)
    def release_render(project_id: UUID, operation_id: UUID, x_opendirector_session: UUID = Header()):
        renders.release(key=(project_id, str(x_opendirector_session), operation_id))

    archives = imports.archives = CanvasArchives(imports.assets)

    @router.post('/canvas-archives/export')
    async def save_archive(project_id: UUID, value: ArchiveExport, request: Request,
                           x_opendirector_media: str | None = Header(default=None)):
        authorize(x_opendirector_media)
        cancel = Event()
        try:
            await preview_until_disconnect(request, asyncio.to_thread(
                archives.export, project_id, value.path, value.manifest, value.canvas, value.sources, cancel=cancel))
            return {'saved': True}
        finally:
            cancel.set()

    @router.post('/canvas-archives/open')
    async def open_archive(project_id: UUID, value: ArchiveSelection, request: Request,
                           x_opendirector_session: UUID = Header(), x_opendirector_media: str | None = Header(default=None)):
        authorize(x_opendirector_media)
        cancel = Event()
        try:
            return await preview_until_disconnect(request, asyncio.to_thread(
                archives.unpack, str(x_opendirector_session), value.path, cancel=cancel))
        finally:
            cancel.set()

    @router.put('/canvas-archives/{operation_id}/uploads/{handle}')
    def stage(project_id: UUID, operation_id: UUID, handle: UUID, value: ArchiveUpload,
              x_opendirector_session: UUID = Header()):
        return archives.stage(project_id, str(x_opendirector_session), operation_id, value.token,
                              handle, value.name, value.kind)

    @router.delete('/canvas-archives/{operation_id}')
    def discard(project_id: UUID, operation_id: UUID, x_opendirector_session: UUID = Header()):
        archives.release(str(x_opendirector_session), operation_id)

    return router
