"""Scoped, verified provider inputs. No paths or authorization in project commands."""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from hashlib import sha256
import os
import shutil
from threading import Lock
from uuid import UUID, uuid5

from filelock import FileLock, Timeout

from opendirector.domain.creation.commands import command_fingerprint
from opendirector.domain.creation.validation import ContractError, validate_command
from opendirector.domain.projects import ProjectError
from opendirector.ports.gateway import gateway
from opendirector.application.library.creation_assets import CreationAssets, MAX_IN_MEMORY_INPUT_BYTES


def consent_required():
    return ProjectError('请确认发送的素材和目标服务。', 409, code='media_consent_required')


def destination(config, helper=None):
    storage = config.get('storage') or {}
    result = dict(provider={key: config.get(key) for key in ('id', 'modelId', 'url', 'protocol', 'connectionType')},
                  storage={key: storage.get(key) for key in ('bucket', 'region')} if storage else None)
    if helper is not None:
        result['helper'] = destination(helper)
    return result


def _unavailable():
    return ProjectError('生成输入已变化，请重新检查。', 409, code='storage_unavailable')


class GenerationInputs:
    def __init__(self, projects):
        self.projects = projects
        self.current = ContextVar('verified_provider_inputs', default=None)
        self.authorizations = {}
        self.lock = Lock()

    def scope(self, snapshot, references, config, *, local=False, helper=None, retained=()):
        path, _ = self.projects._published_manifest(snapshot.project.id)
        inputs = {}
        for asset in snapshot.assets:
            if asset.id not in references:
                continue
            prior = next((r for r in retained if r['assetId'] == str(asset.id)), None)
            if prior and prior['fingerprint'] != asset.fingerprint:
                raise consent_required()
            if os.path.lexists(path / asset.path):
                if prior:
                    inputs[str(asset.id)] = prior
                continue
            registration = self.projects.linked_command_id(asset)
            if registration:
                inputs[str(asset.id)] = dict(assetId=str(asset.id), commandId=str(registration),
                                             fingerprint=asset.fingerprint, name=asset.name)
            elif prior:
                raise _unavailable()
        if inputs:
            return dict(projectId=str(snapshot.project.id), purpose='generation',
                        inputs=list(inputs.values()), local=local, **destination(config, helper=helper))
        return None

    def confirm(self, session, command, scope):
        """Called only after the native confirmation of this exact disclosure."""
        self.projects.verify_session(command.projectId, session)
        with self.lock:
            if command.type.startswith('pipeline.'):
                execution = command.commandId if command.type == 'pipeline.start' else command.payload.executionId
                self.authorizations[command.projectId, execution] = (session, command_fingerprint(command), scope)
                return
            if command.type == 'job.recover':
                job_id = command.payload.jobId
                record = self._read(self._folder(command.projectId, job_id))
                if not record or record['scope'] != scope:
                    raise consent_required()
                self.authorizations[command.projectId, job_id] = (session, record['command'], scope)
                return
            self.authorizations[command.projectId, uuid5(command.commandId, 'job')] = (
                session, command_fingerprint(command), scope)

    def authorize_step(self, execution_id, command, scope):
        if scope['local']:
            return
        with self.lock:
            approval = self.authorizations.get((command.projectId, execution_id))
            if not approval or approval[2].get(str(command.payload.originItemId)) != scope:
                raise consent_required()
            self.authorizations[command.projectId, uuid5(command.commandId, 'job')] = (
                None, command_fingerprint(command), scope)

    def require_pipeline(self, pid, execution_id, session, command_fp, scopes):
        if any(not s['local'] for s in scopes.values()):
            with self.lock:
                approved = self.authorizations.get((pid, execution_id))
                if not command_fp or approved != (session, command_fp, scopes):
                    raise consent_required()

    def require(self, command, session, scope):
        if scope['local']:
            return
        with self.lock:
            if self.authorizations.get((command.projectId, uuid5(command.commandId, 'job'))) != (
                    session, command_fingerprint(command), scope):
                raise consent_required()

    def _folder(self, project_id, job_id):
        io = gateway()
        base = io.directory(io.child(self.projects.state_dir, 'creation-job-inputs'))
        return io.directory(io.child(base, f'{project_id}-{job_id}'))

    def _read(self, folder):
        try:
            return gateway().read_json(gateway().child(folder, 'inputs.json'))
        except FileNotFoundError:
            return None
        except (ValueError, OSError) as error:
            raise _unavailable() from error

    @contextmanager
    def use(self, snapshot, scope, folder=None):
        entries = {}
        for entry in scope['inputs']:
            asset = next((a for a in snapshot.assets if str(a.id) == entry['assetId']), None)
            if not asset or asset.fingerprint != entry['fingerprint']:
                raise _unavailable()
            entries[str(asset.id)] = asset
        token = self.current.set((snapshot, entries, folder))
        try:
            yield
        finally:
            self.current.reset(token)

    def asset(self, project_id, asset_id):
        current = self.current.get()
        if not current:
            return None
        snapshot, entries, folder = current
        asset = entries.get(str(asset_id))
        if asset is None or str(snapshot.project.id) != str(project_id):
            return None
        if asset.metadata.size > MAX_IN_MEMORY_INPUT_BYTES:
            raise ProjectError('原件体积超过当前操作内存上限，请先裁切或使用流式工具。', 413, code='media_too_large')
        if folder is None:
            stream, _ = CreationAssets(self.projects).open_media(asset.projectId, asset.id,
                                                                snapshot=snapshot, purpose='copy')
        else:
            stream = gateway().child(folder, str(asset.id)).open('rb')
        with stream:
            data = stream.read(asset.metadata.size + 1)
            if len(data) != asset.metadata.size or 'sha256:' + sha256(data).hexdigest() != asset.fingerprint:
                raise ProjectError('原件内容已变化，请确认替换。', 409, code='content_changed')
        return data, asset

    def require_ready(self, snapshot, scope):
        bindings = self.projects.media_bindings
        for item in scope['inputs']:
            asset = next(a for a in snapshot.assets if str(a.id) == item['assetId'])
            if not self.projects.linked_command_id(asset):
                continue
            try:
                if bindings is None:
                    raise ProjectError('请在本机重新关联原件。', 409, code='source_unbound')
                bindings.require_ready(asset, UUID(item['commandId']))
            except ProjectError as error:
                error.details = {**(error.details or {}), 'assetId': str(asset.id)}
                raise

    def _prepare_folder(self, folder, fingerprint):
        if folder.exists():
            previous = self._read(folder)
            if previous and previous['command'] != fingerprint:
                raise ProjectError('操作标识已用于其他输入。', 409, code='command_conflict')
            self.discard(folder)
        folder.mkdir()

    def freeze(self, snapshot, scope, command, session, accept, check_config, source, *, preflight=None):
        pid = command.projectId
        job_id = uuid5(command.commandId, 'job')
        folder = self._folder(pid, job_id)
        folder.parent.mkdir(exist_ok=True)
        with ExitStack() as claims:
            claim = FileLock(gateway().child(folder.parent, folder.name + '.lock'), timeout=0)
            try:
                claim.acquire()
            except Timeout:
                raise ProjectError('正在准备该生成任务。', 409, code='storage_busy') from None
            claims.callback(claim.release)
            prior = self.projects.replay(command)
            if prior is not None:
                return prior
            try:
                validate_command(command, snapshot)
                for entry in scope['inputs']:
                    asset = next(a for a in snapshot.assets if str(a.id) == entry['assetId'])
                    if asset.metadata.size > MAX_IN_MEMORY_INPUT_BYTES:
                        raise ProjectError('原件体积超过当前操作内存上限，请先裁切或使用流式工具。', 413, code='media_too_large')
                if preflight is not None:
                    with self.use(snapshot, scope):
                        preflight(snapshot)
            except (ContractError, ValueError, ProjectError) as failure:
                def reject(before, issue=failure):
                    if before != snapshot:
                        raise ContractError('revision_conflict', '生成依据已变化，请重新检查。')
                    raise issue
                return self.projects.commit(command, reject, session=session, source=source)
            self.require_ready(snapshot, scope)
            self.require(command, session, scope)
            fingerprint = command_fingerprint(command)
            self._prepare_folder(folder, fingerprint)
            folders = [folder]
            preparing = CreationAssets(self.projects)
            committing = False
            try:
                for entry in scope['inputs']:
                    asset = next(a for a in snapshot.assets if str(a.id) == entry['assetId'])
                    preparing.copy_input(snapshot, asset, gateway().child(folder, str(asset.id)), for_publication=True)
                try:
                    validate_command(command, snapshot)
                    with self.use(snapshot, scope, folder):
                        prepared = accept(snapshot)
                except (ContractError, ValueError, ProjectError) as failure:
                    def reject(before, issue=failure):
                        if before != snapshot:
                            raise ContractError('revision_conflict', '生成依据已变化，请重新检查。')
                        raise issue
                    return self.projects.commit(command, reject, session=session, source=source)
                accepted = prepared.jobs[len(snapshot.jobs):]
                for job in accepted:
                    target = self._folder(pid, job.id)
                    if job.id != job_id:
                        target_claim = FileLock(gateway().child(folder.parent, target.name + '.lock'), timeout=0)
                        try:
                            target_claim.acquire()
                        except Timeout:
                            raise ProjectError('正在准备该生成任务。', 409, code='storage_busy') from None
                        claims.callback(target_claim.release)
                        self._prepare_folder(target, fingerprint)
                        folders.append(target)
                        for entry in scope['inputs']:
                            frozen = gateway().child(folder, entry['assetId'])
                            copy = gateway().child(target, entry['assetId'])
                            try:
                                copy.hardlink_to(frozen)
                            except OSError:
                                shutil.copyfile(frozen, copy)
                    record = dict(command=fingerprint, scope=scope, input=job.inputFingerprint)
                    gateway().write_json(gateway().child(target, 'inputs.json'), record)
                    gateway().sync_directory(target)
                additions = tuple(job.model_copy(update={'recovery': 'review'}) for job in accepted)
                with self.projects._publication_lock(pid):
                    prior = self.projects.replay(command)
                    if prior is not None:
                        return prior
                    current = self.projects.snapshot(pid)
                    def same_spec_jobs(state):
                        return tuple(job for job in state.jobs if job.inputSnapshot.spec.id == command.payload.specId)

                    basis = current.model_copy(update={'jobs': snapshot.jobs, 'eventCursor': snapshot.eventCursor})
                    if basis != snapshot or same_spec_jobs(current) != same_spec_jobs(snapshot) or not check_config():
                        raise ProjectError('生成依据已变化，请重新检查。', 409, code='revision_conflict')
                    preparing.check_prepared(current)
                    self.require(command, session, scope)
                    committing = True
                    def publish(before):
                        if before != current:
                            raise ContractError('revision_conflict', '生成依据已变化，请重新检查。')
                        return prepared.model_copy(update={'jobs': before.jobs + additions, 'eventCursor': before.eventCursor})
                    result = self.projects.commit(command, publish, session=session, source=source)
                    committing = result.status == 'accepted'
                    if committing and not scope['local']:
                        with self.lock:
                            for job in accepted[1:]:
                                self.authorizations[pid, job.id] = (session, fingerprint, scope)
                    return result
            finally:
                if not committing:
                    for target in folders:
                        self.discard(target)

    @staticmethod
    def discard(folder):
        if folder.is_dir():
            for path in folder.iterdir():
                if path.name == 'inputs.json' or len(path.name) == 36:
                    gateway().child(folder, path.name).unlink(missing_ok=True)
            folder.rmdir()

    def recovery_scope(self, project_id, job_id):
        record = self._read(self._folder(project_id, job_id))
        return record['scope'] if record else None

    def requires_freeze(self, job):
        if job.revision == 1:
            return job.recovery == 'review'
        if not job.inputSnapshot.references:
            return False
        return any(original.recovery == 'review'
                   for record in self.projects.records(job.projectId)
                   if record.command.type == 'generation.submit' and job.id in record.receipt.jobIds
                   for original in record.snapshot.jobs if original.id == job.id)

    def validate_execution(self, job, config, *, helper=None):
        folder = self._folder(job.projectId, job.id)
        record = self._read(folder)
        if record is None:
            if folder.exists() or self.requires_freeze(job):
                raise _unavailable()
            return None
        scope = record['scope']
        if any(not gateway().child(folder, entry['assetId']).is_file() for entry in scope['inputs']):
            raise _unavailable()
        expected = destination(config, helper=helper)
        if (record['input'] != job.inputFingerprint
                or scope.get('provider') != expected.get('provider')
                or scope.get('storage') != expected.get('storage')
                or scope.get('helper') != expected.get('helper')):
            raise _unavailable()
        if not scope['local']:
            with self.lock:
                proof = self.authorizations.get((job.projectId, job.id))
                if not proof or proof[1:] != (record['command'], scope):
                    raise consent_required()
        return scope

    @contextmanager
    def execution(self, job, config, *, helper=None):
        scope = self.validate_execution(job, config, helper=helper)
        if scope is None:
            yield
            return
        folder = self._folder(job.projectId, job.id)
        with self.use(self.projects.snapshot(job.projectId), scope, folder):
            yield

    def complete(self, job):
        folder = self._folder(job.projectId, job.id)
        if folder.exists():
            self.discard(folder)
        with self.lock:
            self.authorizations.pop((job.projectId, job.id), None)

    def reconcile(self, snapshots=None, dispatch_claim=None):
        base = gateway().directory(gateway().child(self.projects.state_dir, 'creation-job-inputs'))
        if not base.is_dir():
            return
        for entry in list(base.iterdir()):
            if not entry.is_dir() or len(entry.name) != 73 or entry.name[36] != '-':
                continue
            try:
                project_id = UUID(entry.name[:36])
                job_id = UUID(entry.name[37:])
            except ValueError:
                continue
            with ExitStack() as claims:
                folder_claim = FileLock(gateway().child(base, entry.name + '.lock'), timeout=0)
                try:
                    folder_claim.acquire()
                except Timeout:
                    continue
                claims.callback(folder_claim.release)
                if dispatch_claim is not None:
                    job_claim = dispatch_claim(project_id, job_id)
                    try:
                        job_claim.acquire()
                    except Timeout:
                        continue
                    claims.callback(job_claim.release)
                if snapshots is not None and project_id in snapshots:
                    snapshot = snapshots[project_id]
                else:
                    try:
                        snapshot = self.projects.snapshot(project_id)
                    except ProjectError as error:
                        if error.status == 404:
                            snapshot = None
                        else:
                            continue
                    except OSError:
                        continue
                job = None if snapshot is None else next((j for j in snapshot.jobs if j.id == job_id), None)
                terminal = job is not None and (
                    job.status == 'succeeded'
                    or (job.status in {'failed', 'cancelled'} and job.recovery == 'retry' and not job.resumeAllowed)
                )
                if snapshot is None or job is None or terminal:
                    self.discard(entry)
                    with self.lock:
                        self.authorizations.pop((project_id, job_id), None)
