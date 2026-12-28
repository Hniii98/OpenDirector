"""Global skill library management API.

All mutating routes require an operationId and commit their receipt with the
change. Request bodies are bounded before JSON decoding or document parsing so
oversized uploads are rejected without reading the whole payload.
"""
import json
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from opendirector.application.library.skill_library import SkillLibrary, decode_skill_content
from opendirector.domain.creation.library_skills import (
    SKILL_MAX_INPUT_BYTES,
    SkillContentEncoding,
    SkillCopyRequest,
    SkillDeleteRequest,
    SkillImportRequest,
    SkillInputFormat,
    SkillPreviewRequest,
)
from opendirector.domain.projects import ProjectError

MAX_JSON_BODY_BYTES = 3 * 1024 * 1024


def _too_large() -> ProjectError:
    return ProjectError('技能请求体超过上限。', 413, code='skill_too_large')


def _invalid_request() -> ProjectError:
    return ProjectError('技能请求字段无效。', 422, code='invalid_input')


def _is_json(request: Request) -> bool:
    content_type = (request.headers.get('content-type') or '').split(';', 1)[0].strip().lower()
    return content_type == 'application/json' or content_type.endswith('+json')


def _format_from_request(request: Request) -> SkillInputFormat:
    content_type = (request.headers.get('content-type') or '').lower()
    return 'zip' if 'zip' in content_type else 'auto'


async def _read_limited(request: Request, limit: int) -> bytes:
    """Reject oversized bodies from Content-Length or streaming before decoding."""
    declared = request.headers.get('content-length')
    if declared is not None:
        try:
            size = int(declared)
        except ValueError:
            raise _invalid_request() from None
        if size < 0 or size > limit:
            raise _too_large()
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > limit:
            raise _too_large()
        chunks.append(chunk)
    return b''.join(chunks)


async def _read_json(request: Request, limit: int = MAX_JSON_BODY_BYTES) -> dict:
    data = await _read_limited(request, limit)
    if not data:
        raise _invalid_request()
    try:
        value = json.loads(data.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        raise _invalid_request() from None
    if not isinstance(value, dict):
        raise _invalid_request()
    return value


def _validate(model, payload: dict):
    try:
        return model.model_validate(payload)
    except (ValidationError, RecursionError):
        raise _invalid_request() from None


def _decode_format(value: SkillInputFormat | None, request: Request) -> SkillInputFormat:
    return value if value is not None else _format_from_request(request)


def skill_routes(projects) -> APIRouter:
    router = APIRouter(prefix='/api/library/skills', tags=['Global skill library'])
    skills = SkillLibrary(projects)

    @router.get('')
    def list_skills(
        source: str = Query(default='all', pattern='^(all|builtin|user|project)$'),
        projectId: UUID | None = Query(default=None),
        search: str = Query(default='', max_length=255),
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = Query(default=None, max_length=4096),
    ):
        return skills.list(source=source, project_id=projectId, search=search, limit=limit, cursor=cursor)

    @router.post('/preview')
    async def preview_skill(
        request: Request,
        projectId: UUID | None = Query(default=None),
        skillId: UUID | None = Query(default=None),
        format: Literal['auto', 'text', 'zip'] | None = Query(default=None),
    ):
        if _is_json(request):
            value = _validate(SkillPreviewRequest, await _read_json(request))
            data = decode_skill_content(value.content, value.encoding)
            selected_project = value.projectId if value.projectId is not None else projectId
            selected_skill = value.skillId if value.skillId is not None else skillId
            selected_format = value.format if format is None else format
        else:
            data = await _read_limited(request, SKILL_MAX_INPUT_BYTES)
            selected_project = projectId
            selected_skill = skillId
            selected_format = _decode_format(format, request)
        return await run_in_threadpool(
            skills.preview, data, format=selected_format,
            project_id=selected_project, skill_id=selected_skill,
        )

    @router.post('/import')
    async def import_skill(
        request: Request,
        operationId: str | None = Query(default=None, max_length=200),
        skillId: UUID | None = Query(default=None),
        expectedVersion: int | None = Query(default=None, ge=1),
        format: Literal['auto', 'text', 'zip'] | None = Query(default=None),
    ):
        if _is_json(request):
            value = _validate(SkillImportRequest, await _read_json(request))
            data = decode_skill_content(value.content, value.encoding)
            selected_operation = value.operationId if value.operationId is not None else operationId
            selected_skill = value.skillId if value.skillId is not None else skillId
            selected_version = value.expectedVersion if value.expectedVersion is not None else expectedVersion
            selected_format = value.format if format is None else format
        else:
            data = await _read_limited(request, SKILL_MAX_INPUT_BYTES)
            selected_operation = operationId
            selected_skill = skillId
            selected_version = expectedVersion
            selected_format = _decode_format(format, request)
        if not selected_operation:
            raise ProjectError('缺少 operationId。', 422, code='invalid_input')
        return await run_in_threadpool(
            skills.import_skill, data,
            operation_id=selected_operation, skill_id=selected_skill,
            expected_version=selected_version, format=selected_format,
        )

    @router.post('/{skill_id}/copy')
    async def copy_skill(
        skill_id: UUID,
        request: Request,
        operationId: str | None = Query(default=None, max_length=200),
        name: str | None = Query(default=None, max_length=128),
    ):
        selected_operation = operationId
        selected_name = name
        if _is_json(request) or request.headers.get('content-length') not in (None, '0'):
            value = _validate(SkillCopyRequest, await _read_json(request))
            selected_operation = value.operationId
            selected_name = value.name
        if not selected_operation or selected_name is None:
            raise _invalid_request()
        return await run_in_threadpool(
            skills.copy, skill_id, selected_name, operation_id=selected_operation,
        )

    @router.delete('/{skill_id}')
    async def delete_skill(
        skill_id: UUID,
        request: Request,
        operationId: str | None = Query(default=None, max_length=200),
        expectedVersion: int | None = Query(default=None, ge=1),
    ):
        selected_operation = operationId
        selected_version = expectedVersion
        if _is_json(request) or request.headers.get('content-length') not in (None, '0'):
            value = _validate(SkillDeleteRequest, await _read_json(request))
            selected_operation = value.operationId
            selected_version = value.expectedVersion
        if not selected_operation or selected_version is None:
            raise _invalid_request()
        return await run_in_threadpool(
            skills.delete, skill_id, expected_version=selected_version,
            operation_id=selected_operation,
        )

    @router.get('/{skill_id}/export')
    def export_skill(
        skill_id: UUID,
        version: int | None = Query(default=None, ge=1),
        projectId: UUID | None = Query(default=None),
    ):
        filename, payload = skills.export(skill_id, version, project_id=projectId)
        encoded = quote(filename, safe='')
        fallback = filename if filename.isascii() else 'skill.zip'
        return Response(
            content=payload,
            media_type='application/zip',
            headers={
                'Content-Disposition': f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}",
                'Cache-Control': 'no-store',
                'X-Content-Type-Options': 'nosniff',
            },
        )

    @router.get('/{skill_id}')
    def get_skill(
        skill_id: UUID,
        version: int | None = Query(default=None, ge=1),
        projectId: UUID | None = Query(default=None),
    ):
        return skills.get(skill_id, version, project_id=projectId)

    return router
