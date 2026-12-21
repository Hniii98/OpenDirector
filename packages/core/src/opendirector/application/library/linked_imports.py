"""Per-Host preparation and registration of user-selected original media."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from threading import RLock
from uuid import UUID, uuid4

from opendirector.application.library.creation_assets import CreationAssets
from opendirector.application.library.linked_changes import LinkedChanges, LinkedRequest
from opendirector.application.timeline.linked_render import TimelineRenders
from opendirector.domain.creation.assets import MediaMetadata
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.projects import ProjectError
from opendirector.ports.files import CHUNK_BYTES, file_signature
from opendirector.ports.gateway import gateway


@dataclass
class ImportTask:
    project_id: UUID
    session: str = field(repr=False)
    path: Path = field(repr=False)
    expected_kind: str | None
    id: UUID = field(default_factory=uuid4)
    command_id: UUID = field(default_factory=uuid4)
    status: str = 'preparing'
    kind: str | None = None
    metadata: MediaMetadata | None = None
    signature: tuple | None = None
    fingerprint: str | None = None
    progress: int = 0
    error: str | None = None

    def result(self):
        return dict(importId=self.id, commandId=self.command_id,
                    assetId=gateway().upload_asset_id(self.project_id, self.id), name=self.path.name,
                    status=self.status, kind=self.kind, metadata=self.metadata, bytesRead=self.progress,
                    preview=self.status == 'preparing' and self.signature is not None, errorCode=self.error,
                    retryable=bool(self.error) and (self.status in {'registering', 'registered'}
                                                    or self.status == 'failed' and self.fingerprint is None))


class LinkedImports:
    def __init__(self, projects, publish, *, pick=None):
        self.pick = pick
        self.projects = projects
        self.bindings = projects.media_bindings
        self.bindings.renders = TimelineRenders(projects)
        self.assets = CreationAssets(projects)
        self.changes = LinkedChanges(projects)
        self.archives = None
        self.publish = publish
        self.lock = RLock()
        self.tasks = {}
        self.pending = OrderedDict()
        self.probes = ThreadPoolExecutor(max_workers=1, thread_name_prefix='media-probe')
        self.verifiers = self.bindings.verifiers
        self.closed = False

    async def request(self, pid, session, value: LinkedRequest):
        action = value.action
        if action == 'status':
            return dict(links=self.bindings.status(pid), tasks=self.statuses(pid, session))
        if action == 'operation':
            return self.changes.status(pid, session, value.operationId)
        self.projects.verify_session(pid, session)
        if action in {'retry', 'cancel'}:
            return (self.retry if action == 'retry' else self.cancel)(pid, session, value.importId)
        if action == 'consolidate':
            return self.changes.submit(pid, session, value.targets[0].change())
        if self.pick is None:
            raise ProjectError('请在桌面应用中选择媒体。', 409, code='source_unauthorized')
        files = await self.pick(action)
        if not files:
            return dict(status='cancelled')
        if action == 'select':
            return dict(tasks=self.start(pid, session, files))
        if action == 'folder':
            return dict(operations=self.changes.submit_folder(pid, session,
                        [target.change(files[0]) for target in value.targets]))
        return self.changes.submit(pid, session, value.targets[0].change(files[0]))

    def start(self, pid, session, files, expected_kind=None):
        self.projects.verify_session(pid, session)
        with self.lock:
            if self.closed:
                raise ProjectError('导入服务已关闭。', 409, code='session_expired')
            tasks = [ImportTask(pid, session, Path(path), expected_kind) for path in files]
            for task in tasks:
                self.tasks[task.id] = task
                self.probes.submit(self._prepare, task)
            return [task.result() for task in tasks]

    def _get(self, pid, session, import_id):
        task = self.tasks.get(import_id)
        if not task or (task.project_id, task.session) != (pid, session):
            raise ProjectError('找不到该导入任务。', 404, code='missing_object')
        return task

    def status(self, pid, session, import_id):
        with self.lock:
            return self._get(pid, session, import_id).result()

    def statuses(self, pid, session):
        with self.lock:
            return [t.result() for t in self.tasks.values() if (t.project_id, t.session) == (pid, session)]

    def cancel(self, pid, session, import_id):
        with self.lock:
            task = self._get(pid, session, import_id)
            if task.status not in {'preparing', 'ready', 'cancelled'}:
                raise ProjectError('素材已进入登记阶段或已结束。', 409, code='import_closed')
            self.pending.pop(import_id, None)
            task.status = 'cancelled'
            return task.result()

    def retry(self, pid, session, import_id):
        with self.lock:
            task = self._get(pid, session, import_id)
            if not self.closed and task.status in {'registering', 'registered'} and task.error:
                task.error = None
                self.probes.submit(self._reconcile, task)
                return task.result()
        self.projects.verify_session(pid, session)
        with self.lock:
            task = self._get(pid, session, import_id)
            if self.closed or task.status != 'failed' or task.fingerprint is not None:
                raise ProjectError('请检查任务状态或重新选择文件。', 409, code='import_closed')
            task.status, task.progress, task.error = 'preparing', 0, None
            task.signature = task.kind = task.metadata = None
            self.probes.submit(self._prepare, task)
            return task.result()

    def _reconcile(self, task):
        """Settle the original command without taking a lease or issuing another import."""
        try:
            with self.assets.uploads.lock(task.project_id, task.id):
                active = self.bindings.activate(task.project_id, task.command_id)
                receipt = next((r.receipt for r in self.projects.records(task.project_id)
                                if r.command.commandId == task.command_id), None)
                aid = gateway().upload_asset_id(task.project_id, task.id)
                binding = self.bindings.binding(task.project_id, aid)
                with self.lock:
                    if not receipt or receipt.status != 'applied':
                        task.status, task.error = 'failed', 'import_closed'
                    elif active or binding and binding.command_id == task.command_id:
                        task.status, task.error = 'completed', None
                    else:
                        task.status, task.error = 'registered', 'source_unbound'
                if receipt:
                    self.publish(task.project_id)
        except Exception as error:
            self._fail(task, error)

    def _fail(self, task, error):
        with self.lock:
            if task.status in {'cancelled', 'completed'}:
                return
            task.error = getattr(error, 'code', None) or 'storage_unavailable'
            if task.status in {'preparing', 'ready'}:
                task.status = 'failed'

    def _prepare(self, task):
        try:
            with self.lock:
                if task.status != 'preparing':
                    return
            self.projects.verify_session(task.project_id, task.session)
            kind, metadata, signature = self.bindings.probe(task.path, task.expected_kind)
            with self.lock:
                if task.status != 'preparing':
                    return
                task.kind, task.metadata, task.signature = kind, metadata, signature
                self.pending[task.id] = task
                self.verifiers.submit(self._next)
        except Exception as error:
            self._fail(task, error)

    def _next(self):
        with self.lock:
            if not self.pending:
                return
            _, task = self.pending.popitem(last=False)
        try:
            self._hash(task)
        except Exception as error:
            self._fail(task, error)

    def _hash(self, task):
        self.projects.verify_session(task.project_id, task.session)
        with self.lock:
            if task.status != 'preparing':
                return
        with self.bindings.original(task.path) as stream:
            self._check_file(task, stream)
            digest = sha256()
            while chunk := stream.read(CHUNK_BYTES):
                with self.lock:
                    if task.status != 'preparing':
                        return
                    task.progress += len(chunk)
                digest.update(chunk)
            self._check_file(task, stream)
            if task.progress != task.metadata.size:
                raise ProjectError('原件长度已变化。', 409, code='content_changed')
            with self.lock:
                if task.status != 'preparing':
                    return
                task.fingerprint = 'sha256:' + digest.hexdigest()
                task.status = 'ready'
            self._register(task)

    @staticmethod
    def _check_file(task, stream):
        if file_signature(stream) != task.signature:
            raise ProjectError('原件内容已变化，请重新选择。', 409, code='content_changed')

    def _register(self, task):
        record = self.bindings.verified_record(kind=task.kind, metadata=task.metadata, fingerprint=task.fingerprint)
        cmd = parse_command(dict(type='asset.import', commandId=task.command_id, projectId=task.project_id,
                                 payload=dict(uploadHandle=task.id, expectedKind=task.kind, name=task.path.name)))
        with self.lock:
            if task.status != 'ready':
                return
            task.status = 'registering'
        with self.bindings.registration(cmd, record, task.path):
            receipt = self.assets.register_linked(cmd, record, session=task.session)
            with self.lock:
                if receipt.status != 'applied':
                    task.status = 'failed'
                    task.error = receipt.issues[0].code if receipt.issues else 'command_conflict'
                else:
                    task.status = 'registered'
            self.publish(task.project_id)
            active = self.bindings.activate(task.project_id, task.command_id, verified_signature=task.signature)
            with self.lock:
                if task.status == 'registered':
                    if active:
                        task.status = 'completed'
                    else:
                        task.error = 'storage_unavailable'

    def preview(self, pid, session, import_id):
        self.projects.verify_session(pid, session)
        with self.lock:
            task = self._get(pid, session, import_id)
            if task.status != 'preparing' or task.signature is None:
                raise ProjectError('暂存预览不可用。', 409, code='import_closed')
            if import_id in self.pending:
                self.pending.move_to_end(import_id, last=False)
            signature = task.signature
        with ExitStack() as stack:
            stream = stack.enter_context(self.bindings.original(task.path))

            def check():
                with self.lock:
                    if task.status != 'preparing' or task.signature is not signature:
                        raise ProjectError('暂存预览不可用。', 409, code='import_closed')
                self._check_file(task, stream)

            check()
            return stream, task.metadata, check, stack.pop_all().close

    def preparing_count(self):
        with self.lock:
            return sum(t.status in {'preparing', 'ready'} for t in self.tasks.values())

    def release(self, session=None):
        if self.archives:
            self.archives.release(session)
        self.bindings.renders.release(session)
        self.changes.release(session)
        with self.lock:
            for key, task in list(self.tasks.items()):
                if session is not None and task.session != session:
                    continue
                if task.status in {'preparing', 'ready'}:
                    self.cancel(task.project_id, task.session, key)
                del self.tasks[key]

    def close(self):
        with self.lock:
            self.closed = True
            self.release()
        self.probes.shutdown(wait=False, cancel_futures=True)
        self.verifiers.shutdown(wait=False, cancel_futures=True)
