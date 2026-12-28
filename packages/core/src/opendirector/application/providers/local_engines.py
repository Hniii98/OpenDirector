import asyncio
import inspect
import json
import logging
import os
import shutil
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field
from filelock import FileLock, Timeout

from .deployment_logs import DeploymentLogs
from opendirector.application.providers.local_models import LocalModels
from opendirector.domain.providers.local_catalog import ActionName, Recipe, model_library
from opendirector.domain.providers.local_models import CachedWeight, local_error, recipe_requirement
from opendirector.domain.projects import ProjectError
from opendirector.local_comfyui import catalog
from opendirector.local_comfyui.models import h3_image, h3_lite, moss, qwen_image
from opendirector.local_comfyui.errors import ComfyUIError
from opendirector.local_comfyui.installer import managed_runtime_root, runtime_lock_path
from opendirector.local_comfyui.manager import ComfyUIManager
from opendirector.local_comfyui.image_base import ComfyImageManager
from opendirector.workspace_directories import is_reparse_or_link


logger = logging.getLogger(__name__)


def _remove_readonly(func, target, _):
    os.chmod(target, stat.S_IWRITE)
    func(target)


class DeploymentControl(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    recipeId: str = Field(min_length=1, max_length=200)
    deploymentId: str = Field(min_length=1, max_length=200)
    action: Literal['start', 'stop']


@dataclass(frozen=True, kw_only=True)
class LocalAction:
    action: ActionName
    deployment_id: str | None = None
    capabilities: tuple[str, ...] = ()
    accept_license: bool = False
    models: bool = False
    framework: bool = False
    accelerated: bool | None = None


class Engine(Protocol):
    catalog_revision: int

    async def execute(self, recipe: Recipe, command: LocalAction) -> None: ...

    def recipe_for_config(self, config: dict[str, object]) -> str | None: ...

    def recipes(self) -> list[Recipe]: ...

    async def deployment(self, recipe_id: str) -> dict[str, object] | None: ...

    def directories(self) -> dict[str, str]: ...


class LocalEngines:
    def __init__(self, *engines: Engine) -> None:
        self.engines = engines

    @property
    def catalog_revision(self) -> int:
        return sum(engine.catalog_revision for engine in self.engines)

    def job_metadata(self, config: dict[str, object]) -> dict[str, str]:
        matches = [(engine, key) for engine in self.engines if (key := engine.recipe_for_config(config))]
        if not matches:
            return {}
        engine, key = matches[0]
        owner, recipe = self.resolve(key)
        if len(matches) != 1 or owner is not engine or recipe.model_id != config['modelId']:
            raise local_error('local_model_recipe')
        return {'localEngine': recipe.engine, 'localRecipeId': key}

    def library(self) -> dict[str, object]:
        return {'models': model_library(recipe for engine in self.engines for recipe in engine.recipes())}

    def frameworks(self) -> list[dict[str, object]]:
        merged = {}
        for engine in self.engines:
            statuses = getattr(engine, 'frameworks', None)
            if not statuses:
                continue
            for item in statuses():
                framework_id = item['id']
                if framework_id not in merged:
                    merged[framework_id] = dict(item)
                    continue
                current = merged[framework_id]
                current['supported'] = bool(current.get('supported') or item.get('supported'))
                if item.get('installed'):
                    current.update(installed=True, installing=False, progress=None,
                                   state='installed', error=None)
                elif item.get('installing') and not current.get('installed'):
                    current.update(installing=True, state=item.get('state'),
                                   progress=item.get('progress') or current.get('progress'))
                if not current.get('error') and item.get('error'):
                    current['error'] = item.get('error')
                if not current.get('directory') and item.get('directory'):
                    current['directory'] = item.get('directory')
                if not current.get('version') and item.get('version'):
                    current['version'] = item.get('version')
        return list(merged.values())

    def _framework_engines(self, framework_id: str) -> list[object]:
        found = []
        for engine in self.engines:
            statuses = getattr(engine, 'frameworks', None)
            if statuses and any(item['id'] == framework_id for item in statuses()):
                found.append(engine)
        return found

    def _framework_status(self, framework_id: str) -> dict[str, object] | None:
        return next((item for item in self.frameworks() if item['id'] == framework_id), None)

    def _framework_groups(self, framework_id: str) -> list[list[tuple[object, dict[str, object]]]]:
        groups: dict[object, list[tuple[object, dict[str, object]]]] = {}
        for engine in self._framework_engines(framework_id):
            if isinstance(engine, ComfyEngine) and engine.lock.locked():
                raise local_error('local_framework_busy')
            status = next(item for item in engine.frameworks() if item['id'] == framework_id)
            directory = status.get('directory')
            key = (os.path.normcase(os.path.abspath(str(directory)))
                   if directory else f'engine:{id(engine)}')
            groups.setdefault(key, []).append((engine, status))
        return list(groups.values())

    async def install_framework(self, framework_id: str) -> dict[str, object]:
        groups = self._framework_groups(framework_id)
        if not groups:
            raise local_error('local_model_recipe', 404)
        status = self._framework_status(framework_id)
        if status is None or not status['supported']:
            raise local_error('local_model_platform')
        engines = self._framework_engines(framework_id)
        if any(getattr(engine, 'installing', False) for engine in engines):
            raise local_error('local_framework_busy')
        for group in groups:
            if all(item['installed'] or item['installing'] for _, item in group):
                continue
            owner = next((engine for engine, _ in group if hasattr(engine, 'install_framework')), None)
            if owner is None:
                raise local_error('local_model_recipe', 404)
            result = owner.install_framework(framework_id)
            if inspect.isawaitable(result):
                await result
        return self._framework_status(framework_id) or status

    async def remove_framework(self, framework_id: str) -> dict[str, object]:
        groups = self._framework_groups(framework_id)
        status = self._framework_status(framework_id)
        if not groups or status is None:
            raise local_error('local_model_recipe', 404)
        if not status['supported']:
            raise local_error('local_model_platform')
        engines = self._framework_engines(framework_id)
        if any(getattr(engine, 'framework_busy', lambda _: False)(framework_id) for engine in engines):
            raise local_error('local_framework_busy')
        for group in groups:
            owner = next((engine for engine, _ in group if hasattr(engine, 'remove_framework')), None)
            if owner is None:
                raise local_error('local_model_recipe', 404)
            result = owner.remove_framework(framework_id)
            if inspect.isawaitable(result):
                await result
        return self._framework_status(framework_id) or status

    async def snapshot(self) -> dict[str, object]:
        recipes = []
        deployments = []
        directories = {}
        for engine in self.engines:
            for recipe in engine.recipes():
                recipes.append(recipe)
                if not recipe.platform_supported:
                    continue
                directories[getattr(engine, 'directory_key', recipe.engine)] = engine.directories()
                record = await engine.deployment(recipe.id)
                if record:
                    deployments.append(record)
        return {'library': model_library(recipes), 'deployments': deployments, 'directories': directories,
                'frameworks': self.frameworks()}

    @staticmethod
    def public_record(record: dict[str, object]) -> dict[str, object]:
        return {key: record[key] for key in ('id', 'recipeId', 'state', 'installed', 'errorCode', 'capabilities', 'configId')
                if key in record}

    async def inventory(self) -> dict[str, object]:
        snapshot = await self.snapshot()
        return {'models': snapshot['library'],
                'deployments': [self.public_record(item) for item in snapshot['deployments']]}

    async def control(self, value: DeploymentControl) -> dict[str, object]:
        record = await self.deployment(value.recipeId)
        if not record or not record['installed'] or record['id'] != value.deploymentId:
            raise local_error('local_model_recipe')
        result = await self.execute(value.recipeId, LocalAction(action=value.action, deployment_id=value.deploymentId))
        deployment = result['deployment']
        return {'deployment': self.public_record(deployment) if deployment else None}

    async def logs(self, recipe_id, attempt, cursors, previous):
        engine, recipe = self.resolve(recipe_id)
        if not recipe.platform_supported:
            raise local_error('local_model_recipe', 404)
        source = DeploymentLogs(engine.directories()['logs'], recipe.id, comfy=recipe.engine == 'comfyui')
        return await asyncio.to_thread(source.read, attempt, cursors, previous)

    def _reserved_roots(self) -> set[Path]:
        roots = {managed_runtime_root('engines'), managed_runtime_root('cache')}
        for peer in self.engines:
            if isinstance(peer, ComfyImageEngine):
                roots.update((peer.manager.root, peer.manager.layout.models, managed_runtime_root(peer.model.FOLDER)))
            elif isinstance(peer, OmniEngine):
                roots.update((peer.service.backend.runtime, peer.service.backend.cache))
        return roots

    async def relocate_h3(self, engine: 'H3LiteEngine', path: str, *, move: bool) -> dict:
        async with engine.lock:
            with engine.manager.runtime_access(relocating=True):
                engine.check_idle()
                value = await asyncio.to_thread(engine.relocate, path, move=move, reserved=self._reserved_roots())
                value['install'] = {'running': False, 'error': None, 'progress': engine.progress()}
                return value

    def resolve(self, recipe_id: str) -> tuple[Engine, Recipe]:
        matches = [(engine, recipe) for engine in self.engines for recipe in engine.recipes()
                   if recipe.id == recipe_id]
        if len(matches) != 1:
            raise local_error('local_model_recipe', 404)
        return matches[0]

    async def deployment(self, recipe_id: str) -> dict[str, object] | None:
        engine, recipe = self.resolve(recipe_id)
        if not recipe.platform_supported:
            return None
        return await engine.deployment(recipe.id)

    async def execute(self, recipe_id: str, command: LocalAction) -> dict[str, dict[str, object] | None]:
        engine, recipe = self.resolve(recipe_id)
        if not recipe.platform_supported:
            raise local_error('local_model_recipe', 409)
        if command.accelerated is not None and (
            command.action not in ('start', 'deploy') or not recipe.acceleration
        ):
            raise local_error('local_model_recipe', 422)
        if (command.action not in recipe.actions
                or not set(command.capabilities).issubset(recipe.capabilities)
                or command.action != 'remove' and (command.models or command.framework)
                or command.action != 'deploy' and command.accept_license
                or command.action in ('start', 'stop', 'restart') and command.capabilities):
            raise local_error('local_model_recipe', 422)
        await engine.execute(recipe, command)
        return {'deployment': await engine.deployment(recipe_id)}


class OmniEngine:
    def __init__(self, service: LocalModels) -> None:
        self.service = service
        self.other_platform_recipes = getattr(service.backend, 'other_platform_recipes', ())

    @property
    def catalog_revision(self) -> int:
        return self.service.catalog_revision

    def recipe_for_config(self, config: dict[str, object]) -> str | None:
        record = self.service.for_config(config['id'])
        return record['recipeId'] if record else None

    def directories(self) -> dict[str, str]:
        return {'runtime': str(self.service.backend.root), 'weights': str(self.service.backend.cache),
                'logs': str(self.service.backend.root / 'logs')}

    def recipes(self) -> list[Recipe]:
        recipes = []
        for item in (*self.service.recipes.values(), *self.other_platform_recipes):
            is_local = item['id'] in self.service.recipes
            download_bytes, adapter_bytes, acceleration = self.service.recipe_download(item)
            recipes.append(Recipe(id=item['id'], model_id=item['modelId'], name=item['name'], kind=item['kind'],
                   engine='vllm-omni', backend=item.get('backend', 'metal'), capabilities=(item['operation'],),
                   actions=('deploy', 'start', 'stop', 'restart', 'remove'),
                   requirement=recipe_requirement(item),
                   setup=item.get('setup', 'standard'),
                   platform_supported=is_local and self.service.device['supported'],
                   download_bytes=download_bytes, adapter_bytes=adapter_bytes,
                   dependencies=tuple(dep['modelId'] for dep in item.get('dependencies', ())),
                   acceleration=acceleration,
                    experimental=item['experimental'], reference_audio=item['referenceAudio']))
        return recipes

    def _host_backend(self) -> str:
        first = next(iter(self.service.recipes.values()), {})
        return first.get('backend', 'metal')

    def frameworks(self) -> list[dict[str, object]]:
        result = {}
        runtime = self.service.catalog.get('runtime', {})
        version = (runtime.get('versions') or {}).get('vllm-omni') or runtime.get('id')
        for recipe in self.recipes():
            framework_id = f'{recipe.engine}-{recipe.backend}'
            if framework_id in result:
                continue
            host = recipe.backend == self._host_backend()
            supported = host and bool(self.service.device.get('supported'))
            state = self.service.runtime_state if supported else 'unavailable'
            installed = supported and state == 'ready'
            installing = supported and state == 'preparing'
            result[framework_id] = {
                'id': framework_id, 'engine': 'vllm-omni', 'backend': recipe.backend,
                'name': 'vLLM-Omni', 'version': version,
                'requirement': recipe.requirement, 'supported': supported,
                'installed': installed, 'installing': installing, 'state': state,
                'progress': self.service.runtime_progress if supported else None,
                'error': self.service.runtime_error if supported else None,
                'directory': str(self.service.backend.runtime) if supported else None,
            }
        return list(result.values())

    def framework_busy(self, framework_id: str) -> bool:
        status = next((item for item in self.frameworks() if item['id'] == framework_id), None)
        return bool(status and status['supported'] and self.service.runtime_busy())

    async def install_framework(self, framework_id: str) -> dict[str, object] | None:
        status = next((item for item in self.frameworks() if item['id'] == framework_id), None)
        if status is None:
            raise local_error('local_model_recipe', 404)
        if not status['supported']:
            raise local_error('local_model_platform')
        await self.service.install_runtime()
        return next((item for item in self.frameworks() if item['id'] == framework_id), None)

    async def remove_framework(self, framework_id: str) -> dict[str, object] | None:
        status = next((item for item in self.frameworks() if item['id'] == framework_id), None)
        if status is None:
            raise local_error('local_model_recipe', 404)
        if not status['supported']:
            raise local_error('local_model_platform')
        await self.service.remove_runtime()
        return next((item for item in self.frameworks() if item['id'] == framework_id), None)

    async def deployment(self, recipe_id: str) -> dict[str, object] | None:
        return next((record for record in self.service.deployments()
                     if record['recipeId'] == recipe_id), None)

    async def execute(self, recipe: Recipe, command: LocalAction) -> None:
        if command.models or command.framework or command.accept_license or command.capabilities:
            raise local_error('local_model_recipe', 422)
        if command.action == 'deploy':
            if command.deployment_id is not None:
                raise local_error('local_model_recipe', 422)
            await self.service.deploy(recipe.id, accelerated=command.accelerated)
            return
        key = command.deployment_id
        if not key or self.service.record(key)['recipeId'] != recipe.id:
            raise local_error('local_model_recipe', 404)
        if command.action == 'start':
            await self.service.start_deployment(key, accelerated=command.accelerated)
        elif command.action == 'restart':
            await self.service.restart(key)
        elif command.action == 'stop':
            await self.service.stop(key)
        elif command.action == 'remove':
            await self.service.remove(key)


class ComfyEngine:
    kind: str

    def __init__(self, manager: ComfyUIManager, host: LocalModels) -> None:
        self.manager = manager
        self._bind_logs()
        self.catalog_revision = 0
        self.device = host.device
        self.configs = host.configs
        self.busy = host.busy
        self.worker: threading.Thread | None = None
        self.runtime_worker: threading.Thread | None = None
        self.runtime_failure: str | None = None
        self.runtime_stage: str | None = None
        self.failure: str | None = None
        self.lock = asyncio.Lock()

    def shutdown(self, *, deadline: float) -> None:
        try:
            self.manager.shutdown(deadline=deadline)
        finally:
            for worker in (self.worker, self.runtime_worker):
                if worker is not None and worker.is_alive():
                    worker.join(max(0, deadline - time.monotonic()))
                    if worker.is_alive():
                        raise ComfyUIError('local_model_busy')

    def _bind_logs(self) -> None:
        self.logs = DeploymentLogs(self.manager.layout.logs, self.model.RECIPE_ID, comfy=True)
        self.manager.installer.on_output = self.logs.append_runtime_line

    def directories(self) -> dict[str, str]:
        return {'runtime': str(self.manager.layout.runtime), 'weights': str(self.manager.layout.models),
                'logs': str(self.manager.layout.logs)}

    async def deployment(self, recipe_id: str) -> dict[str, object] | None:
        if self.installing:
            progress = await asyncio.to_thread(self.progress)
            return {'id': recipe_id, 'recipeId': recipe_id, 'installed': False,
                    'state': 'downloading',
                    'progress': progress}
        status = await asyncio.to_thread(self.manager.status)
        capabilities = [key for key, enabled in status['capabilities'].items() if enabled]
        if not self.failure and not capabilities and (self.manager.layout.shared or not status['env_ready']) and not status['weights_bytes']:
            return None
        if status['running']:
            state = 'running'
        elif self.failure:
            state = 'failed'
        else:
            state = 'stopped'
        return {'id': recipe_id, 'recipeId': recipe_id, 'installed': status['installed'],
                'state': state, 'errorCode': self.failure_code,
                'capabilities': capabilities, 'totalBytes': status['weights_bytes']}

    @property
    def failure_code(self) -> str | None:
        if self.failure == 'local_runtime_in_use':
            return self.failure
        return 'local_model_download' if self.failure else None

    @property
    def installing(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    @property
    def framework_id(self) -> str:
        recipes = self.recipes()
        return f'comfyui-{recipes[0].backend if recipes else "cuda"}'

    @property
    def runtime_installing(self) -> bool:
        return self.runtime_worker is not None and self.runtime_worker.is_alive()

    def _framework_progress(self) -> dict[str, object] | None:
        transfer = self.manager.installer.transfer
        if transfer is not None:
            return transfer.snapshot or {'phase': 'downloading_package'}
        if self.runtime_stage == 'environment':
            return {'phase': 'checking_environment'}
        if self.runtime_stage == 'source':
            return {'phase': 'downloading_package'}
        if self.installing and not self.manager.installer.runtime_ready():
            return self.progress()
        return None

    def frameworks(self) -> list[dict[str, object]]:
        recipes = self.recipes()
        if not recipes:
            return []
        recipe = recipes[0]
        installer = self.manager.installer
        installed = installer.runtime_ready()
        installing = bool(self.runtime_installing or (self.installing and not installed))
        state = ('installed' if installed else 'failed' if self.runtime_failure else
                 'preparing' if installing else 'not_installed')
        return [{
            'id': self.framework_id, 'engine': 'comfyui', 'backend': recipe.backend,
            'name': 'ComfyUI', 'version': catalog.COMFYUI_VERSION,
            'requirement': recipe.requirement, 'supported': recipe.platform_supported,
            'installed': installed, 'installing': installing, 'state': state,
            'progress': self._framework_progress() if installing else None,
            'error': self.runtime_failure, 'directory': str(installer.layout.runtime),
        }]

    def framework_busy(self, framework_id: str) -> bool:
        if framework_id != self.framework_id:
            return False
        if self.installing or self.runtime_installing:
            return True
        if self.manager.supervisor.running() is not None:
            return True
        pids = self.manager.supervisor.pids_in(self.manager.installer.layout.portable)
        if pids is None or any(pid != os.getpid() for pid in pids):
            return True
        return any(self.busy(item['id']) for item in self.configs.list()
                   if item.get('protocol') == 'comfyui' and item.get('kind') == self.kind)

    def install_framework(self, framework_id: str) -> dict[str, object] | None:
        if framework_id != self.framework_id:
            raise local_error('local_model_recipe', 404)
        recipe = self.recipes()[0]
        if not recipe.platform_supported:
            raise local_error('local_model_platform')
        if self.manager.installer.runtime_ready():
            return next((item for item in self.frameworks() if item['id'] == framework_id), None)
        if self.runtime_installing:
            return next((item for item in self.frameworks() if item['id'] == framework_id), None)
        if self.installing:
            raise local_error('local_framework_busy')
        self.runtime_failure = None
        self.runtime_stage = 'source'

        def run() -> None:
            try:
                self.manager.installer.ensure_runtime(
                    progress=lambda step: setattr(self, 'runtime_stage', step))
                self.runtime_stage = None
            except Exception as error:
                logger.exception('ComfyUI framework installation failed')
                code = error.code if isinstance(error, ComfyUIError) else type(error).__name__
                self.runtime_failure = {
                    'local_h3_download': 'local_model_download',
                    'local_h3_source': 'local_model_runtime',
                    'local_h3_python': 'local_model_runtime',
                    'local_h3_space': 'local_model_disk',
                }.get(code, code)
                self.runtime_stage = None

        with self.manager.supervisor.while_open():
            self.runtime_worker = threading.Thread(target=run, name='local-comfy-runtime', daemon=True)
            self.runtime_worker.start()
        return next((item for item in self.frameworks() if item['id'] == framework_id), None)

    def remove_framework(self, framework_id: str) -> dict[str, object] | None:
        if framework_id != self.framework_id:
            raise local_error('local_model_recipe', 404)
        recipe = self.recipes()[0]
        if not recipe.platform_supported:
            raise local_error('local_model_platform')
        if self.framework_busy(framework_id):
            raise local_error('local_framework_busy')
        runtime = self.manager.installer.layout.runtime
        if runtime.exists() or runtime.is_symlink():
            lock_path = runtime_lock_path(self.manager.installer.layout)
            try:
                lock = FileLock(str(lock_path), timeout=0, thread_local=False)
                lock.acquire(timeout=0)
            except Timeout:
                raise local_error('local_framework_busy') from None
            try:
                if self.framework_busy(framework_id):
                    raise local_error('local_framework_busy')
                if is_reparse_or_link(runtime) or not runtime.is_dir():
                    raise OSError('runtime path is not a directory')
                shutil.rmtree(runtime, onerror=_remove_readonly)
            except OSError as error:
                logger.exception('Unable to remove shared ComfyUI framework')
                raise local_error('local_model_runtime') from error
            finally:
                lock.release()
        self.runtime_failure = None
        self.runtime_stage = None
        return next((item for item in self.frameworks() if item['id'] == framework_id), None)

    def progress(self) -> dict[str, object] | None:
        transfer = self.manager.installer.transfer
        if transfer is not None:
            return dict(transfer.snapshot) if transfer.snapshot else {'step': 'dependencies', 'phase': 'installing_dependencies',
                                         'sourceHost': transfer.index}
        try:
            value = json.loads(self.manager.installer.layout.state.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        progress = {key: value[key] for key in ('step', 'artifact', 'downloaded', 'total', 'percent') if key in value}
        if host := self.manager.installer.source_host:
            progress['sourceHost'] = host
        return progress

    def connections(self) -> list[dict[str, object]]:
        return [item for item in self.configs.list() if self.recipe_for_config(item)]

    def check_idle(self) -> None:
        if self.installing or any(
            self.busy(item['id']) for item in self.configs.list()
            if item['protocol'] == 'comfyui' and item['kind'] == self.kind
            and (self.kind == 'video' or not item.get('modelId') or item['modelId'] == self.model.MODEL_ID)
        ):
            raise local_error('local_model_busy')

    def install_runtime(self, capabilities: list[str] | None) -> None:
        self.logs.mark('environment', begin=True)
        last = None

        def progress(event):
            nonlocal last
            step = event['step']
            artifact = event.get('artifact', '')
            key = (step, artifact, event.get('percent', 0) // 5)
            if key == last:
                return
            if step == 'weights':
                if not last or last[0] != step:
                    self.logs.mark('download')
                self.logs.append_runtime_line(f"weights {artifact} {event['downloaded']}/{event['total']} B")
            else:
                self.logs.append_runtime_line(f'ComfyUI {catalog.COMFYUI_VERSION} [{step}]')
            last = key

        try:
            self.manager.installer.install(accept_license=True, capabilities=capabilities, progress=progress)
        except Exception as error:
            code = error.code if isinstance(error, ComfyUIError) else type(error).__name__
            self.logs.append_runtime_line(f'ERROR [{code}]')
            raise

    def register_connection(self, capabilities: list[str] | None, allow_stopped: bool) -> dict[str, object]:
        try:
            value = self.manager.connection(capabilities, require_running=not allow_stopped)
        except LookupError:
            error = ComfyUIError('local_h3_not_running')
            raise ProjectError(str(error), 409, code=error.code) from None
        if not value['localCapabilities']:
            error = ComfyUIError('local_h3_not_installed')
            raise ProjectError(str(error), 409, code=error.code)
        existing = next(iter(self.connections()), None)
        with self.manager.supervisor.while_open():
            saved = self.configs.save(value['kind'], value['url'], value['modelId'], '',
                                     existing['id'] if existing else None, connection_type='self_hosted',
                                     protocol='comfyui', auth_mode='none', local_capabilities=value['localCapabilities'])
            self.catalog_revision += 1
            return saved

    async def stop(self) -> None:
        async with self.lock:
            self.check_idle()
            try:
                await asyncio.to_thread(self.manager.stop)
            except ComfyUIError as error:
                raise ProjectError(str(error), error.status, code=error.code) from None
            self.logs.mark('stopped')
            self.catalog_revision += 1


class H3LiteEngine(ComfyEngine):
    kind = 'video'
    model = h3_lite
    manager: h3_lite.H3LiteManager

    def recipes(self) -> list[Recipe]:
        return [h3_lite.library_recipe(system=self.device['platform'], arch=self.device['arch'])]

    def relocate(self, path: str, *, move: bool, reserved: set[Path]) -> dict:
        if self.runtime_installing:
            raise local_error('local_framework_busy')
        status = self.manager.relocate(path, move=move, reserved=reserved)
        self._bind_logs()
        return status

    def recipe_for_config(self, config: dict[str, object]) -> str | None:
        if (config.get('protocol') == 'comfyui' and config.get('kind') == 'video'
                and config.get('modelId') == h3_lite.MODEL_ID and config.get('localCapabilities')
                and urlsplit(config['url']).hostname == '127.0.0.1'):
            return self.recipes()[0].id
        return None

    def begin_install(self, accept_license: bool, capabilities: list[str]) -> None:
        if not accept_license:
            error = ComfyUIError('local_h3_license')
            raise ProjectError(str(error), 409, code=error.code)
        if not set(capabilities).issubset(h3_lite.CAPABILITY_IDS):
            raise local_error('local_model_recipe', 422)
        self.failure = None

        def run() -> None:
            try:
                self.install_runtime(capabilities or None)
                self.register_connection(None, True)
                self.logs.mark('stopped')
            except Exception as error:
                logger.exception('H3 installation or registration failed')
                self.failure = error.code if getattr(error, 'code', None) == 'local_runtime_in_use' else str(error)
                self.logs.mark('failed', error=self.failure_code)

        with self.manager.supervisor.while_open():
            self.worker = threading.Thread(target=run, name='local-h3-install', daemon=True)
            self.worker.start()

    async def execute(self, recipe: Recipe, command: LocalAction) -> None:
        if command.deployment_id != (None if command.action == 'deploy' else recipe.id):
            raise local_error('local_model_recipe', 404)
        if command.action == 'stop':
            await self.stop()
            return
        async with self.lock:
            self.check_idle()
            capabilities = list(command.capabilities)
            try:
                if command.action == 'deploy':
                    return self.begin_install(command.accept_license, capabilities)
                if command.action in ('start', 'restart'):
                    if command.action == 'restart':
                        await asyncio.to_thread(self.manager.stop)
                        self.catalog_revision += 1
                    self.logs.mark('start', begin=True)
                    try:
                        await asyncio.to_thread(self.manager.start)
                        self.check_idle()
                        await asyncio.to_thread(self.register_connection, None, False)
                    except Exception:
                        self.logs.mark('failed', error='local_model_start')
                        raise
                    self.logs.mark('service')
                    return
                if command.action != 'remove' or not (capabilities or command.models or command.framework):
                    raise local_error('local_model_recipe', 422)
                if not set(capabilities).issubset(h3_lite.CAPABILITY_IDS):
                    raise local_error('local_model_recipe', 422)
                value = await asyncio.to_thread(self.manager.uninstall, capabilities or None,
                                                models=command.models, framework=command.framework)
                self.failure = None
                if not any(value.capabilities.values()) or command.framework:
                    for item in self.connections():
                        self.configs.delete(item['id'])
                        self.catalog_revision += 1
                elif self.connections():
                    self.check_idle()
                    await asyncio.to_thread(self.register_connection, None, True)
            except ComfyUIError as error:
                raise ProjectError(str(error), error.status, code=error.code) from None


class ComfyImageEngine(ComfyEngine):
    kind = 'image'
    manager: ComfyImageManager
    install_accelerated = True
    starting = False

    def cached_weight(self) -> CachedWeight | None:
        if not self.recipes() or not self.manager.layout.models.is_dir():
            return None
        status = self.manager.installer.status()
        if not status.weights_bytes:
            return None
        return CachedWeight(modelId=self.model.MODEL_ID, revision=self.model.REVISION,
                            path=str(self.manager.layout.models), bytes=status.weights_bytes,
                            complete=status.weights_ready, recipeIds=[self.directory_key],
                            inUse=self.installing or not self.manager.removed, cleanupAvailable=True)

    async def remove_cached_weight(self) -> None:
        async with self.lock:
            self.check_idle()
            weight = await asyncio.to_thread(self.cached_weight)
            if not weight:
                raise local_error('local_weights_changed')
            if weight.inUse or self.connections():
                raise local_error('local_weights_busy')
            await asyncio.to_thread(self.manager.remove, models=True, framework=False)

    def recipe_for_config(self, config: dict[str, object]) -> str | None:
        if (config.get('protocol') == 'comfyui' and config.get('kind') == 'image'
                and config.get('modelId') == self.model.MODEL_ID and 't2i' in (config.get('localCapabilities') or [])
                and urlsplit(config['url']).hostname == '127.0.0.1' and self.recipes()):
            return self.directory_key
        return None

    async def deployment(self, recipe_id: str) -> dict[str, object] | None:
        if not self.installing and not self.failure and self.manager.removed:
            return None
        record = await super().deployment(recipe_id)
        if record:
            if record['state'] == 'running':
                record['state'] = 'ready'
            record['accelerated'] = self.install_accelerated if self.installing else self.manager.accelerated
            record['configId'] = next((item['id'] for item in self.connections()), None)
            if self.starting:
                record.update(state='starting', progress={'phase': 'launching_process'})
                return record
            if self.failure:
                record.update(state='failed', errorCode=self.failure)
            if progress := record.get('progress'):
                step = progress.get('step')
                if step == 'weights':
                    progress.update(phase='downloading_weights', completedBytes=progress.get('downloaded'),
                                    totalBytes=progress.get('total'))
                elif step == 'package':
                    record['state'] = 'downloading'
                elif step == 'dependencies':
                    record['state'] = 'preparing'
                elif step == 'installed':
                    record.update(state='starting', progress={'phase': 'launching_process'})
                else:
                    record.update(state='preparing', progress={'phase': 'creating_environment',
                                                              'sourceHost': progress.get('sourceHost', '')})
        return record

    def install(self, accelerated: bool) -> None:
        try:
            capabilities = list(self.recipes()[0].capabilities)
            if accelerated:
                capabilities.append('accelerated')
            self.install_runtime(capabilities)
            self.logs.mark('start')
            self.start_and_connect(accelerated)
        except Exception as error:
            logger.exception('%s installation or startup failed', self.directory_key)
            if isinstance(error, ProjectError):
                self.failure = error.code
            else:
                self.failure = {'local_h3_space': 'local_model_disk', 'local_h3_source': 'local_model_runtime',
                                'local_h3_python': 'local_model_runtime'}.get(getattr(error, 'code', None), 'local_model_download')

            self.logs.mark('failed', error=self.failure)

    def start_and_connect(self, accelerated: bool | None) -> None:
        try:
            self.manager.start(accelerated)
            self.logs.mark('service')
            try:
                self.register_connection(None, False)
            except Exception:
                self.manager.stop()
                raise
            self.failure = None
        except (ComfyUIError, OSError) as error:
            raise local_error('local_model_start') from error

    async def execute(self, recipe: Recipe, command: LocalAction) -> None:
        if command.deployment_id != (None if command.action == 'deploy' else recipe.id):
            raise local_error('local_model_recipe', 404)
        if command.action == 'stop':
            await self.stop()
            self.failure = None
            return
        async with self.lock:
            self.check_idle()
            if command.action == 'remove':
                try:
                    await asyncio.to_thread(self.manager.remove, models=command.models, framework=command.framework)
                except ComfyUIError as error:
                    raise ProjectError(str(error), error.status, code=error.code) from None
                for item in self.connections():
                    self.configs.delete(item['id'])
                    self.catalog_revision += 1
                self.failure = None
                return
            if command.action == 'deploy':
                if await asyncio.to_thread(self.manager.supervisor.running):
                    raise local_error('local_model_busy')
                await asyncio.to_thread(self.manager.installer.select_profile)
                self.failure = None
                self.install_accelerated = bool(recipe.acceleration) and command.accelerated is not False
                with self.manager.supervisor.while_open():
                    self.worker = threading.Thread(target=self.install, args=(self.install_accelerated,),
                                                   name=f'{recipe.id}-install', daemon=True)
                    self.worker.start()
                return
            self.failure = None
            self.starting = True
            try:
                self.logs.mark('start', begin=True)
                if command.action == 'restart':
                    await asyncio.to_thread(self.manager.stop)
                await asyncio.to_thread(self.start_and_connect, command.accelerated)
            except Exception as error:
                code = error.code if isinstance(error, (ProjectError, ComfyUIError)) else 'local_model_start'
                if code != 'local_model_busy':
                    self.failure = code
                self.logs.mark('failed', error=code)
                if isinstance(error, ComfyUIError):
                    raise ProjectError(str(error), error.status, code=code) from None
                raise
            finally:
                self.starting = False


class MossEngine(ComfyImageEngine):
    model = moss
    directory_key = moss.RECIPE_ID

    def recipes(self) -> list[Recipe]:
        if not catalog.supported_host(self.device['platform'], self.device['arch']):
            return []
        return [Recipe(
            id=moss.RECIPE_ID, model_id=moss.MODEL_ID, name='MOSS-Image-SFT', kind='image',
            engine='comfyui', backend='cuda', capabilities=('t2i',), acceleration='available',
            actions=('deploy', 'start', 'stop', 'restart', 'remove'), platform_supported=True,
            requirement=catalog.HOST_REQUIREMENT, download_bytes=catalog.artifact_bytes(self.manager.installer.profile.artifacts),
            memory_profile=self.manager.memory_profile,
            adapter_bytes=moss.LORA.size,
        )]


class FixedImageEngine(ComfyImageEngine):
    license = None

    @property
    def directory_key(self):
        return self.model.RECIPE_ID

    def recipes(self) -> list[Recipe]:
        if not catalog.supported_host(self.device['platform'], self.device['arch']):
            return []
        return [Recipe(
            id=self.directory_key, model_id=self.model.MODEL_ID, name=self.model.MODEL_ID.split('/')[-1], kind='image',
            engine='comfyui', backend='cuda', capabilities=self.model.CAPABILITIES,
            actions=('deploy', 'start', 'stop', 'restart', 'remove'), platform_supported=True,
            requirement=catalog.HOST_REQUIREMENT, download_bytes=catalog.artifact_bytes(self.model.ARTIFACTS),
            experimental=True, license=self.license,
        )]


class H3ImageEngine(FixedImageEngine):
    model = h3_image


class QwenImageEngine(FixedImageEngine):
    model = qwen_image
    license = qwen_image.LICENSE

    async def execute(self, recipe: Recipe, command: LocalAction) -> None:
        if command.action == 'deploy' and not command.accept_license:
            raise local_error('local_qwen_image_license', 422)
        await super().execute(recipe, command)
