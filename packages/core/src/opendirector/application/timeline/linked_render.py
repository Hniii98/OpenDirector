"""Per-publication verification of the originals consumed by the client renderer."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import os
from threading import Condition, Event, Lock
from typing import Callable, ContextManager
from uuid import UUID

from opendirector.application.library.creation_assets import CreationAssets
from opendirector.domain.projects import ProjectError
from .creation_timeline import timeline_source_refs


def stale():
    return ProjectError('时间线或输入已变化，请重新导出。', 409, code='render_stale')


def document(snapshot, editor_id, revision):
    for doc in snapshot.editorDocuments:
        if doc.id == editor_id and doc.kind == 'timeline' and doc.revision == revision:
            return doc
    raise stale()


class RangeReader:
    """Each response has its own offset. Only seek + read share the pinned handle."""
    def __init__(self, render, asset_id):
        self.render = render
        self.asset_id = asset_id
        self.offset = 0

    def seek(self, offset):
        self.offset = offset

    def read(self, size):
        with self.render.lock:
            self.render.require_reading()
            stream = self.render.streams[self.asset_id]
            try:
                with self.render.read_lease() as check:
                    stream.seek(self.offset)
                    data = stream.read(size)
                    check()
                if len(data) != size:
                    raise stale()
            except Exception:
                self.render.cancelled.set()
                self.render.close()
                raise
            self.offset += size
            return data


@dataclass
class Render:
    editor_id: UUID
    revision: int
    refs: tuple
    originals: dict
    outputs_before: set
    read_lease: Callable[[], ContextManager[Callable[[], None]]]
    streams: dict = field(default_factory=dict)
    evidence: dict = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)
    cancelled: Event = field(default_factory=Event)
    future: object = None
    output: object = None
    finished: bool = False
    progress: int = 0

    def check(self):
        if self.cancelled.is_set():
            raise stale()

    def require_reading(self):
        self.check()
        if self.finished or not self.future.done():
            raise stale()
        self.future.result()

    def close(self):
        with ExitStack() as stack:
            for stream in self.streams.values():
                stack.callback(stream.close)
            self.streams.clear()

    def verify(self, bindings):
        streams = {}
        with ExitStack() as stack, self.read_lease() as check_lease:
            for aid, (asset, command_id) in self.originals.items():
                self.check()
                start = self.progress

                def progress(offset, *, base=start):
                    self.check()
                    check_lease()
                    self.progress = base + offset

                stream = stack.enter_context(
                    bindings.open_media(asset, command_id, purpose='render', check=progress))
                self.progress = start + asset.metadata.size
                self.evidence[aid] = (asset, command_id, stream.binding_version)
                streams[aid] = stream
            with self.lock:
                self.check()
                check_lease()
                self.streams = streams
                stack.pop_all()

    def validate(self, projects, snapshot):
        self.check()
        doc = document(snapshot, self.editor_id, self.revision)
        if timeline_source_refs(doc.data) != self.refs:
            raise stale()
        assets = CreationAssets(projects)
        assets._prepared.update(self.evidence)
        assets.check_prepared(snapshot)


class TimelineRenders:
    def __init__(self, projects):
        self.projects = projects
        self.lock = Lock()
        self.idle = Condition(self.lock)
        self.active = {}
        self.starting = {}
        self._running = set()

    def begin(self, key, editor_id, revision):
        token = object()
        with self.lock:
            self.starting[token] = key
        try:
            return self._begin(key, editor_id, revision, token)
        finally:
            with self.lock:
                self.starting.pop(token, None)

    def _begin(self, key, editor_id, revision, token):
        pid, session, _ = key
        self.projects.verify_session(pid, session)
        snapshot = self.projects.snapshot(pid)
        doc = document(snapshot, editor_id, revision)
        refs = timeline_source_refs(doc.data)
        path, _ = self.projects._published_manifest(pid)
        originals = {}
        for ref in refs:
            asset = CreationAssets._reference(snapshot, ref)
            if os.path.lexists(path / asset.path):
                continue
            registration = self.projects.linked_command_id(asset)
            if not registration:
                raise ProjectError('时间线素材缺失。', 409, code='storage_unavailable')
            originals[asset.id] = (asset, registration)
        with self.lock:
            if token not in self.starting:
                raise stale()
            current = self.active.get(key)
            if current:
                if (current.editor_id, current.revision, current.refs) != (editor_id, revision, refs):
                    raise stale()
            elif not originals:
                return dict(status='managed')
            else:
                @contextmanager
                def read_lease():
                    with self.projects.local.lease_db_read() as db:
                        def check():
                            self.projects._lease(db, pid, path, session)
                        check()
                        yield check

                current = Render(editor_id, revision, refs, originals, {a.id for a in snapshot.assets}, read_lease)
                bindings = self.projects.media_bindings
                self._running.add(key)

                def run_verify(task=current, target=bindings, render_key=key):
                    try:
                        task.verify(target)
                    finally:
                        with self.lock:
                            self._running.discard(render_key)
                            self.idle.notify_all()

                try:
                    current.future = bindings.verifiers.submit(run_verify)
                except BaseException:
                    self._running.discard(key)
                    self.idle.notify_all()
                    raise

                def finish_running(_done, render_key=key):
                    with self.lock:
                        self._running.discard(render_key)
                        self.idle.notify_all()

                current.future.add_done_callback(finish_running)
                self.active[key] = current
        return self.status(key)

    def _get(self, key):
        with self.lock:
            task = self.active.get(key)
        if not task:
            raise stale()
        return task

    def status(self, key):
        task = self._get(key)
        with task.lock:
            task.check()
            if task.finished:
                return dict(status='finished')
            sizes = {str(aid): asset.metadata.size for aid, (asset, _) in task.originals.items()}
            if not task.future.done():
                return dict(status='verifying', bytesRead=task.progress, total=sum(sizes.values()))
            task.future.result()
            return dict(status='ready', sizes=sizes)

    def reader(self, key, asset_id):
        self.projects.verify_session(*key[:2])
        task = self._get(key)
        with task.lock:
            task.require_reading()
            if asset_id not in task.streams:
                raise stale()
            task.streams[asset_id].check()
            return RangeReader(task, asset_id), task.originals[asset_id][0].metadata

    def finish(self, key):
        task = self._get(key)
        with task.lock:
            if task.finished:
                return
            try:
                task.require_reading()
                self.projects.verify_session(*key[:2])
                task.validate(self.projects, self.projects.snapshot(key[0]))
                for stream in task.streams.values():
                    stream.check()
                task.finished = True
            except Exception:
                task.cancelled.set()
                raise
            finally:
                task.close()

    def attach(self, key, output):
        self.projects.verify_session(*key[:2])
        task = self._get(key)
        snapshot = self.projects.snapshot(key[0])
        with task.lock:
            if (not task.finished or output.assetId in task.outputs_before
                    or task.output is not None and output != task.output):
                raise stale()
            task.validate(self.projects, snapshot)
            asset = CreationAssets._reference(snapshot, output)
            if asset.kind != 'video' or asset.provenance.source != 'upload':
                raise stale()
            CreationAssets(self.projects).require_managed_output(snapshot, asset)
            task.output = output

    def publication(self, key, payload):
        with self.lock:
            task = self.active.get(key)
        if not task:
            return None
        with task.lock:
            if not task.finished or task.editor_id != payload.editorId or task.output != payload.asset:
                raise stale()
            task.validate(self.projects, self.projects.snapshot(key[0]))
            return task

    def active_count(self):
        with self.lock:
            pending = sum(1 for k, t in self.active.items()
                          if not t.finished and not t.cancelled.is_set() and k not in self._running)
            return len(self.starting) + len(self._running) + pending

    def release(self, session=None, *, key=None):
        with self.lock:
            for token, pending in list(self.starting.items()):
                if (key is None or key == pending) and (session is None or session == pending[1]):
                    del self.starting[token]
            tasks = [(k, self.active.pop(k)) for k in list(self.active)
                     if (key is None or key == k) and (session is None or session == k[1])]
        for render_key, task in tasks:
            task.cancelled.set()
            if task.future.cancel():
                with self.lock:
                    self._running.discard(render_key)
                    self.idle.notify_all()
            with task.lock:
                task.close()

    def close(self):
        self.release()
        with self.lock:
            while self._running:
                self.idle.wait()
