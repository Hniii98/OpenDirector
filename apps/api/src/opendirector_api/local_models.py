import asyncio
import sys
import time
import traceback
from uuid import UUID

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from opendirector.application.providers.local_engines import (
    ComfyImageEngine, DeploymentControl, H3LiteEngine, LocalAction, LocalEngines,
)
from opendirector.application.providers.local_models import LocalModels
from opendirector.domain.providers.local_catalog import ActionName
from opendirector.domain.providers.local_models import CachedWeight, local_error
from opendirector.domain.projects import ProjectError
from opendirector.local_comfyui.errors import ComfyUIError


class ActionInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: ActionName
    deploymentId: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    acceptLicense: StrictBool = False
    models: StrictBool = False
    framework: StrictBool = False
    accelerated: StrictBool | None = None


class WeightRemoval(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    modelId: str = Field(min_length=1, max_length=200)
    revision: str = Field(pattern='^[a-f0-9]{40}$')
    confirm: StrictBool


class DeploymentInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    recipeId: str = Field(min_length=1, max_length=100)


class RootRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: str = Field(min_length=1, max_length=1024)
    move: StrictBool = True


def _translate(error: ComfyUIError) -> ProjectError:
    return ProjectError(str(error), error.status, code=error.code)


def _record_failure(manager, error: Exception) -> None:
    """Persist unexpected local-runtime failures beside the runtime logs."""
    try:
        path = manager.installer.layout.logs / 'api-errors.log'
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8') as handle:
            handle.write(f'{time.strftime("%Y-%m-%dT%H:%M:%S")} {error!r}\n')
            handle.write(traceback.format_exc())
            handle.write('\n')
    except OSError:
        pass


def _pick_folder() -> str | None:
    """Open the Windows folder picker on the machine running the API."""
    import ctypes
    from ctypes import wintypes

    class BrowseInfo(ctypes.Structure):
        _fields_ = [('hwndOwner', wintypes.HWND), ('pidlRoot', ctypes.c_void_p),
                    ('pszDisplayName', wintypes.LPWSTR), ('lpszTitle', wintypes.LPCWSTR),
                    ('ulFlags', wintypes.UINT), ('lpfn', ctypes.c_void_p),
                    ('lParam', wintypes.LPARAM), ('iImage', ctypes.c_int)]

    shell32 = ctypes.WinDLL('shell32')
    ole32 = ctypes.WinDLL('ole32')
    shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BrowseInfo)]
    shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
    shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
    shell32.SHGetPathFromIDListW.restype = wintypes.BOOL
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]

    ole32.CoInitialize(None)
    try:
        display = ctypes.create_unicode_buffer(1024)
        info = BrowseInfo()
        info.hwndOwner = None
        info.pszDisplayName = ctypes.cast(display, wintypes.LPWSTR)
        info.ulFlags = 0x00000001 | 0x00000010 | 0x00000040
        pidl = shell32.SHBrowseForFolderW(ctypes.byref(info))
        if not pidl:
            return None
        try:
            path = ctypes.create_unicode_buffer(1024)
            if not shell32.SHGetPathFromIDListW(pidl, path):
                return None
            return path.value or None
        finally:
            ole32.CoTaskMemFree(pidl)
    finally:
        ole32.CoUninitialize()


def local_model_routes(service: LocalModels, engines: LocalEngines, *images: ComfyImageEngine) -> APIRouter:
    router = APIRouter(prefix='/api/local-models')

    @router.get('/memory')
    async def memory() -> dict[str, str | int | None] | None:
        return await service.memory_usage()

    @router.get('/weights')
    async def weights() -> list[CachedWeight]:
        result = await service.weights()
        for engine in images:
            if weight := await asyncio.to_thread(engine.cached_weight):
                result.append(weight)
        return result

    @router.post('/weights/remove', status_code=204)
    async def remove_weights(value: WeightRemoval) -> None:
        if not value.confirm:
            raise local_error('local_weights_changed', 422)
        for engine in images:
            if (value.modelId, value.revision) == (engine.model.MODEL_ID, engine.model.REVISION) and engine.recipes():
                await engine.remove_cached_weight()
                return
        await service.remove_weights(value.modelId, value.revision)

    @router.get('/inventory')
    async def inventory() -> dict[str, object]:
        return await engines.inventory()

    @router.post('/control')
    async def control(value: DeploymentControl) -> dict[str, object]:
        return await engines.control(value)

    @router.get('/catalog')
    async def catalog() -> dict[str, object]:
        return engines.library()

    @router.get('/frameworks')
    async def frameworks() -> dict[str, object]:
        return {'frameworks': engines.frameworks()}

    @router.post('/frameworks/{framework_id}/install', status_code=202)
    async def install_framework(framework_id: str) -> dict[str, object]:
        return await engines.install_framework(framework_id)

    @router.post('/frameworks/{framework_id}/remove')
    async def remove_framework(framework_id: str) -> dict[str, object]:
        return await engines.remove_framework(framework_id)

    def setup_engine(recipe_id: str, *, require_supported: bool = False) -> H3LiteEngine:
        engine, recipe = engines.resolve(recipe_id)
        if not isinstance(engine, H3LiteEngine):
            raise local_error('local_model_recipe', 404)
        if require_supported and not recipe.platform_supported:
            raise local_error('local_model_platform')
        return engine

    @router.get('/recipes/{recipe_id}/setup')
    async def setup(recipe_id: str) -> dict[str, object]:
        engine = setup_engine(recipe_id)

        def read_setup():
            status = engine.manager.status()
            status['install'] = {'running': engine.installing, 'error': engine.failure, 'progress': engine.progress()}
            return {'catalog': engine.manager.catalog(), 'status': status}

        try:
            return await asyncio.to_thread(read_setup)
        except ComfyUIError as error:
            raise _translate(error) from None
        except Exception as error:
            _record_failure(engine.manager, error)
            raise

    @router.get('/recipes/{recipe_id}/hardware')
    async def hardware(recipe_id: str, capabilities: str | None = None):
        engine = setup_engine(recipe_id)
        selected = None if capabilities is None else [item for item in capabilities.split(',') if item]
        try:
            return await asyncio.to_thread(engine.manager.hardware, selected)
        except ValueError:
            raise _translate(ComfyUIError('local_h3_capabilities', status=422)) from None
        except ComfyUIError as error:
            raise _translate(error) from None

    @router.put('/recipes/{recipe_id}/root')
    async def set_root(recipe_id: str, body: RootRequest) -> dict[str, object]:
        engine = setup_engine(recipe_id, require_supported=True)
        try:
            return await asyncio.shield(engines.relocate_h3(engine, body.path, move=body.move))
        except ValueError as error:
            raise ProjectError(str(error), 422, code='local_h3_path') from None
        except ComfyUIError as error:
            raise _translate(error) from None
        except OSError as error:
            _record_failure(engine.manager, error)
            raise _translate(ComfyUIError('local_h3_path', detail=str(error))) from None

    @router.post('/recipes/{recipe_id}/pick-folder')
    async def pick_folder(recipe_id: str):
        engine = setup_engine(recipe_id)
        if sys.platform != 'win32':
            raise _translate(ComfyUIError('local_h3_folder_picker', status=501, detail=sys.platform))
        try:
            return {'path': await asyncio.to_thread(_pick_folder)}
        except Exception as error:
            _record_failure(engine.manager, error)
            raise _translate(ComfyUIError('local_h3_folder_picker', status=500, detail=str(error))) from None

    @router.get('/recipes/{recipe_id}/space')
    async def space(recipe_id: str, accelerated: bool = True):
        engine, recipe = engines.resolve(recipe_id)
        if engine not in images:
            raise local_error('local_model_recipe')
        installer = engine.manager.installer
        capabilities = list(recipe.capabilities)
        if accelerated and recipe.acceleration:
            capabilities.append('accelerated')
        files = installer.model_files(capabilities)
        return await asyncio.to_thread(installer.space_plan, files, capabilities=capabilities)

    @router.get('/recipes/{recipe_id}/logs')
    async def logs(recipe_id: str, response: Response, attempt: str = Query('', max_length=32),
                   previous: str = Query('', max_length=32),
                   cursor: str = Query('', pattern=r'^(?:[0-9]{1,18},){0,9}[0-9]{0,18}$')):
        response.headers['Cache-Control'] = 'no-store'
        offsets = [int(value) for value in cursor.split(',') if value]
        return await engines.logs(recipe_id, attempt, offsets, previous)

    @router.get('/recipes/{recipe_id}')
    async def deployment(recipe_id: str) -> dict[str, object]:
        return {'deployment': await engines.deployment(recipe_id)}

    @router.post('/recipes/{recipe_id}/actions')
    async def execute(recipe_id: str, value: ActionInput) -> dict[str, object]:
        return await engines.execute(recipe_id, LocalAction(
            action=value.action, deployment_id=value.deploymentId, capabilities=tuple(value.capabilities),
            accept_license=value.acceptLicense, models=value.models, framework=value.framework, accelerated=value.accelerated))

    @router.get('')
    async def status(library: bool = False) -> dict[str, object]:
        status = {**service.status(), 'catalogRevision': engines.catalog_revision}
        if library:
            status.update(await engines.snapshot())
        return status

    @router.post('', status_code=202)
    async def deploy(value: DeploymentInput):
        return dict(await service.deploy(value.recipeId))

    @router.post('/{deployment_id}/start', status_code=202)
    async def start(deployment_id: UUID):
        return dict(await service.start_deployment(str(deployment_id)))

    @router.post('/{deployment_id}/stop', status_code=204)
    async def stop(deployment_id: UUID):
        await service.stop(str(deployment_id))

    @router.delete('/{deployment_id}', status_code=204)
    async def remove(deployment_id: UUID):
        await service.remove(str(deployment_id))

    return router
