"""Application service for host-authorized linked media imports, staged preview, and derived status."""
from __future__ import annotations

import atexit
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
from threading import Event, Lock
import time
from typing import Literal
from uuid import UUID, uuid4, uuid5
import weakref

from filelock import Timeout

from opendirector.application.creation.creation_canvas import asset_ref
from opendirector.application.library.creation_assets import CreationAssets
from opendirector.domain.creation.assets import MediaMetadata
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.creation.project import asset_references
from opendirector.domain.projects import ProjectError
from opendirector.ports.files import CHUNK_BYTES, copy_verified_asset
from opendirector.ports.gateway import gateway
from opendirector.ports.link_registry import (
    AssetBinding,
    LinkedImportRecord,
    LinkRegistry,
    PendingOperation,
    SourceGrant,
    VerificationRecord,
)
from opendirector.ports.media_sources import MediaSourceGuard, MediaSourceProvider, SourceRoot, SourceStat

_SAMPLE_WINDOW_BYTES = 64 * 1024
_READ_SESSION_TTL_SECONDS = 600.0
_STREAM_TOKEN_TTL_SECONDS = 7200.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _norm_rel(rel_path: str) -> str:
    return rel_path.replace('\\', '/').strip('/')


def _root_id_for_location(location: str) -> str:
    normalized = os.path.abspath(location)
    if os.name == 'nt':
        normalized = normalized.casefold()
    return 'local:' + hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:16]


class _ImportInterrupted(Exception):
    """Raised when service shutdown or generation change interrupts an in-progress stream hash."""


class _ImportCancelled(Exception):
    """Raised when an explicit user cancel interrupts an in-progress stream hash."""


_LIVE_SERVICES_LOCK = Lock()
_LIVE_SERVICES: weakref.WeakSet[LinkedMediaService] = weakref.WeakSet()


def _signal_all_shutdown() -> None:
    with _LIVE_SERVICES_LOCK:
        services = list(_LIVE_SERVICES)
    for service in services:
        service._shutdown.set()


atexit.register(_signal_all_shutdown)


class LinkedMediaService:
    """Coordinates desktop grants, staged linked imports, per-device background hashing, and availability."""

    @classmethod
    def for_projects(
        cls, projects, *, assets: CreationAssets | None = None, link_registry: LinkRegistry | None = None,
        local_media_source: MediaSourceProvider | None = None,
    ) -> LinkedMediaService:
        shared = getattr(projects, 'linked_media', None)
        if shared is not None:
            if link_registry is None and local_media_source is None:
                return shared
            if link_registry is None:
                link_registry = shared._link_registry
            if local_media_source is None:
                local_media_source = shared._local_media_source
        return cls(
            projects, assets if assets is not None else CreationAssets(projects),
            link_registry=link_registry, local_media_source=local_media_source,
        )

    def __init__(
        self,
        projects,
        assets,
        *,
        link_registry: LinkRegistry | None = None,
        local_media_source: MediaSourceProvider | MediaSourceGuard | None = None,
        publish_commit: Callable[[UUID], None] | None = None,
    ) -> None:
        self.projects = projects
        self.assets = assets
        self._link_registry = link_registry
        self._local_media_source = local_media_source
        self.publish_commit = publish_commit
        if assets is not None and getattr(assets, '_linked_media', None) is None and hasattr(assets, 'attach_linked_media'):
            assets.attach_linked_media(self)
        self._lock = Lock()
        self._reconcile_lock = Lock()
        self._shutdown = Event()
        self._probe_executors: dict[str, ThreadPoolExecutor] = {}
        self._hash_executors: dict[str, ThreadPoolExecutor] = {}
        self._active_imports: set[tuple[UUID, UUID]] = set()
        self._active_consolidations: set[tuple[UUID, UUID]] = set()
        self._cancelled_imports: set[tuple[UUID, UUID]] = set()
        self._import_bytes_hashed: dict[tuple[UUID, UUID], int] = {}
        self._active_requests: set[tuple[UUID, UUID]] = set()
        self._instance_id = str(uuid4())
        self._verified_sessions: set[tuple[str, UUID, int, str, str]] = set()
        self._reverify_results: dict[tuple[str, UUID, int, str], tuple[str, str | None]] = {}
        self._desired_reverify: dict[tuple[str, UUID], tuple[int, str, str]] = {}
        self._reverify_in_flight: set[tuple[str, UUID]] = set()
        self._reverify_failures: dict[tuple[str, UUID, int, str], tuple[float, str, int]] = {}
        self._read_sessions: dict[str, dict] = {}
        self._stream_tokens: dict[str, tuple[UUID, str, UUID, float]] = {}
        with _LIVE_SERVICES_LOCK:
            _LIVE_SERVICES.add(self)

    def _registry(self) -> LinkRegistry:
        if self._link_registry is not None:
            return self._link_registry
        local = getattr(self.projects, 'local', None)
        if local is None or not hasattr(gateway(), 'link_registry'):
            raise ProjectError('引用素材尚未在本机绑定源文件，请重新链接。', 409, code='source_unbound')
        return gateway().link_registry(local.state_dir)

    def _local_source(self):
        if self._local_media_source is not None:
            return self._local_media_source
        return gateway().local_fs_media_source()

    def _device_key(self, root: SourceRoot) -> str:
        return gateway().device_group_key(root.location)

    def _device_executor(self, pools: dict[str, ThreadPoolExecutor], purpose: str, device_key: str) -> ThreadPoolExecutor:
        with self._lock:
            pool = pools.get(device_key)
            if pool is None:
                tag = hashlib.sha256(device_key.encode('utf-8')).hexdigest()[:8]
                pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f'link-{purpose}-{tag}')
                pools[device_key] = pool
            return pool

    def _project_instance(self, project_id: UUID) -> str:
        return self.projects.project_instance(project_id)

    def active_task_count(self) -> int:
        with self._lock:
            return len(self._active_imports) + len(self._active_consolidations)

    def has_active_tasks(self, project_id: UUID) -> bool:
        pid = UUID(str(project_id))
        with self._lock:
            return (
                any(item_pid == pid for item_pid, _ in self._active_imports)
                or any(item_pid == pid for item_pid, _ in self._active_consolidations)
            )

    def _notify_commit(self, project_id: UUID) -> None:
        callback = self.publish_commit
        if callback is not None:
            try:
                callback(project_id)
            except Exception:
                pass

    def _resolve_grant_and_root(
        self,
        registry: LinkRegistry,
        project_id: UUID,
        project_instance: str,
        grant_id: str,
        relative_path: str | None = None,
        *,
        expected_root_id: str | None = None,
        unauthorized_message: str = '当前工程缺少读取所选文件的授权。',
        offline_message: str = '引用媒体所在目录不可用，请重新选择。',
    ) -> tuple[SourceGrant, SourceRoot]:
        grant = registry.get_grant(grant_id, project_instance=project_instance)
        if (
            grant is None
            or grant.projectId != project_id
            or (expected_root_id is not None and grant.rootId != expected_root_id)
            or (relative_path is not None and not grant.allows(_norm_rel(relative_path)))
            or (relative_path is None and not grant.is_active())
        ):
            raise ProjectError(unauthorized_message, 403, code='source_unauthorized')
        root = registry.get_root(expected_root_id or grant.rootId)
        if root is None:
            raise ProjectError(offline_message, 409, code='source_offline')
        return grant, root

    def media_file_present(self, asset) -> bool:
        try:
            registry = self._registry()
            inst = self._project_instance(asset.projectId)
            binding = registry.get_binding(asset.projectId, asset.id, project_instance=inst)
            if binding is None:
                return False
            _, root = self._resolve_grant_and_root(
                registry, asset.projectId, inst, binding.grantId, binding.relativePath, expected_root_id=binding.rootId,
            )
            return self._local_source().stat(root, binding.relativePath).size == asset.metadata.size
        except (OSError, ProjectError):
            return False

    def _check_lease(self, project_id: UUID, session: str | None) -> None:
        self.projects.verify_session(project_id, str(session) if session is not None else None)

    @staticmethod
    def _request_digest(kind: str, payload: dict) -> tuple[str, str]:
        canonical = json.dumps({'kind': kind, 'payload': payload}, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(canonical.encode('utf-8')).hexdigest(), canonical

    @staticmethod
    def _claim_or_replay(
        registry: LinkRegistry,
        project_id: UUID,
        project_instance: str,
        operation_id: UUID,
        kind: str,
        payload: dict,
        *,
        request_meta: dict | None = None,
    ) -> tuple[bool, object | None, str]:
        digest_hex, canonical = LinkedMediaService._request_digest(kind, payload)
        request_json = (
            json.dumps({'kind': kind, 'payload': payload, **request_meta}, ensure_ascii=False, sort_keys=True)
            if request_meta
            else canonical
        )
        deadline = time.monotonic() + 10.0
        while True:
            state, receipt_json = registry.begin_request(project_id, project_instance, operation_id, kind, digest_hex, request_json)
            if state == 'replayed':
                return True, (json.loads(receipt_json) if receipt_json is not None else None), digest_hex
            if state == 'claimed':
                return False, None, digest_hex
            if time.monotonic() >= deadline:
                raise ProjectError('相同操作正在执行中，请稍后重试。', 409, code='idempotency_conflict')
            time.sleep(0.02)

    @staticmethod
    def sample_hash(stream, size: int) -> str:
        """Compute bounded multi-window sample hash across start, midpoint, and end."""
        digest_obj = hashlib.sha256()
        digest_obj.update(f'{size}:'.encode('ascii'))
        windows: list[tuple[int, int]] = []
        if size <= _SAMPLE_WINDOW_BYTES * 3:
            windows.append((0, size))
        else:
            mid = max(0, (size // 2) - (_SAMPLE_WINDOW_BYTES // 2))
            end = max(0, size - _SAMPLE_WINDOW_BYTES)
            windows.extend([
                (0, _SAMPLE_WINDOW_BYTES),
                (mid, _SAMPLE_WINDOW_BYTES),
                (end, _SAMPLE_WINDOW_BYTES),
            ])
        for offset, count in windows:
            stream.seek(offset)
            remaining = count
            while remaining > 0:
                chunk = stream.read(remaining)
                if not chunk:
                    break
                digest_obj.update(chunk)
                remaining -= len(chunk)
        stream.seek(0)
        return 'sha256:' + digest_obj.hexdigest()

    def _hash_stream(
        self,
        stream,
        *,
        project_id: UUID | None = None,
        import_id: UUID | None = None,
        check_abort=None,
    ) -> tuple[str, int]:
        digest_obj, size = hashlib.sha256(), 0
        last_abort_check = 0.0
        while True:
            if project_id is not None and import_id is not None:
                with self._lock:
                    if (project_id, import_id) in self._cancelled_imports:
                        raise _ImportCancelled()
            if check_abort is not None:
                now = time.monotonic()
                if now - last_abort_check >= 0.25:
                    last_abort_check = now
                    if check_abort():
                        raise _ImportInterrupted()
            if self._shutdown.is_set():
                raise _ImportInterrupted()
            chunk = stream.read(CHUNK_BYTES)
            if not chunk:
                break
            digest_obj.update(chunk)
            size += len(chunk)
            if project_id is not None and import_id is not None:
                with self._lock:
                    self._import_bytes_hashed[(project_id, import_id)] = size
        if check_abort is not None and check_abort():
            raise _ImportInterrupted()
        return 'sha256:' + digest_obj.hexdigest(), size

    def _inspect_import(self, root: SourceRoot, rel_path: str):
        with self._local_source().open(root, rel_path) as stream:
            stat = stream.stat()
            sample = self.sample_hash(stream, stat.size)
            kind, metadata = self._probe_source(rel_path, stream, stat)
            return stat, sample, kind, metadata

    @staticmethod
    def _probe_source(rel_path: str, stream, before_stat) -> tuple[str, MediaMetadata]:
        name = Path(rel_path).name
        kind, metadata = gateway().inspect_stream(
            stream,
            name,
            before_stat.size,
        )
        after_probe = stream.stat()
        if (
            after_probe.changeToken != before_stat.changeToken
            or after_probe.size != before_stat.size
            or metadata.size != before_stat.size
        ):
            raise ProjectError('引用素材内容在探测期间发生变化。', 409, code='source_changed')
        return kind, metadata

    def issue_stream_token(self, project_id: UUID, target_kind: Literal['asset', 'import'], target_id: UUID) -> dict:
        pid, tid = UUID(str(project_id)), UUID(str(target_id))
        now = time.monotonic()
        token = secrets.token_urlsafe(32)
        with self._lock:
            expired = [k for k, v in self._stream_tokens.items() if v[3] <= now]
            for k in expired:
                self._stream_tokens.pop(k, None)
            self._stream_tokens[token] = (pid, target_kind, tid, now + _STREAM_TOKEN_TTL_SECONDS)
        return {'token': token, 'expiresInSeconds': int(_STREAM_TOKEN_TTL_SECONDS)}

    def validate_stream_token(self, token: str, project_id: UUID, target_kind: str, target_id: UUID) -> bool:
        if not token:
            return False
        now = time.monotonic()
        with self._lock:
            entry = self._stream_tokens.get(token)
            if entry is None:
                return False
            pid, kind, tid, expires = entry
            if expires <= now:
                self._stream_tokens.pop(token, None)
                return False
            return pid == project_id and kind == target_kind and tid == target_id

    def close(self, *, wait: bool = False) -> None:
        self._shutdown.set()
        with _LIVE_SERVICES_LOCK:
            _LIVE_SERVICES.discard(self)
        with self._lock:
            pools = list(self._probe_executors.values()) + list(self._hash_executors.values())
            self._probe_executors.clear()
            self._hash_executors.clear()
            sessions = list(self._read_sessions.values())
            self._read_sessions.clear()
        for sess in sessions:
            try:
                sess['stream'].close()
            except Exception:
                pass
        for pool in pools:
            pool.shutdown(wait=wait, cancel_futures=True)
        if wait:
            with self._lock:
                remaining = list(self._active_imports)
            if remaining:
                registry = self._registry()
                for pid, iid in remaining:
                    rec = registry.get_import(pid, iid)
                    if rec is not None and rec.status in {'probing', 'hashing'}:
                        registry.save_import(
                            rec.model_copy(update={'status': 'interrupted', 'errorCode': 'process_interrupted', 'updatedAt': _now()})
                        )
                        with self._lock:
                            self._active_imports.discard((pid, iid))

    def _serialize_import(self, rec: LinkedImportRecord) -> dict:
        data = rec.model_dump(mode='json')
        with self._lock:
            live_hashed = self._import_bytes_hashed.get((rec.projectId, rec.importId))
        if rec.status == 'hashing' and live_hashed is not None:
            data['bytesHashed'] = max(int(data.get('bytesHashed') or 0), live_hashed)
        if rec.metadataJson:
            try:
                data['metadata'] = json.loads(rec.metadataJson)
            except (ValueError, TypeError):
                pass
        return data

    def register_grant(
        self,
        project_id: UUID,
        *,
        location: str,
        scope_kind: Literal['files', 'directory'],
        allowed_paths: tuple[str, ...] | list[str] = (),
        display_name: str | None = None,
        expires_at: datetime | None = None,
    ) -> dict:
        pid = UUID(str(project_id))
        inst = self._project_instance(pid)
        local = self._local_source()
        normalized_location = os.path.abspath(location)
        root_id = _root_id_for_location(normalized_location)
        label = (display_name or Path(normalized_location).name or normalized_location)[:120]
        root = SourceRoot(rootId=root_id, providerId=local.id, displayName=label, location=normalized_location)
        local.validate_root(root)

        cleaned_paths = tuple(_norm_rel(item) for item in allowed_paths if _norm_rel(item))
        if scope_kind == 'files':
            if not cleaned_paths:
                raise ProjectError('文件授权必须包含至少一个选中文件。', 422)
            for rel in cleaned_paths:
                local.stat(root, rel)
        grant = SourceGrant(
            grantId='grant-' + uuid4().hex,
            projectId=pid,
            projectInstance=inst,
            rootId=root_id,
            scopeKind=scope_kind,
            allowedPaths=cleaned_paths,
            createdAt=_now(),
            expiresAt=expires_at,
        )
        registry = self._registry()
        registry.upsert_root(root)
        registry.create_grant(grant)
        return {
            'grantId': grant.grantId,
            'rootId': root.rootId,
            'displayName': root.displayName,
            'scopeKind': grant.scopeKind,
            'allowedPaths': list(grant.allowedPaths),
            'expiresAt': grant.expiresAt.isoformat() if grant.expiresAt else None,
        }

    def list_grants(self, project_id: UUID) -> list[dict]:
        pid = UUID(str(project_id))
        inst = self._project_instance(pid)
        registry = self._registry()
        now = _now()
        results = []
        for grant in registry.list_grants(pid, project_instance=inst):
            root = registry.get_root(grant.rootId)
            results.append({
                'grantId': grant.grantId,
                'rootId': grant.rootId,
                'displayName': root.displayName if root is not None else '',
                'scopeKind': grant.scopeKind,
                'allowedPaths': list(grant.allowedPaths),
                'createdAt': grant.createdAt.isoformat(),
                'revokedAt': grant.revokedAt.isoformat() if grant.revokedAt else None,
                'expiresAt': grant.expiresAt.isoformat() if grant.expiresAt else None,
                'active': grant.is_active(now=now),
            })
        return results

    def revoke_grant(self, project_id: UUID, grant_id: str, *, session: str | None = None) -> dict:
        pid = UUID(str(project_id))
        self._check_lease(pid, session)
        inst = self._project_instance(pid)
        registry = self._registry()
        revoked = registry.revoke_grant(pid, grant_id, project_instance=inst)
        if revoked is None:
            raise ProjectError('找不到要撤销的文件授权。', 404)
        return {
            'grantId': revoked.grantId,
            'revoked': True,
            'revokedAt': revoked.revokedAt.isoformat() if revoked.revokedAt else None,
        }

    def start_import(
        self,
        project_id: UUID,
        grant_id: str,
        relative_paths: list[str] | tuple[str, ...],
        *,
        session: str | None = None,
        source: str = 'ui',
        operation_id: UUID | None = None,
        run_async: bool = True,
    ) -> list[dict]:
        pid = UUID(str(project_id))
        inst = self._project_instance(pid)
        if not relative_paths:
            raise ProjectError('请选择要按引用导入的文件。', 422)
        if self._shutdown.is_set():
            raise ProjectError('本地服务正在关闭，无法受理新的引用导入任务。', 503, code='storage_unavailable')
        registry = self._registry()
        norm_paths = [_norm_rel(raw_rel) for raw_rel in relative_paths]
        req_digest: str | None = None
        if operation_id is not None:
            replayed, cached, req_digest = self._claim_or_replay(
                registry,
                pid,
                inst,
                operation_id,
                'import',
                {'grantId': grant_id, 'relativePaths': norm_paths},
                request_meta={
                    'ownerInstanceId': self._instance_id,
                    'executionMode': 'async' if run_async else 'sync',
                },
            )
            if replayed:
                return cached
        req_key = (pid, operation_id) if operation_id is not None else None
        if req_key is not None:
            with self._lock:
                self._active_requests.add(req_key)
        try:
            try:
                grant = registry.get_grant(grant_id, project_instance=inst)
                if grant is None or grant.projectId != pid or not grant.is_active():
                    raise ProjectError('当前工程缺少读取所选文件的授权。', 403, code='source_unauthorized')
                root = registry.get_root(grant.rootId)
                if root is None:
                    raise ProjectError('引用媒体所在目录不可用，请重新选择。', 409, code='source_offline')
                if source not in {'background', 'external'}:
                    self._check_lease(pid, session)

                op_seed = operation_id or uuid4()
                created: list[LinkedImportRecord] = []
                for index, rel in enumerate(norm_paths):
                    if not grant.allows(rel):
                        raise ProjectError('所选文件不在本次授权范围内。', 403, code='source_unauthorized')
                    now = _now()
                    import_id = uuid5(op_seed, f'import:{pid}:{inst}:{index}')
                    cmd_id = uuid5(op_seed, f'cmd:{pid}:{inst}:{index}')
                    record = LinkedImportRecord(
                        importId=import_id,
                        operationId=cmd_id,
                        projectId=pid,
                        projectInstance=inst,
                        grantId=grant.grantId,
                        rootId=root.rootId,
                        relativePath=rel,
                        originalName=Path(rel).name,
                        expectedKind='file',
                        status='probing',
                        bytesHashed=0,
                        attemptGeneration=1,
                        createdAt=now,
                        updatedAt=now,
                    )
                    created.append(record)
            except BaseException:
                if operation_id is not None:
                    registry.abort_request(pid, inst, operation_id)
                raise

            for record in created:
                registry.save_import(record)

            device_key = self._device_key(root)
            for record in created:
                key = (pid, record.importId)
                if run_async:
                    with self._lock:
                        if self._shutdown.is_set():
                            registry.save_import(
                                record.model_copy(update={'status': 'interrupted', 'errorCode': 'process_interrupted', 'updatedAt': _now()})
                            )
                            continue
                        self._active_tasks_add(key)
                    try:
                        self._device_executor(self._probe_executors, 'probe', device_key).submit(
                            self._run_async_probe_and_queue_hash,
                            pid,
                            record.importId,
                            record.attemptGeneration,
                            device_key,
                            session,
                            source,
                        )
                    except RuntimeError:
                        with self._lock:
                            self._active_imports.discard(key)
                        registry.save_import(
                            record.model_copy(update={'status': 'interrupted', 'errorCode': 'process_interrupted', 'updatedAt': _now()})
                        )
                else:
                    with self._lock:
                        self._active_tasks_add(key)
                    try:
                        probed = self._probe_import_record(pid, record.importId, record.attemptGeneration)
                        if probed is not None and probed.status == 'hashing':
                            self._process_import(pid, record.importId, expected_generation=record.attemptGeneration, session=session, source=source, is_async=False)
                    finally:
                        with self._lock:
                            self._active_imports.discard(key)

            receipt_list = [self._serialize_import(registry.get_import(pid, rec.importId, project_instance=inst)) for rec in created]
            if operation_id is not None:
                if not run_async and any(item.get('status') in {'failed', 'cancelled', 'interrupted'} for item in receipt_list):
                    registry.abort_request(pid, inst, operation_id)
                else:
                    registry.complete_request(pid, inst, operation_id, json.dumps(receipt_list), expected_digest=req_digest)
            return receipt_list
        finally:
            if req_key is not None:
                with self._lock:
                    self._active_requests.discard(req_key)

    def _active_tasks_add(self, key: tuple[UUID, UUID]) -> None:
        self._active_imports.add(key)

    @staticmethod
    def _error_code_for_exception(error: BaseException) -> str:
        if isinstance(error, ProjectError):
            code = error.code or 'source_offline'
            return 'source_offline' if code == 'storage_unavailable' else code
        return 'source_offline'

    def _probe_import_record(
        self,
        project_id: UUID,
        import_id: UUID,
        expected_generation: int,
    ) -> LinkedImportRecord | None:
        registry = self._registry()
        rec = registry.get_import(project_id, import_id)
        if rec is None or rec.attemptGeneration != expected_generation:
            return None
        if rec.status in {'registered', 'cancelled'}:
            return rec
        with self._lock:
            if (project_id, import_id) in self._cancelled_imports:
                return registry.transition_import_status(
                    project_id,
                    import_id,
                    project_instance=rec.projectInstance,
                    expected_statuses=('probing', 'hashing', 'interrupted'),
                    new_status='cancelled',
                    expected_generation=expected_generation,
                    error_code='operation_cancelled',
                )
        try:
            _, root = self._resolve_grant_and_root(registry, project_id, rec.projectInstance, rec.grantId, rec.relativePath, expected_root_id=rec.rootId)
        except ProjectError as error:
            return registry.save_import(rec.model_copy(update={'status': 'failed', 'errorCode': error.code or 'source_offline', 'updatedAt': _now()}))
        try:
            source_stat, sample_hash, expected_kind, metadata = self._inspect_import(root, rec.relativePath)
        except (OSError, ProjectError) as error:
            return registry.save_import(
                rec.model_copy(update={'status': 'failed', 'errorCode': self._error_code_for_exception(error), 'updatedAt': _now()})
            )
        with self._lock:
            if (project_id, import_id) in self._cancelled_imports:
                return registry.save_import(
                    rec.model_copy(update={'status': 'cancelled', 'errorCode': 'operation_cancelled', 'updatedAt': _now()})
                )
        latest = registry.get_import(project_id, import_id, project_instance=rec.projectInstance)
        if latest is None or latest.attemptGeneration != expected_generation or latest.status == 'cancelled':
            return latest
        return registry.save_import(self._hashing_record(latest, expected_kind, metadata, source_stat, sample_hash))

    @staticmethod
    def _hashing_record(
        rec: LinkedImportRecord, kind: str, metadata: MediaMetadata, stat: SourceStat, sample_hash: str,
    ) -> LinkedImportRecord:
        return rec.model_copy(update={
            'expectedKind': kind,
            'status': 'hashing',
            'size': stat.size,
            'bytesHashed': 0,
            'errorCode': None,
            'initialChangeToken': stat.changeToken,
            'initialTokenStrength': stat.tokenStrength,
            'sampleHash': sample_hash,
            'metadataJson': metadata.model_dump_json(),
            'updatedAt': _now(),
        })

    def _run_async_probe_and_queue_hash(
        self,
        project_id: UUID,
        import_id: UUID,
        expected_generation: int,
        device_key: str,
        session: str | None,
        source: str,
    ) -> None:
        key = (project_id, import_id)
        queued_hash = False
        try:
            probed = self._probe_import_record(project_id, import_id, expected_generation)
            if probed is not None and probed.status == 'hashing' and not self._shutdown.is_set():
                self._device_executor(self._hash_executors, 'hash', device_key).submit(
                    self._run_background_import,
                    project_id,
                    import_id,
                    expected_generation,
                    session,
                    source,
                )
                queued_hash = True
        except RuntimeError:
            rec = self._registry().get_import(project_id, import_id)
            if rec is not None and rec.status == 'hashing':
                self._registry().save_import(
                    rec.model_copy(update={'status': 'interrupted', 'errorCode': 'process_interrupted', 'updatedAt': _now()})
                )
        finally:
            if not queued_hash:
                with self._lock:
                    self._active_imports.discard(key)

    def _run_background_import(
        self,
        project_id: UUID,
        import_id: UUID,
        expected_generation: int,
        session: str | None,
        source: str,
    ) -> None:
        try:
            self._process_import(
                project_id,
                import_id,
                expected_generation=expected_generation,
                session=session,
                source=source,
                is_async=True,
            )
        finally:
            with self._lock:
                self._active_imports.discard((project_id, import_id))

    def _process_import(
        self,
        project_id: UUID,
        import_id: UUID,
        *,
        expected_generation: int | None = None,
        session: str | None = None,
        source: str = 'ui',
        is_async: bool = False,
    ) -> LinkedImportRecord:
        registry = self._registry()
        rec = registry.get_import(project_id, import_id)
        if rec is None:
            raise ProjectError('找不到对应的引用导入记录。', 404)
        if expected_generation is not None and rec.attemptGeneration != expected_generation:
            return rec
        if rec.status in {'registered', 'cancelled'}:
            return rec
        with self._lock:
            if (project_id, import_id) in self._cancelled_imports:
                cancelled = rec.model_copy(update={'status': 'cancelled', 'errorCode': 'operation_cancelled', 'updatedAt': _now()})
                return registry.save_import(cancelled)
        try:
            _, root = self._resolve_grant_and_root(registry, project_id, rec.projectInstance, rec.grantId, rec.relativePath, expected_root_id=rec.rootId)
        except ProjectError as error:
            failed = rec.model_copy(update={'status': 'failed', 'errorCode': error.code or 'source_offline', 'updatedAt': _now()})
            return registry.save_import(failed)

        stored_metadata = MediaMetadata.model_validate_json(rec.metadataJson) if rec.metadataJson else None
        local = self._local_source()
        gen = rec.attemptGeneration

        def _generation_stale() -> bool:
            latest = registry.get_import(project_id, import_id, project_instance=rec.projectInstance)
            return latest is None or latest.attemptGeneration != gen or latest.status == 'cancelled'

        try:
            with local.open(root, rec.relativePath) as stream:
                before = stream.stat()
                if rec.size is not None and before.size != rec.size:
                    raise ProjectError('引用素材内容在校验前发生变化。', 409, code='source_changed')
                current_sample = self.sample_hash(stream, before.size)
                if rec.sampleHash is not None and current_sample != rec.sampleHash:
                    raise ProjectError('引用素材内容在校验前发生变化。', 409, code='source_changed')
                token_changed = rec.initialChangeToken is not None and rec.initialChangeToken != before.changeToken
                if stored_metadata is None or token_changed or before.tokenStrength == 'weak':
                    reprobed_kind, reprobed_metadata = self._probe_source(rec.relativePath, stream, before)
                    if reprobed_kind != rec.expectedKind or (
                        stored_metadata is not None and reprobed_metadata != stored_metadata
                    ):
                        raise ProjectError('引用素材内容在校验前发生变化。', 409, code='source_changed')
                    metadata = reprobed_metadata
                else:
                    metadata = stored_metadata
                stream.seek(0)
                fingerprint, size = self._hash_stream(
                    stream,
                    project_id=project_id,
                    import_id=import_id,
                    check_abort=_generation_stale,
                )
                after = stream.stat()
                if after.changeToken != before.changeToken or size != before.size or size != metadata.size:
                    raise ProjectError('引用素材内容在校验期间发生变化。', 409, code='source_changed')
        except _ImportCancelled:
            cancelled = rec.model_copy(update={'status': 'cancelled', 'errorCode': 'operation_cancelled', 'updatedAt': _now()})
            return registry.save_import(cancelled)
        except _ImportInterrupted:
            latest = registry.get_import(project_id, import_id, project_instance=rec.projectInstance)
            if latest is not None and (latest.attemptGeneration != gen or latest.status == 'cancelled'):
                return latest
            interrupted = rec.model_copy(update={'status': 'interrupted', 'errorCode': 'process_interrupted', 'updatedAt': _now()})
            return registry.save_import(interrupted)
        except (OSError, ProjectError) as error:
            failed = rec.model_copy(update={'status': 'failed', 'errorCode': self._error_code_for_exception(error), 'updatedAt': _now()})
            return registry.save_import(failed)

        with self._lock:
            is_cancelled = (project_id, import_id) in self._cancelled_imports
        latest_rec = registry.get_import(project_id, import_id, project_instance=rec.projectInstance)
        if latest_rec is not None and latest_rec.attemptGeneration != gen:
            return latest_rec
        if is_cancelled or (latest_rec is not None and latest_rec.status == 'cancelled'):
            cancelled = rec.model_copy(update={'status': 'cancelled', 'errorCode': 'operation_cancelled', 'updatedAt': _now()})
            return registry.save_import(cancelled)
        if self._shutdown.is_set():
            interrupted = rec.model_copy(update={'status': 'interrupted', 'errorCode': 'process_interrupted', 'updatedAt': _now()})
            return registry.save_import(interrupted)

        ready_rec = registry.transition_import_status(
            project_id,
            import_id,
            project_instance=rec.projectInstance,
            expected_statuses=('hashing', 'ready', 'interrupted'),
            new_status='ready',
            expected_generation=gen,
            error_code=None,
            fingerprint=fingerprint,
            size=size,
            bytes_hashed=size,
        )
        if ready_rec is None:
            return registry.get_import(project_id, import_id, project_instance=rec.projectInstance) or rec

        asset_id = gateway().upload_asset_id(project_id, rec.importId)
        payload = {
            'importId': str(rec.importId),
            'grantId': rec.grantId,
            'rootId': rec.rootId,
            'relativePath': rec.relativePath,
            'originalName': rec.originalName,
            'expectedKind': rec.expectedKind,
            'fingerprint': fingerprint,
            'size': size,
            'changeToken': before.changeToken,
            'tokenStrength': before.tokenStrength,
            'sampleHash': current_sample,
            'metadata': metadata.model_dump(mode='json'),
            'ownerInstanceId': self._instance_id,
            'executionMode': 'async' if is_async else 'sync',
        }
        registry.prepare_operation(
            PendingOperation(
                operationId=rec.operationId,
                projectId=project_id,
                projectInstance=rec.projectInstance,
                kind='import',
                assetId=asset_id,
                payloadJson=json.dumps(
                    payload,
                    sort_keys=True,
                ),
                status='prepared',
            )
        )
        committing = registry.transition_import_status(
            project_id,
            import_id,
            project_instance=rec.projectInstance,
            expected_statuses=('hashing', 'ready'),
            new_status='committing',
            expected_generation=gen,
            fingerprint=fingerprint,
            size=size,
            bytes_hashed=size,
        )
        if committing is None:
            latest_after_prepare = registry.get_import(project_id, import_id, project_instance=rec.projectInstance)
            if latest_after_prepare is None or latest_after_prepare.status == 'cancelled':
                registry.finish_operation(rec.operationId, 'discarded', project_id=project_id)
                return latest_after_prepare or rec.model_copy(update={'status': 'cancelled', 'errorCode': 'operation_cancelled', 'updatedAt': _now()})
            return latest_after_prepare

        command = self._build_link_import_command(
            project_id,
            rec.operationId,
            {
                'importId': rec.importId,
                'originalName': rec.originalName,
                'expectedKind': rec.expectedKind,
                'fingerprint': fingerprint,
                'metadata': metadata.model_dump(mode='json'),
                'relativePath': rec.relativePath,
            },
        )
        commit_source = 'background' if is_async else source
        prior_replay = self.projects.replay(command)
        try:
            receipt = prior_replay if prior_replay is not None else self.assets.register_linked(command, session=session, source=commit_source)
        except ProjectError as error:
            if error.code in {'storage_unavailable', 'storage_busy'} or error.status == 503:
                raise
            registry.finish_operation(rec.operationId, 'discarded', project_id=project_id)
            err_code = error.code or 'operation_rejected'
            failed = committing.model_copy(update={'status': 'failed', 'errorCode': err_code, 'updatedAt': _now()})
            return registry.save_import(failed)
        except (Timeout, OSError):
            raise
        except Exception:
            if self.projects.replay(command) is None:
                registry.finish_operation(rec.operationId, 'discarded', project_id=project_id)
            failed = committing.model_copy(update={'status': 'failed', 'errorCode': 'operation_rejected', 'updatedAt': _now()})
            return registry.save_import(failed)

        if receipt.status == 'rejected':
            registry.finish_operation(rec.operationId, 'discarded', project_id=project_id)
            err_code = receipt.issues[0].code if receipt.issues else 'operation_rejected'
            failed = committing.model_copy(update={'status': 'failed', 'errorCode': err_code, 'updatedAt': _now()})
            return registry.save_import(failed)

        now = _now()
        if prior_replay is None or registry.get_binding(project_id, asset_id, project_instance=rec.projectInstance, include_deleted=True) is None:
            saved_binding = registry.upsert_binding(self._import_binding(rec, asset_id, payload, now))
            with self._lock:
                self._verified_sessions.add(
                    (rec.projectInstance, asset_id, saved_binding.bindingVersion, before.changeToken, current_sample)
                )
        registry.finish_operation(rec.operationId, 'completed', project_id=project_id)
        registered = committing.model_copy(
            update={
                'status': 'registered',
                'assetId': asset_id,
                'fingerprint': fingerprint,
                'size': size,
                'bytesHashed': size,
                'errorCode': None,
                'updatedAt': now,
            }
        )
        saved = registry.save_import(registered)
        self._notify_commit(project_id)
        return saved

    def cancel_import(self, project_id: UUID, import_id: UUID, *, session: str | None = None) -> dict:
        pid, iid = UUID(str(project_id)), UUID(str(import_id))
        self._check_lease(pid, session)
        inst = self._project_instance(pid)
        registry = self._registry()
        rec = registry.get_import(pid, iid, project_instance=inst)
        if rec is None:
            raise ProjectError('找不到对应的引用导入记录。', 404)
        if rec.status in {'registered', 'committing'}:
            raise ProjectError('引用素材正在提交或已完成登记，无法取消。', 409, code='revision_conflict')
        if rec.status == 'cancelled':
            return self._serialize_import(rec)
        with self._lock:
            self._cancelled_imports.add((pid, iid))
        transitioned = registry.transition_import_status(
            pid,
            iid,
            project_instance=inst,
            expected_statuses=('probing', 'hashing', 'ready', 'interrupted'),
            new_status='cancelled',
            error_code='operation_cancelled',
        )
        if transitioned is None:
            latest = registry.get_import(pid, iid, project_instance=inst)
            if latest is None:
                raise ProjectError('找不到对应的引用导入记录。', 404)
            if latest.status in {'registered', 'committing'}:
                raise ProjectError('引用素材正在提交或已完成登记，无法取消。', 409, code='revision_conflict')
            return self._serialize_import(latest)
        pending = registry.get_operation(rec.operationId, project_id=pid, project_instance=inst)
        if pending is not None and pending.status == 'prepared':
            try:
                records = self.projects.records(pid)
                if not any(r.command.commandId == rec.operationId for r in records):
                    registry.finish_operation(rec.operationId, 'discarded', project_id=pid)
            except (OSError, ProjectError):
                pass
        return self._serialize_import(transitioned)

    def retry_import(self, project_id: UUID, import_id: UUID, *, session: str | None = None, source: str = 'ui', run_async: bool = True) -> dict:
        """D1.2 §4.1.2 first-time failure retry when original grant and source identity remain valid."""
        pid, iid = UUID(str(project_id)), UUID(str(import_id))
        self._check_lease(pid, session)
        inst = self._project_instance(pid)
        registry = self._registry()
        if registry.list_pending_operations(pid, project_instance=inst):
            self.reconcile_pending(pid, allow_commit_adoption=False)
        rec = registry.get_import(pid, iid, project_instance=inst)
        if rec is None:
            raise ProjectError('找不到对应的引用导入记录。', 404)
        if rec.status == 'registered':
            return self._serialize_import(rec)
        if rec.status not in {'failed', 'interrupted'}:
            raise ProjectError('当前导入状态无需重试。', 409, code='revision_conflict')
        _, root = self._resolve_grant_and_root(
            registry, pid, inst, rec.grantId, rec.relativePath,
            expected_root_id=rec.rootId,
            unauthorized_message='当前工程缺少读取所选文件的授权，请重新选择文件授权。',
        )
        local = self._local_source()
        with local.open(root, rec.relativePath) as stream:
            stat_now = stream.stat()
            if rec.size is not None and stat_now.size != rec.size:
                raise ProjectError('源文件大小已变化，请重新选择并确认来源。', 409, code='source_changed')
            sample_now = self.sample_hash(stream, stat_now.size)
            if rec.sampleHash is not None and sample_now != rec.sampleHash:
                raise ProjectError('源文件内容已变化，请重新选择并确认来源。', 409, code='source_changed')
            if (
                rec.initialTokenStrength == 'strong'
                and stat_now.tokenStrength == 'strong'
                and rec.initialChangeToken is not None
                and stat_now.changeToken != rec.initialChangeToken
            ):
                raise ProjectError('源文件已发生变化，请重新选择并确认来源。', 409, code='source_changed')
            kind_now, meta_now = self._probe_source(rec.relativePath, stream, stat_now)
            if rec.metadataJson:
                prev_meta = MediaMetadata.model_validate_json(rec.metadataJson)
                if kind_now != rec.expectedKind or meta_now != prev_meta:
                    raise ProjectError('源文件媒体信息已变化，请重新选择并确认来源。', 409, code='source_changed')

        return self._restart_import(
            registry, self._hashing_record(rec, kind_now, meta_now, stat_now, sample_now), root,
            session=session, source=source, run_async=run_async,
        )

    def reselect_import(
        self,
        project_id: UUID,
        import_id: UUID,
        *,
        grant_id: str,
        relative_path: str,
        confirmed_clips: list[dict] | None = None,
        confirmed: bool = False,
        session: str | None = None,
        source: str = 'ui',
        run_async: bool = True,
    ) -> dict:
        """D1.2 §4.1.2 recovery for an unregistered import when grant was lost or source changed."""
        pid, iid = UUID(str(project_id)), UUID(str(import_id))
        self._check_lease(pid, session)
        inst = self._project_instance(pid)
        registry = self._registry()
        if registry.list_pending_operations(pid, project_instance=inst):
            self.reconcile_pending(pid, allow_commit_adoption=False)
        rec = registry.get_import(pid, iid, project_instance=inst)
        if rec is None:
            raise ProjectError('找不到对应的引用导入记录。', 404)
        if rec.status == 'registered':
            raise ProjectError('该导入已正式登记，请使用已登记素材的重新链接或显式替换流程。', 409, code='revision_conflict')
        if rec.status not in {'failed', 'interrupted', 'cancelled'}:
            raise ProjectError('当前导入正在进行中，无法重新选择来源。', 409, code='revision_conflict')

        norm_path = _norm_rel(relative_path)
        _, grant, root = self._authorized_grant_and_root(pid, inst, grant_id, norm_path)
        stat_now, sample_now, kind_now, meta_now = self._inspect_import(root, norm_path)

        if rec.metadataJson and kind_now != rec.expectedKind:
            raise ProjectError('新选择的文件媒体类型与原草稿片段不匹配。', 409, code='clip_range_conflict')
        if confirmed_clips:
            duration = meta_now.durationSeconds
            for clip in confirmed_clips:
                out_pt = float(clip.get('outPoint', 0))
                if duration is not None and out_pt > duration + 1e-6:
                    raise ProjectError('新选择媒体的时长小于草稿片段的出点，无法自动套用原剪点。', 409, code='clip_range_conflict')

        same_source = (
            rec.rootId == root.rootId
            and rec.relativePath == norm_path
            and rec.size == stat_now.size
            and rec.sampleHash == sample_now
        )
        if not same_source and not confirmed:
            raise ProjectError('重新选择的来源与原记录不一致，需要明确确认后才能用于原草稿。', 409, code='source_changed')

        selected = rec.model_copy(update={
            'grantId': grant.grantId,
            'rootId': root.rootId,
            'relativePath': norm_path,
            'originalName': Path(norm_path).name,
            'fingerprint': None,
        })
        return self._restart_import(
            registry, self._hashing_record(selected, kind_now, meta_now, stat_now, sample_now), root,
            session=session, source=source, run_async=run_async,
        )

    def _restart_import(
        self, registry: LinkRegistry, rec: LinkedImportRecord, root: SourceRoot,
        *, session: str | None, source: str, run_async: bool,
    ) -> dict:
        pid, iid = rec.projectId, rec.importId
        next_gen = rec.attemptGeneration + 1
        with self._lock:
            self._cancelled_imports.discard((pid, iid))
            self._import_bytes_hashed[(pid, iid)] = 0
        updated = registry.save_import(rec.model_copy(update={'attemptGeneration': next_gen}))
        device_key = self._device_key(root)
        key = (pid, iid)
        with self._lock:
            self._active_tasks_add(key)
        if run_async:
            try:
                self._device_executor(self._hash_executors, 'hash', device_key).submit(
                    self._run_background_import,
                    pid,
                    iid,
                    next_gen,
                    session,
                    source,
                )
            except RuntimeError:
                with self._lock:
                    self._active_imports.discard(key)
                interrupted = updated.model_copy(update={'status': 'interrupted', 'errorCode': 'process_interrupted', 'updatedAt': _now()})
                return self._serialize_import(registry.save_import(interrupted))
        else:
            try:
                res = self._process_import(pid, iid, expected_generation=next_gen, session=session, source=source, is_async=False)
                return self._serialize_import(res)
            finally:
                with self._lock:
                    self._active_imports.discard(key)
        return self._serialize_import(updated)

    def list_imports(self, project_id: UUID) -> list[dict]:
        pid = UUID(str(project_id))
        inst = self._project_instance(pid)
        registry = self._registry()
        if registry.list_pending_operations(pid, project_instance=inst) or registry.list_incomplete_requests(pid, project_instance=inst):
            self.reconcile_pending(pid, allow_commit_adoption=False)
        return [self._serialize_import(rec) for rec in registry.list_imports(pid, project_instance=inst)]

    def open_staged_media(self, project_id: UUID, import_id: UUID):
        pid, iid = UUID(str(project_id)), UUID(str(import_id))
        inst = self._project_instance(pid)
        registry = self._registry()
        rec = registry.get_import(pid, iid, project_instance=inst)
        if rec is None:
            raise ProjectError('找不到对应的引用导入记录。', 404)
        if rec.status == 'registered':
            raise ProjectError('引用素材已完成登记，请通过正式素材接口访问。', 409, code='revision_conflict')
        if rec.status not in {'probing', 'hashing', 'ready', 'committing'}:
            raise ProjectError('暂存预览已结束或已取消。', 409, code=rec.errorCode or 'operation_rejected')
        _, root = self._resolve_grant_and_root(
            registry, pid, inst, rec.grantId, rec.relativePath,
            expected_root_id=rec.rootId,
            unauthorized_message='当前工程缺少读取该引用素材的授权。',
            offline_message='引用素材所在的存储位置不可用。',
        )
        stream = self._local_source().open(root, rec.relativePath)
        try:
            source_stat = stream.stat()
            if rec.size is not None and source_stat.size != rec.size:
                raise ProjectError('引用素材内容已发生变化。', 409, code='source_changed')
            if rec.sampleHash is not None and self.sample_hash(stream, source_stat.size) != rec.sampleHash:
                raise ProjectError('引用素材内容已发生变化。', 409, code='source_changed')
            if (
                rec.initialTokenStrength == 'strong'
                and source_stat.tokenStrength == 'strong'
                and rec.initialChangeToken is not None
                and source_stat.changeToken != rec.initialChangeToken
            ):
                raise ProjectError('引用素材内容已发生变化。', 409, code='source_changed')
        except BaseException:
            stream.close()
            raise
        mime = 'application/octet-stream'
        if rec.metadataJson:
            try:
                mime = MediaMetadata.model_validate_json(rec.metadataJson).mimeType
            except (ValueError, TypeError):
                pass
        return stream, rec, source_stat.size, mime

    def verify_or_open_linked_asset(
        self,
        asset,
        *,
        require_verified: bool = True,
    ):
        """Shared identity and access verification for both status() and CreationAssets._open_linked_media()."""
        registry = self._registry()
        inst = self._project_instance(asset.projectId)
        binding = registry.get_binding(asset.projectId, asset.id, project_instance=inst)
        if binding is None and registry.list_pending_operations(asset.projectId, project_instance=inst):
            self.reconcile_pending(asset.projectId, allow_commit_adoption=False)
            binding = registry.get_binding(asset.projectId, asset.id, project_instance=inst)
        if binding is None:
            raise ProjectError('引用素材尚未在本机绑定源文件，请重新链接。', 409, code='source_unbound')
        _, root = self._resolve_grant_and_root(
            registry, asset.projectId, inst, binding.grantId, binding.relativePath,
            expected_root_id=binding.rootId,
            unauthorized_message='当前工程缺少读取该引用素材的授权。',
            offline_message='引用素材所在的存储位置不可用，请重新链接或恢复存储连接。',
        )
        local = self._local_source()
        stream = local.open(root, binding.relativePath)
        try:
            before = stream.stat()
            if before.size != asset.metadata.size:
                raise ProjectError('引用素材内容已发生变化，请重新验证或显式替换。', 409, code='source_changed')
            current_sample = self.sample_hash(stream, before.size)
            ver = binding.verification
            if ver is not None and ver.sampleHash is not None and current_sample != ver.sampleHash:
                raise ProjectError('引用素材内容已发生变化，请重新验证或显式替换。', 409, code='source_changed')
            with self._lock:
                session_verified = (inst, asset.id, binding.bindingVersion, before.changeToken, current_sample) in self._verified_sessions
                cached_reverify = self._reverify_results.get((inst, asset.id, binding.bindingVersion, before.changeToken))
            if cached_reverify is not None and cached_reverify[0] == 'changed':
                raise ProjectError('引用素材内容已发生变化，请重新验证或显式替换。', 409, code='source_changed')
            trusted = (
                ver is not None
                and ver.verifiedFingerprint == asset.fingerprint
                and ver.size == asset.metadata.size
                and ver.sampleHash == current_sample
                and (
                    (before.tokenStrength == 'strong' and ver.tokenStrength == 'strong' and before.changeToken == ver.changeToken)
                    or session_verified
                )
            )
            if trusted:
                stream.seek(0)
                return stream, binding, root, before
            if not require_verified:
                stream.close()
                return None, binding, root, before
            stream.seek(0)
            fp, sz = self._hash_stream(stream)
            after = stream.stat()
            if (fp, sz) != (asset.fingerprint, asset.metadata.size) or after.changeToken != before.changeToken:
                raise ProjectError('引用素材内容已发生变化，请重新验证或显式替换。', 409, code='source_changed')
            registry.update_verification(
                asset.projectId,
                asset.id,
                VerificationRecord(
                    changeToken=before.changeToken,
                    tokenStrength=before.tokenStrength,
                    size=before.size,
                    sampleHash=current_sample,
                    verifiedFingerprint=asset.fingerprint,
                    verifiedAt=_now(),
                ),
                project_instance=inst,
                expected_version=binding.bindingVersion,
                require_active_grant=True,
            )
            with self._lock:
                self._verified_sessions.add((inst, asset.id, binding.bindingVersion, before.changeToken, current_sample))
            stream.seek(0)
            return stream, binding, root, before
        except BaseException:
            stream.close()
            raise

    def status(
        self,
        project_id: UUID,
        asset_ids: set[UUID] | None = None,
        *,
        verify_sync: bool = False,
        force_reverify: bool = False,
    ) -> dict:
        pid = UUID(str(project_id))
        inst = self._project_instance(pid)
        registry = self._registry()
        if registry.list_pending_operations(pid, project_instance=inst) or registry.list_incomplete_requests(pid, project_instance=inst):
            self.reconcile_pending(pid, allow_commit_adoption=False)
        if force_reverify:
            with self._lock:
                for k in [k for k in self._reverify_failures if k[0] == inst]:
                    self._reverify_failures.pop(k, None)
                for k in [k for k in self._reverify_results if k[0] == inst]:
                    self._reverify_results.pop(k, None)
        snapshot = self.projects.snapshot(pid)
        items = []
        for asset in snapshot.assets:
            if asset.effective_storage.kind != 'linked':
                continue
            if asset_ids is not None and asset.id not in asset_ids:
                continue
            binding = registry.get_binding(pid, asset.id, project_instance=inst)
            availability, error_code = self._derive_availability(
                registry,
                inst,
                asset,
                binding=binding,
                verify_sync=verify_sync,
            )
            items.append({
                'assetId': str(asset.id),
                'name': asset.name,
                'kind': asset.kind,
                'availability': availability,
                'errorCode': error_code,
                'bindingVersion': binding.bindingVersion if binding else None,
            })
        return {
            'assets': items,
            'imports': self.list_imports(pid),
            'grants': self.list_grants(pid),
        }

    def readiness(
        self,
        project_id: UUID,
        *,
        asset_ids: list[UUID] | tuple[UUID, ...] = (),
        import_ids: list[UUID] | tuple[UUID, ...] = (),
    ) -> dict:
        """D1.2 shared dependency readiness report for generation and timeline export."""
        pid = UUID(str(project_id))
        inst = self._project_instance(pid)
        snapshot = self.projects.snapshot(pid)
        assets_by_id = {asset.id: asset for asset in snapshot.assets}
        registry = self._registry()
        if registry.list_pending_operations(pid, project_instance=inst):
            self.reconcile_pending(pid, allow_commit_adoption=False)

        asset_entries = []
        import_entries = []
        has_failure = False
        has_pending = False

        for aid in dict.fromkeys(UUID(str(x)) for x in asset_ids):
            asset = assets_by_id.get(aid)
            if asset is None:
                has_failure = True
                asset_entries.append({'assetId': str(aid), 'name': str(aid), 'availability': 'unbound', 'errorCode': 'missing_object'})
                continue
            if asset.effective_storage.kind != 'linked':
                asset_entries.append({'assetId': str(aid), 'name': asset.name, 'storage': 'managed', 'availability': 'online', 'errorCode': None})
                continue
            binding = registry.get_binding(pid, aid, project_instance=inst)
            availability, error_code = self._derive_availability(registry, inst, asset, binding=binding, verify_sync=False)
            if availability == 'verifying':
                has_pending = True
            elif availability != 'online':
                has_failure = True
            asset_entries.append({
                'assetId': str(aid),
                'name': asset.name,
                'storage': 'linked',
                'availability': availability,
                'errorCode': error_code,
                'bindingVersion': binding.bindingVersion if binding else None,
            })

        for iid in dict.fromkeys(UUID(str(x)) for x in import_ids):
            rec = registry.get_import(pid, iid, project_instance=inst)
            if rec is None:
                has_failure = True
                import_entries.append({'importId': str(iid), 'status': 'failed', 'errorCode': 'staged_import_unregistered'})
                continue
            if rec.status in {'probing', 'hashing', 'ready', 'committing'}:
                has_pending = True
            elif rec.status != 'registered':
                has_failure = True
            import_entries.append(self._serialize_import(rec))

        overall = 'failed' if has_failure else 'pending' if has_pending else 'ready'
        return {
            'overall': overall,
            'ready': overall == 'ready',
            'assets': asset_entries,
            'imports': import_entries,
        }

    def _resolve_reverify_target(self, registry: LinkRegistry, project_id: UUID, project_instance: str, asset_id: UUID, binding_version: int):
        try:
            snap = self.projects.snapshot(project_id)
        except ProjectError:
            return None
        asset = next((a for a in snap.assets if a.id == asset_id), None)
        if asset is None or asset.effective_storage.kind != 'linked':
            return None
        binding = registry.get_binding(project_id, asset_id, project_instance=project_instance)
        if binding is None or binding.bindingVersion != binding_version:
            return None
        try:
            grant, root = self._resolve_grant_and_root(
                registry, project_id, project_instance, binding.grantId, binding.relativePath, expected_root_id=binding.rootId,
            )
        except ProjectError:
            return None
        return asset, binding, grant, root

    def _run_background_reverify_loop(
        self,
        *,
        registry: LinkRegistry,
        project_id: UUID,
        project_instance: str,
        asset_id: UUID,
    ) -> None:
        asset_key = (project_instance, asset_id)
        local = self._local_source()
        try:
            while not self._shutdown.is_set():
                with self._lock:
                    target = self._desired_reverify.get(asset_key)
                if target is None:
                    return
                binding_version, expected_change_token, expected_sample = target
                resolved = self._resolve_reverify_target(registry, project_id, project_instance, asset_id, binding_version)
                if resolved is None:
                    with self._lock:
                        if self._desired_reverify.get(asset_key) == target:
                            self._desired_reverify.pop(asset_key, None)
                    return
                asset, binding, _, root = resolved

                def _should_abort() -> bool:
                    with self._lock:
                        cur_target = self._desired_reverify.get(asset_key)
                        if cur_target is not None and cur_target != target:
                            return True
                    cur_binding = registry.get_binding(project_id, asset_id, project_instance=project_instance)
                    if cur_binding is None or cur_binding.bindingVersion != binding_version:
                        return True
                    cur_grant = registry.get_grant(cur_binding.grantId, project_instance=project_instance)
                    return (
                        cur_grant is None
                        or cur_grant.projectId != project_id
                        or cur_grant.rootId != cur_binding.rootId
                        or not cur_grant.allows(cur_binding.relativePath)
                    )

                try:
                    with local.open(root, binding.relativePath) as stream:
                        before = stream.stat()
                        sample_now = self.sample_hash(stream, before.size)
                        if before.changeToken != expected_change_token or sample_now != expected_sample:
                            with self._lock:
                                if self._desired_reverify.get(asset_key) == target:
                                    self._desired_reverify[asset_key] = (binding_version, before.changeToken, sample_now)
                            continue
                        fp, sz = self._hash_stream(stream, check_abort=_should_abort)
                        after = stream.stat()
                except _ImportInterrupted:
                    with self._lock:
                        if self._desired_reverify.get(asset_key) != target:
                            continue
                        self._desired_reverify.pop(asset_key, None)
                    return
                except (OSError, ProjectError) as error:
                    err_code = self._error_code_for_exception(error)
                    fail_key = (project_instance, asset_id, binding_version, expected_change_token)
                    with self._lock:
                        prev = self._reverify_failures.get(fail_key)
                        attempts = (prev[2] + 1) if prev is not None else 0
                        delay = min(30.0, 2.0 * (2 ** min(attempts, 4)))
                        self._reverify_failures[fail_key] = (time.monotonic() + delay, err_code, attempts)
                        if self._desired_reverify.get(asset_key) == target:
                            self._desired_reverify.pop(asset_key, None)
                    return

                if _should_abort():
                    continue
                if before.changeToken != expected_change_token or after.changeToken != before.changeToken:
                    continue
                result_key = (project_instance, asset_id, binding_version, expected_change_token)
                if (fp, sz) != (asset.fingerprint, asset.metadata.size):
                    with self._lock:
                        if len(self._reverify_results) >= 512:
                            oldest = next(iter(self._reverify_results))
                            self._reverify_results.pop(oldest, None)
                        self._reverify_results[result_key] = ('changed', 'source_changed')
                        if self._desired_reverify.get(asset_key) == target:
                            self._desired_reverify.pop(asset_key, None)
                    return
                try:
                    updated = registry.update_verification(
                        project_id,
                        asset_id,
                        VerificationRecord(
                            changeToken=before.changeToken,
                            tokenStrength=before.tokenStrength,
                            size=before.size,
                            sampleHash=sample_now,
                            verifiedFingerprint=asset.fingerprint,
                            verifiedAt=_now(),
                        ),
                        project_instance=project_instance,
                        expected_version=binding_version,
                        require_active_grant=True,
                    )
                except ProjectError:
                    return
                if updated is None:
                    return
                with self._lock:
                    self._verified_sessions.add((project_instance, asset_id, binding_version, before.changeToken, sample_now))
                    for k in [k for k in self._reverify_results if k[0] == project_instance and k[1] == asset_id]:
                        self._reverify_results.pop(k, None)
                    for k in [k for k in self._reverify_failures if k[0] == project_instance and k[1] == asset_id]:
                        self._reverify_failures.pop(k, None)
                    if self._desired_reverify.get(asset_key) == target:
                        self._desired_reverify.pop(asset_key, None)
                return
        finally:
            with self._lock:
                self._reverify_in_flight.discard(asset_key)

    def _derive_availability(
        self,
        registry: LinkRegistry,
        project_instance: str,
        asset,
        *,
        binding=None,
        verify_sync: bool = False,
    ) -> tuple[str, str | None]:
        try:
            result = self.verify_or_open_linked_asset(asset, require_verified=verify_sync)
            stream, binding_now, root, stat = result
            if stream is not None:
                stream.close()
                with self._lock:
                    for k in [k for k in self._reverify_results if k[0] == project_instance and k[1] == asset.id]:
                        self._reverify_results.pop(k, None)
                return 'online', None
        except ProjectError as error:
            code = error.code or 'source_offline'
            if code == 'source_unbound':
                return 'unbound', code
            if code == 'source_unauthorized':
                return 'unauthorized', code
            if code == 'source_access_denied':
                return 'access_denied', code
            if code == 'source_changed':
                return 'changed', code
            return 'offline', 'source_offline'
        except OSError:
            return 'offline', 'source_offline'

        # Needs background reverification
        asset_key = (project_instance, asset.id)
        key = (project_instance, asset.id, binding_now.bindingVersion, stat.changeToken)
        local = self._local_source()
        try:
            with local.open(root, binding_now.relativePath) as s:
                sample_now = self.sample_hash(s, stat.size)
        except ProjectError as error:
            code = error.code or 'source_offline'
            if code == 'source_access_denied':
                return 'access_denied', code
            return 'offline', 'source_offline'
        except OSError:
            return 'offline', 'source_offline'
        schedule = False
        with self._lock:
            cached = self._reverify_results.get(key)
            if cached is not None:
                return cached
            failed = self._reverify_failures.get(key)
            if failed is not None and time.monotonic() < failed[0]:
                status_kind = 'access_denied' if failed[1] == 'source_access_denied' else 'offline'
                return status_kind, failed[1]
            if self._shutdown.is_set():
                return 'verifying', None
            self._desired_reverify[asset_key] = (binding_now.bindingVersion, stat.changeToken, sample_now)
            if asset_key not in self._reverify_in_flight:
                self._reverify_in_flight.add(asset_key)
                schedule = True
        if schedule:
            try:
                self._device_executor(self._hash_executors, 'hash', self._device_key(root)).submit(
                    self._run_background_reverify_loop,
                    registry=registry,
                    project_id=asset.projectId,
                    project_instance=project_instance,
                    asset_id=asset.id,
                )
            except RuntimeError:
                with self._lock:
                    self._reverify_in_flight.discard(asset_key)
        return 'verifying', None

    def _authorized_grant_and_root(self, project_id: UUID, project_instance: str, grant_id: str, relative_path: str | None = None):
        registry = self._registry()
        grant, root = self._resolve_grant_and_root(registry, project_id, project_instance, grant_id, relative_path)
        return registry, grant, root

    def relink(
        self,
        project_id: UUID,
        asset_id: UUID,
        grant_id: str,
        relative_path: str,
        *,
        expected_binding_version: int | None = None,
        session: str | None = None,
        operation_id: UUID | None = None,
    ) -> dict:
        pid, aid = UUID(str(project_id)), UUID(str(asset_id))
        inst = self._project_instance(pid)
        rel = _norm_rel(relative_path)
        registry = self._registry()
        req_digest: str | None = None
        if operation_id is not None:
            replayed, cached, req_digest = self._claim_or_replay(
                registry,
                pid,
                inst,
                operation_id,
                'relink',
                {
                    'assetId': str(aid),
                    'grantId': grant_id,
                    'relativePath': rel,
                    'expectedBindingVersion': expected_binding_version,
                },
                request_meta={'ownerInstanceId': self._instance_id, 'executionMode': 'sync'},
            )
            if replayed:
                return cached
        req_key = (pid, operation_id) if operation_id is not None else None
        if req_key is not None:
            with self._lock:
                self._active_requests.add(req_key)
        try:
            self._check_lease(pid, session)
            asset = self.assets.get(pid, aid)
            if asset.effective_storage.kind != 'linked':
                raise ProjectError('只有按引用导入的素材支持重新链接。', 422)
            registry, grant, root = self._authorized_grant_and_root(pid, inst, grant_id, rel)
            existing = registry.get_binding(pid, aid, project_instance=inst, include_deleted=True)
            if expected_binding_version is not None:
                if existing is None or existing.bindingVersion != expected_binding_version:
                    raise ProjectError('素材绑定版本已变化，请刷新后重试。', 409, code='revision_conflict')
                effective_expected = expected_binding_version
                create_only = False
            else:
                effective_expected = existing.bindingVersion if existing is not None else None
                create_only = existing is None
            try:
                with self._local_source().open(root, rel) as stream:
                    before = stream.stat()
                    if before.size != asset.metadata.size:
                        raise ProjectError('候选文件内容与原素材指纹不一致，如需使用新内容请执行显式替换。', 409, code='source_changed')
                    sample_now = self.sample_hash(stream, before.size)
                    stream.seek(0)
                    fp, sz = self._hash_stream(stream)
                    after = stream.stat()
            except OSError:
                raise ProjectError('候选源文件不可访问，请检查存储连接。', 409, code='source_offline') from None
            except ProjectError as error:
                if error.code == 'storage_unavailable':
                    raise ProjectError('候选源文件不可访问，请检查存储连接。', 409, code='source_offline') from None
                raise
            if (fp, sz) != (asset.fingerprint, asset.metadata.size) or after.changeToken != before.changeToken:
                raise ProjectError('候选文件内容与原素材指纹不一致，如需使用新内容请执行显式替换。', 409, code='source_changed')

            self._check_lease(pid, session)
            latest_asset = self.assets.get(pid, aid)
            if latest_asset.effective_storage.kind != 'linked':
                raise ProjectError('只有按引用导入的素材支持重新链接。', 422)
            now = _now()
            updated = registry.upsert_binding(
                AssetBinding(
                    projectId=pid,
                    projectInstance=inst,
                    assetId=aid,
                    rootId=root.rootId,
                    relativePath=rel,
                    grantId=grant.grantId,
                    verification=VerificationRecord(
                        changeToken=before.changeToken,
                        tokenStrength=before.tokenStrength,
                        size=before.size,
                        sampleHash=sample_now,
                        verifiedFingerprint=asset.fingerprint,
                        verifiedAt=now,
                    ),
                ),
                expected_version=effective_expected,
                create_only=create_only,
                require_active_grant=True,
            )
            with self._lock:
                self._verified_sessions.add((inst, aid, updated.bindingVersion, before.changeToken, sample_now))
                for k in [k for k in self._reverify_results if k[0] == inst and k[1] == aid]:
                    self._reverify_results.pop(k, None)
                for k in [k for k in self._reverify_failures if k[0] == inst and k[1] == aid]:
                    self._reverify_failures.pop(k, None)
            result = {
                'assetId': str(aid),
                'relativePath': updated.relativePath,
                'bindingVersion': updated.bindingVersion,
                'availability': 'online',
            }
            if operation_id is not None:
                registry.complete_request(pid, inst, operation_id, json.dumps(result), expected_digest=req_digest)
            return result
        except BaseException:
            if operation_id is not None:
                registry.abort_request(pid, inst, operation_id)
            raise
        finally:
            if req_key is not None:
                with self._lock:
                    self._active_requests.discard(req_key)

    def relink_folder(
        self,
        project_id: UUID,
        grant_id: str,
        asset_ids: list[UUID] | tuple[UUID, ...] | None = None,
        *,
        session: str | None = None,
    ) -> dict:
        """D2.1 folder batch relink by exact relative path only; no recursive or fuzzy matching."""
        pid = UUID(str(project_id))
        self._check_lease(pid, session)
        inst = self._project_instance(pid)
        registry, grant, _ = self._authorized_grant_and_root(pid, inst, grant_id)
        if grant.scopeKind != 'directory':
            raise ProjectError('批量重新链接需要选择目标文件夹。', 422, code='invalid_input')
        snapshot = self.projects.snapshot(pid)
        target_filter = {UUID(str(aid)) for aid in asset_ids} if asset_ids else None
        results = []
        for asset in snapshot.assets:
            storage = asset.effective_storage
            if storage.kind != 'linked':
                continue
            if target_filter is not None and asset.id not in target_filter:
                continue
            binding = registry.get_binding(pid, asset.id, project_instance=inst)
            if target_filter is None:
                # In default batch mode, relink unavailable linked assets.
                avail, _ = self._derive_availability(registry, inst, asset, binding=binding, verify_sync=False)
                if avail == 'online':
                    continue
            raw_rel = binding.relativePath if binding is not None else (storage.relativeHint or '')
            rel = _norm_rel(raw_rel)
            if not rel:
                results.append({
                    'assetId': str(asset.id),
                    'name': asset.name,
                    'relativePath': None,
                    'status': 'failed',
                    'errorCode': 'relative_path_unknown',
                    'message': '无法确定该素材的原相对路径，请单独选择文件重新链接。',
                })
                continue
            try:
                res = self.relink(
                    pid,
                    asset.id,
                    grant_id,
                    rel,
                    expected_binding_version=binding.bindingVersion if binding is not None else None,
                    session=session,
                )
                results.append({'assetId': str(asset.id), 'name': asset.name, 'status': 'relinked', **res})
            except ProjectError as error:
                results.append({
                    'assetId': str(asset.id),
                    'name': asset.name,
                    'relativePath': rel,
                    'status': 'failed',
                    'errorCode': error.code or 'operation_rejected',
                    'message': str(error),
                })
        return {'results': results}

    def replace_preview(self, project_id: UUID, old_asset_id: UUID) -> dict:
        pid, old_aid = UUID(str(project_id)), UUID(str(old_asset_id))
        snapshot = self.projects.snapshot(pid)
        old_asset = self.assets._asset(snapshot, old_aid)
        canvas_items = [
            {
                'itemId': str(item.id),
                'title': item.title,
                'kind': item.kind,
                'locked': bool(item.locked),
                'revision': item.revision,
            }
            for item in snapshot.canvasItems
            if item.binding.role == 'material' and item.binding.objectRef.assetId == old_aid
        ]
        material_item_ids = {UUID(entry['itemId']) for entry in canvas_items}
        pinned_references = [
            {
                'referenceId': str(ref.id),
                'targetSpecId': str(ref.targetSpecId),
                'binding': ref.binding,
                'role': ref.role,
                'revision': ref.revision,
            }
            for ref in snapshot.references
            if ref.active and ref.binding == 'pinned' and ref.source.assetId == old_aid
        ]
        following_references = [
            {
                'referenceId': str(ref.id),
                'sourceItemId': str(ref.source.id),
                'targetSpecId': str(ref.targetSpecId),
                'binding': ref.binding,
                'role': ref.role,
                'revision': ref.revision,
            }
            for ref in snapshot.references
            if ref.active and ref.binding == 'follow_current' and ref.source.id in material_item_ids
        ]
        timelines = []
        for doc in snapshot.editorDocuments:
            if doc.kind != 'timeline':
                continue
            clips = [
                {
                    'clipId': str(clip.id),
                    'trackId': str(track.id),
                    'inPoint': clip.inPoint,
                    'outPoint': clip.outPoint,
                }
                for track in doc.data.tracks
                for clip in track.clips
                if clip.resource.asset.assetId == old_aid
            ]
            if clips:
                timelines.append({
                    'documentId': str(doc.id),
                    'title': doc.title,
                    'clipCount': len(clips),
                    'clipIds': [c['clipId'] for c in clips],
                    'clips': clips,
                    'revision': doc.revision,
                })
        preserved_jobs = [
            {'jobId': str(job.id), 'status': job.status}
            for job in snapshot.jobs
            if any(r.assetId == old_aid for r in asset_references(job))
        ]
        preserved_results = [
            {'resultId': str(res.id), 'specId': str(res.specId)}
            for res in snapshot.results
            if any(r.assetId == old_aid for r in asset_references(res))
        ]
        other_documents = [
            {'documentId': str(doc.id), 'kind': doc.kind, 'title': doc.title, 'revision': doc.revision}
            for doc in snapshot.editorDocuments
            if doc.kind != 'timeline' and any(r.assetId == old_aid for r in asset_references(doc))
        ]
        basis = {
            'oldAssetId': str(old_aid),
            'oldAssetRevision': old_asset.revision,
            'canvasItems': canvas_items,
            'pinnedReferences': pinned_references,
            'followingReferences': following_references,
            'timelines': timelines,
        }
        preview_digest = hashlib.sha256(
            json.dumps(basis, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        ).hexdigest()
        return {
            **basis,
            'references': pinned_references,
            'otherEditorDocuments': other_documents,
            'preservedJobs': preserved_jobs,
            'preservedResults': preserved_results,
            'previewDigest': preview_digest,
        }

    def replace_source(
        self,
        project_id: UUID,
        old_asset_id: UUID,
        grant_id: str | None = None,
        relative_path: str | None = None,
        *,
        expected_preview_digest: str | None = None,
        reuse_new_asset_id: UUID | None = None,
        session: str | None = None,
        source: str = 'ui',
        operation_id: UUID | None = None,
        adopt_scope: dict | None = None,
    ) -> dict:
        pid, old_aid = UUID(str(project_id)), UUID(str(old_asset_id))
        inst = self._project_instance(pid)
        norm_path = _norm_rel(relative_path) if relative_path else None
        scope = {
            'canvasItemIds': sorted({str(UUID(str(x))) for x in (adopt_scope or {}).get('canvasItemIds', ())}),
            'referenceIds': sorted({str(UUID(str(x))) for x in (adopt_scope or {}).get('referenceIds', ())}),
            'timelineDocumentIds': sorted({str(UUID(str(x))) for x in (adopt_scope or {}).get('timelineDocumentIds', ())}),
        }
        registry = self._registry()
        req_digest: str | None = None
        if operation_id is not None:
            replayed, cached, req_digest = self._claim_or_replay(
                registry,
                pid,
                inst,
                operation_id,
                'replace_source',
                {
                    'oldAssetId': str(old_aid),
                    'grantId': grant_id,
                    'relativePath': norm_path,
                    'expectedPreviewDigest': expected_preview_digest,
                    'reuseNewAssetId': str(reuse_new_asset_id) if reuse_new_asset_id else None,
                    'adoptScope': scope,
                },
                request_meta={'ownerInstanceId': self._instance_id, 'executionMode': 'sync'},
            )
            if replayed:
                return cached
        req_key = (pid, operation_id) if operation_id is not None else None
        if req_key is not None:
            with self._lock:
                self._active_requests.add(req_key)
        try:
            self._check_lease(pid, session)
            impact = self.replace_preview(pid, old_aid)
            if expected_preview_digest is not None and impact['previewDigest'] != expected_preview_digest:
                raise ProjectError('替换影响范围或对象版本已变化，请重新预览并确认。', 409, code='preview_expired')

            allowed_items = {entry['itemId'] for entry in impact['canvasItems'] if not entry['locked']}
            allowed_refs = {entry['referenceId'] for entry in impact['pinnedReferences']}
            allowed_timelines = {entry['documentId'] for entry in impact['timelines']}
            if (
                not set(scope['canvasItemIds']).issubset(allowed_items)
                or not set(scope['referenceIds']).issubset(allowed_refs)
                or not set(scope['timelineDocumentIds']).issubset(allowed_timelines)
            ):
                raise ProjectError('所选采用范围包含已锁定或已变更的对象，请重新预览并确认。', 409, code='preview_expired')

            if reuse_new_asset_id is not None:
                new_asset = self.assets.get(pid, reuse_new_asset_id)
                new_aid = new_asset.id
                imported = {'assetId': str(new_aid), 'status': 'registered', 'fingerprint': new_asset.fingerprint}
            else:
                effective_grant_id = grant_id
                effective_norm_path = norm_path
                if not effective_grant_id and not effective_norm_path:
                    existing_binding = registry.get_binding(pid, old_aid, project_instance=inst)
                    if existing_binding is not None and existing_binding.grantId and existing_binding.relativePath:
                        effective_grant_id = existing_binding.grantId
                        effective_norm_path = _norm_rel(existing_binding.relativePath)
                if not effective_grant_id or not effective_norm_path:
                    raise ProjectError('请选择要替换的新源文件。', 422, code='invalid_input')
                # Precheck new media kind & timeline clip durations before registering new asset.
                _, _, root = self._authorized_grant_and_root(pid, inst, effective_grant_id, effective_norm_path)
                with self._local_source().open(root, effective_norm_path) as stream:
                    stat_now = stream.stat()
                    new_kind, new_meta = self._probe_source(effective_norm_path, stream, stat_now)
                old_asset = self.assets.get(pid, old_aid)
                if new_kind != old_asset.kind:
                    raise ProjectError('新文件媒体类型与原素材不一致。', 409, code='clip_range_conflict')
                for doc_entry in impact['timelines']:
                    if doc_entry['documentId'] in scope['timelineDocumentIds'] and new_meta.durationSeconds is not None:
                        for clip in doc_entry['clips']:
                            if float(clip['outPoint']) > new_meta.durationSeconds + 1e-6:
                                raise ProjectError('新媒体时长小于所选时间线片段的出点，不能自动截断。', 409, code='clip_range_conflict')
                child_op_id = uuid5(operation_id, f'replace-import:{pid}') if operation_id else None
                imported = self.start_import(
                    pid,
                    effective_grant_id,
                    [effective_norm_path],
                    session=session,
                    source=source,
                    operation_id=child_op_id,
                    run_async=False,
                )[0]
                if imported['status'] != 'registered' or not imported.get('assetId'):
                    raise ProjectError('替换引用素材失败。', 409, code=imported.get('errorCode') or 'operation_rejected')
                new_aid = UUID(str(imported['assetId']))
                new_asset = self.assets.get(pid, new_aid)

            # Re-verify selected timeline durations against registered new_asset too.
            for doc_entry in impact['timelines']:
                if doc_entry['documentId'] in scope['timelineDocumentIds'] and new_asset.metadata.durationSeconds is not None:
                    for clip in doc_entry['clips']:
                        if float(clip['outPoint']) > new_asset.metadata.durationSeconds + 1e-6:
                            result = {
                                'status': 'registered_unadopted',
                                'oldAssetId': str(old_aid),
                                'newAssetId': str(new_aid),
                                'import': imported,
                                'impact': impact,
                                'adopted': {'canvasItemIds': [], 'referenceIds': [], 'timelineDocumentIds': []},
                                'errorCode': 'clip_range_conflict',
                                'message': '新素材已登记，但时长小于所选剪辑出点，原引用未修改。',
                            }
                            if operation_id is not None:
                                registry.complete_request(pid, inst, operation_id, json.dumps(result), expected_digest=req_digest)
                            return result

            adopted = {'canvasItemIds': [], 'referenceIds': [], 'timelineDocumentIds': []}
            if any(scope.values()):
                from opendirector.application.creation.creation_canvas import CreationCanvas
                canvas = CreationCanvas(self.projects)
                canvas.assets = self.assets
                new_ref_model = asset_ref(new_asset)
                new_ref = new_ref_model.model_dump()
                new_ref_json = new_ref_model.model_dump(mode='json')
                snap = self.projects.snapshot(pid)
                batch_ops: list[dict] = []
                batch_versions: list[dict] = []
                pending_adopted = {'canvasItemIds': [], 'referenceIds': [], 'timelineDocumentIds': []}
                allowed_clips = {t['documentId']: set(t.get('clipIds') or ()) for t in impact['timelines']}
                for item_id_str in scope['canvasItemIds']:
                    item_id = UUID(item_id_str)
                    item = next((i for i in snap.canvasItems if i.id == item_id), None)
                    if item is None or item.binding.role != 'material' or item.binding.objectRef.assetId != old_aid:
                        continue
                    batch_versions.append({'objectType': 'canvas_item', 'id': item.id, 'revision': item.revision})
                    batch_ops.append({'type': 'canvas.materialize', 'payload': {'itemId': item.id, 'asset': new_ref}})
                    pending_adopted['canvasItemIds'].append(item_id_str)
                for ref_id_str in scope['referenceIds']:
                    ref_id = UUID(ref_id_str)
                    ref = next((r for r in snap.references if r.id == ref_id), None)
                    if ref is None or not ref.active or ref.binding != 'pinned' or ref.source.assetId != old_aid:
                        continue
                    batch_versions.append({'objectType': 'reference', 'id': ref.id, 'revision': ref.revision})
                    batch_ops.append({
                        'type': 'reference.update',
                        'payload': {'reference': {**ref.model_dump(mode='json'), 'source': new_ref}},
                    })
                    pending_adopted['referenceIds'].append(ref_id_str)
                for doc_id_str in scope['timelineDocumentIds']:
                    doc_id = UUID(doc_id_str)
                    doc = next((d for d in snap.editorDocuments if d.id == doc_id), None)
                    if doc is None or doc.kind != 'timeline':
                        continue
                    doc_data = doc.model_dump(mode='json')
                    target_clips = allowed_clips.get(doc_id_str)
                    changed = False
                    replaced_clip_ids = set()
                    for track in doc_data['data']['tracks']:
                        for clip in track['clips']:
                            if clip['resource']['asset']['assetId'] == str(old_aid) and (target_clips is None or str(clip['id']) in target_clips):
                                clip['resource']['asset'] = dict(new_ref_json)
                                replaced_clip_ids.add(str(clip['id']))
                                changed = True
                    if not changed:
                        continue
                    items_by_id = {str(item.id): item for item in snap.canvasItems}
                    materialized_item_ids = set(pending_adopted['canvasItemIds'])
                    updated_connections = []
                    for conn in doc_data.get('inputConnections') or ():
                        if str(conn.get('slotId')) in replaced_clip_ids or (conn.get('asset') or {}).get('assetId') == str(old_aid):
                            src_id = str(conn.get('sourceId'))
                            src_item = items_by_id.get(src_id)
                            if src_item is not None and src_item.binding.role == 'material' and (
                                src_item.binding.objectRef.assetId == new_aid or src_id in materialized_item_ids
                            ):
                                updated_connections.append({**conn, 'asset': dict(new_ref_json)})
                        else:
                            updated_connections.append(conn)
                    doc_data['inputConnections'] = updated_connections
                    batch_versions.append({'objectType': 'editor_document', 'id': doc.id, 'revision': doc.revision})
                    batch_ops.append({'type': 'editor.save', 'payload': {'document': doc_data}})
                    pending_adopted['timelineDocumentIds'].append(doc_id_str)
                if batch_ops:
                    adopt_cmd_id = uuid5(operation_id, f'replace-adopt:{pid}') if operation_id else uuid4()
                    receipt = canvas.execute(
                        parse_command({
                            'projectId': pid,
                            'commandId': adopt_cmd_id,
                            'type': 'creation.batch',
                            'expectedVersions': batch_versions,
                            'payload': {'operations': batch_ops},
                        }),
                        session=session,
                        source=source,
                    )
                    if receipt.status == 'rejected':
                        code = receipt.issues[0].code if receipt.issues else 'operation_rejected'
                        msg = receipt.issues[0].message if receipt.issues else '采用替换素材失败。'
                        result = {
                            'status': 'registered_unadopted',
                            'oldAssetId': str(old_aid),
                            'newAssetId': str(new_aid),
                            'import': imported,
                            'impact': impact,
                            'adopted': adopted,
                            'errorCode': code,
                            'message': msg,
                        }
                        if operation_id is not None:
                            registry.complete_request(pid, inst, operation_id, json.dumps(result), expected_digest=req_digest)
                        return result
                    adopted = pending_adopted

            result = {
                'status': 'adopted',
                'oldAssetId': str(old_aid),
                'newAssetId': str(new_aid),
                'import': imported,
                'impact': impact,
                'adopted': adopted,
            }
            if operation_id is not None:
                registry.complete_request(pid, inst, operation_id, json.dumps(result), expected_digest=req_digest)
            return result
        except BaseException:
            if operation_id is not None:
                registry.abort_request(pid, inst, operation_id)
            raise
        finally:
            if req_key is not None:
                with self._lock:
                    self._active_requests.discard(req_key)

    def open_read_session(self, project_id: UUID, asset_id: UUID, *, revision: int | None = None) -> dict:
        """Pin an open read-only file handle and verified stat for on-demand timeline MP4 rendering."""
        pid, aid = UUID(str(project_id)), UUID(str(asset_id))
        stream, asset = self.assets.open_media(pid, aid, revision=revision)
        try:
            initial_stat = stream.stat() if hasattr(stream, 'stat') else None
            if initial_stat is None:
                st = os.fstat(stream.fileno())
                initial_sig = ('fd', st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            else:
                initial_sig = ('stat', initial_stat.size, initial_stat.changeToken)
        except BaseException:
            stream.close()
            raise
        session_id = 'rs-' + uuid4().hex
        now = time.monotonic()
        with self._lock:
            stale = [sid for sid, entry in self._read_sessions.items() if entry['expiresAt'] <= now]
            for sid in stale:
                old = self._read_sessions.pop(sid)
                try:
                    old['stream'].close()
                except Exception:
                    pass
            self._read_sessions[session_id] = {
                'projectId': pid,
                'assetId': aid,
                'size': asset.metadata.size,
                'mimeType': asset.metadata.mimeType,
                'revision': asset.revision,
                'fingerprint': asset.fingerprint,
                'initialSig': initial_sig,
                'stream': stream,
                'ioLock': Lock(),
                'expiresAt': now + _READ_SESSION_TTL_SECONDS,
            }
        return {
            'sessionId': session_id,
            'assetId': str(aid),
            'size': asset.metadata.size,
            'mimeType': asset.metadata.mimeType,
            'revision': asset.revision,
        }

    def read_session_range(self, project_id: UUID, session_id: str, start: int, end: int) -> bytes:
        pid = UUID(str(project_id))
        if start < 0 or end <= start:
            raise ProjectError('无效的字节范围请求。', 416, code='invalid_input')
        with self._lock:
            entry = self._read_sessions.get(session_id)
            if entry is None or entry['projectId'] != pid:
                raise ProjectError('媒体读取会话已关闭或不存在。', 404, code='storage_unavailable')
            if entry['expiresAt'] <= time.monotonic():
                self._read_sessions.pop(session_id, None)
                try:
                    entry['stream'].close()
                except Exception:
                    pass
                raise ProjectError('媒体读取会话已超时。', 409, code='storage_unavailable')
            entry['expiresAt'] = time.monotonic() + _READ_SESSION_TTL_SECONDS
        stream = entry['stream']
        if end > entry['size']:
            raise ProjectError('请求的字节范围超出媒体大小。', 416, code='invalid_input')
        expected_len = end - start
        with entry['ioLock']:
            try:
                if hasattr(stream, 'stat'):
                    cur_stat = stream.stat()
                    cur_sig = ('stat', cur_stat.size, cur_stat.changeToken)
                else:
                    st = os.fstat(stream.fileno())
                    cur_sig = ('fd', st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                if cur_sig != entry['initialSig']:
                    raise ProjectError('导出期间引用素材内容发生变化，已中止导出。', 409, code='source_changed')
                stream.seek(start)
                data = stream.read(expected_len)
                if len(data) != expected_len:
                    raise ProjectError('导出期间读取引用素材不完整，已中止导出。', 409, code='source_offline')
                return data
            except ProjectError:
                self.close_read_session(pid, session_id)
                raise
            except OSError as error:
                self.close_read_session(pid, session_id)
                raise ProjectError('导出期间外部媒体不可访问，已中止导出。', 409, code='source_offline') from error

    def close_read_session(self, project_id: UUID, session_id: str) -> None:
        pid = UUID(str(project_id))
        with self._lock:
            entry = self._read_sessions.get(session_id)
            if entry is None or entry['projectId'] != pid:
                return
            self._read_sessions.pop(session_id, None)
        try:
            entry['stream'].close()
        except Exception:
            pass

    @staticmethod
    def _build_link_import_command(project_id: UUID, operation_id: UUID, data: dict):
        return parse_command({
            'projectId': project_id,
            'commandId': operation_id,
            'type': 'asset.linkImport',
            'payload': {
                'importId': data['importId'],
                'name': data['originalName'],
                'expectedKind': data['expectedKind'],
                'fingerprint': data['fingerprint'],
                'metadata': data['metadata'],
                'originalName': data['originalName'],
                'relativeHint': data['relativePath'],
            },
        })

    @staticmethod
    def _import_binding(rec: LinkedImportRecord, asset_id: UUID, data: dict, now) -> AssetBinding:
        real_token = data.get('changeToken')
        verification = (
            VerificationRecord(
                changeToken=real_token,
                tokenStrength=data.get('tokenStrength', 'strong'),
                size=int(data.get('size', 0)),
                sampleHash=data.get('sampleHash'),
                verifiedFingerprint=data['fingerprint'],
                verifiedAt=now,
            )
            if real_token
            else None
        )
        return AssetBinding(
            projectId=rec.projectId,
            projectInstance=rec.projectInstance,
            assetId=asset_id,
            rootId=data.get('rootId', rec.rootId),
            relativePath=data.get('relativePath', rec.relativePath),
            grantId=data.get('grantId', rec.grantId),
            verification=verification,
        )

    def _apply_import_binding(self, registry: LinkRegistry, project_id: UUID, project_instance: str, asset_id: UUID, data: dict, rec: LinkedImportRecord | None) -> None:
        now = _now()
        if rec is not None and registry.get_binding(project_id, asset_id, project_instance=project_instance, include_deleted=True) is None:
            registry.upsert_binding(self._import_binding(rec, asset_id, data, now), create_only=True)
        if rec is not None and rec.status != 'registered':
            registry.save_import(
                rec.model_copy(
                    update={
                        'status': 'registered',
                        'assetId': asset_id,
                        'fingerprint': data.get('fingerprint') or rec.fingerprint,
                        'size': data.get('size', rec.size),
                        'bytesHashed': data.get('size', rec.size) or rec.bytesHashed,
                        'errorCode': None,
                        'updatedAt': now,
                    }
                )
            )

    def _reconcile_incomplete_requests(
        self,
        registry: LinkRegistry,
        project_id: UUID | None,
        project_instance: str | None = None,
        *,
        allow_commit_adoption: bool = True,
    ) -> None:
        for req in registry.list_incomplete_requests(project_id, project_instance=project_instance):
            pid, inst, op_id, kind = req['projectId'], req['projectInstance'], req['operationId'], req['kind']
            raw_req = json.loads(req['requestJson'])
            payload = raw_req['payload']
            req_digest = req['requestDigest']
            with self._lock:
                if (pid, op_id) in self._active_requests:
                    continue
                if not allow_commit_adoption and raw_req.get('ownerInstanceId') == self._instance_id:
                    continue
                if kind == 'consolidate' and (pid, op_id) in self._active_consolidations:
                    continue
                if kind == 'import' and any((pid, uuid5(op_id, f'import:{pid}:{inst}:{idx}')) in self._active_imports for idx in range(len(payload['relativePaths']))):
                    continue
            if kind == 'consolidate':
                aid = UUID(payload['assetId'])
                try:
                    records = self.projects.records(pid)
                except (OSError, ProjectError):
                    continue
                matched = next((r for r in records if r.command.commandId == op_id), None)
                if matched is not None and matched.receipt.status in {'applied', 'noop'}:
                    asset = next((a for a in records[0].snapshot.assets if a.id == aid), None)
                    if asset is not None and asset.effective_storage.kind == 'managed':
                        registry.complete_request(
                            pid,
                            inst,
                            op_id,
                            json.dumps({'assetId': str(aid), 'storage': 'managed', 'revision': asset.revision}),
                            expected_digest=req_digest,
                        )
                        continue
                pending = registry.get_operation(op_id, project_id=pid, project_instance=inst)
                if pending is None or pending.status == 'discarded':
                    registry.abort_request(pid, inst, op_id)
            elif kind == 'import':
                rel_paths = payload.get('relativePaths', [])
                recs = [registry.get_import(pid, uuid5(op_id, f'import:{pid}:{inst}:{i}'), project_instance=inst) for i in range(len(rel_paths))]
                if all(r is not None for r in recs):
                    if all(r.status not in {'probing', 'hashing', 'ready', 'committing', 'interrupted'} for r in recs):
                        registry.complete_request(
                            pid,
                            inst,
                            op_id,
                            json.dumps([self._serialize_import(r) for r in recs]),
                            expected_digest=req_digest,
                        )
                elif all(r is None for r in recs) and allow_commit_adoption:
                    registry.abort_request(pid, inst, op_id)
            elif kind == 'replace_source':
                child_op = uuid5(op_id, f'replace-import:{pid}')
                child_rec = registry.get_import(pid, uuid5(child_op, f'import:{pid}:{inst}:0'), project_instance=inst)
                adopt_scope = payload.get('adoptScope') or {}
                has_scope = any(adopt_scope.values())
                if child_rec is not None and child_rec.status == 'registered' and child_rec.assetId is not None:
                    adopt_committed = not has_scope
                    if has_scope:
                        adopt_cmd_id = uuid5(op_id, f'replace-adopt:{pid}')
                        try:
                            records = self.projects.records(pid)
                            adopt_committed = any(
                                r.command.commandId == adopt_cmd_id and r.receipt.status in {'applied', 'noop'}
                                for r in records
                            )
                        except (OSError, ProjectError):
                            adopt_committed = False
                    if adopt_committed:
                        registry.complete_request(
                            pid,
                            inst,
                            op_id,
                            json.dumps({
                                'status': 'adopted',
                                'oldAssetId': payload['oldAssetId'],
                                'newAssetId': str(child_rec.assetId),
                                'import': self._serialize_import(child_rec),
                                'adopted': adopt_scope if has_scope else {'canvasItemIds': [], 'referenceIds': [], 'timelineDocumentIds': []},
                            }),
                            expected_digest=req_digest,
                        )
                    elif allow_commit_adoption:
                        registry.abort_request(pid, inst, op_id)
                elif (child_rec is None and allow_commit_adoption) or (child_rec is not None and child_rec.status in {'failed', 'cancelled'}):
                    registry.abort_request(pid, inst, op_id)

    def reconcile_pending(self, project_id: UUID | None = None, *, allow_commit_adoption: bool = True) -> list[dict]:
        pid_filter = UUID(str(project_id)) if project_id is not None else None
        inst_filter = self._project_instance(pid_filter) if pid_filter is not None else None
        registry = self._registry()
        with self._reconcile_lock:
            with self.projects.local.transaction():
                self.projects._recover()
            reconciled = []
            for op in registry.list_pending_operations(pid_filter, project_instance=inst_filter):
                pid, inst = op.projectId, op.projectInstance
                try:
                    if self._project_instance(pid) != inst:
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    records = self.projects.records(pid)
                except (OSError, ProjectError):
                    continue
                data = json.loads(op.payloadJson or '{}')
                matched = next((r for r in records if r.command.commandId == op.operationId), None)
                current_snapshot = records[0].snapshot

                if matched is not None:
                    if matched.receipt.status == 'rejected':
                        if op.kind == 'import' and data.get('importId'):
                            rec = registry.get_import(pid, UUID(data['importId']), project_instance=inst)
                            if rec is not None and rec.status != 'registered':
                                err_code = matched.receipt.issues[0].code if matched.receipt.issues else 'operation_rejected'
                                registry.save_import(rec.model_copy(update={'status': 'failed', 'errorCode': err_code, 'updatedAt': _now()}))
                        elif op.kind == 'consolidate':
                            self._discard_staging(pid, data.get('uploadHandle'))
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        registry.abort_request(pid, inst, op.operationId)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue

                    if op.kind == 'import':
                        rec = registry.get_import(pid, UUID(data['importId']), project_instance=inst) if data.get('importId') else None
                        target_asset = next((a for a in current_snapshot.assets if a.id == op.assetId), None) or next(
                            (a for a in matched.snapshot.assets if a.id == op.assetId), None
                        )
                        if target_asset is not None and data.get('fingerprint') and (
                            target_asset.fingerprint != data['fingerprint']
                            or (data.get('size') is not None and target_asset.metadata.size != int(data['size']))
                        ):
                            if rec is not None and rec.status != 'registered':
                                registry.save_import(rec.model_copy(update={'status': 'failed', 'errorCode': 'source_changed', 'updatedAt': _now()}))
                            finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                            reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                            continue
                        self._apply_import_binding(registry, pid, inst, op.assetId, data, rec)
                    elif op.kind == 'consolidate':
                        target_asset = next((a for a in current_snapshot.assets if a.id == op.assetId), None)
                        if target_asset is None or target_asset.effective_storage.kind == 'managed':
                            registry.soft_delete_binding(pid, op.assetId, project_instance=inst)
                        self._discard_staging(pid, data.get('uploadHandle'))
                    elif op.kind == 'remove':
                        remaining_ids = {a.id for a in current_snapshot.assets}
                        for aid_str in data.get('assetIds', [str(op.assetId)]):
                            aid = UUID(str(aid_str))
                            if aid not in remaining_ids:
                                registry.soft_delete_binding(pid, aid, project_instance=inst)
                        if data.get('clearHistory'):
                            from opendirector.application.creation.creation_history import CreationHistory
                            retained = CreationHistory(self.projects, assets=self.assets).retained_binding_asset_ids(pid, records=records)
                            registry.purge_deleted_bindings(pid, retained, project_instance=inst)
                    finished = registry.finish_operation(op.operationId, 'completed', project_id=pid)
                    reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                    continue

                if op.kind == 'import':
                    if not allow_commit_adoption:
                        continue
                    rec = registry.get_import(pid, UUID(data['importId']), project_instance=inst) if data.get('importId') else None
                    if rec is None or rec.status == 'cancelled' or not data.get('metadata'):
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    if data.get('ownerInstanceId') == self._instance_id:
                        if rec.status in {'probing', 'hashing', 'ready', 'committing'}:
                            registry.save_import(rec.model_copy(update={'status': 'interrupted', 'errorCode': 'process_interrupted', 'updatedAt': _now()}))
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    try:
                        self._resolve_grant_and_root(registry, pid, inst, rec.grantId, rec.relativePath, expected_root_id=rec.rootId)
                    except ProjectError as error:
                        registry.save_import(rec.model_copy(update={'status': 'failed', 'errorCode': error.code or 'source_offline', 'updatedAt': _now()}))
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    if rec.status != 'ready':
                        rec = registry.save_import(
                            rec.model_copy(
                                update={
                                    'status': 'ready',
                                    'fingerprint': data['fingerprint'],
                                    'size': data['size'],
                                    'errorCode': None,
                                    'updatedAt': _now(),
                                }
                            )
                        )
                    command = self._build_link_import_command(pid, op.operationId, data)
                    try:
                        receipt = self.assets.register_linked(command, source='background')
                    except (Timeout, OSError):
                        continue
                    except ProjectError as error:
                        if error.code in {'storage_unavailable', 'storage_busy'} or error.status == 503:
                            continue
                        registry.save_import(rec.model_copy(update={'status': 'failed', 'errorCode': error.code or 'operation_rejected', 'updatedAt': _now()}))
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    if receipt.status == 'rejected':
                        err_code = receipt.issues[0].code if receipt.issues else 'operation_rejected'
                        registry.save_import(rec.model_copy(update={'status': 'failed', 'errorCode': err_code, 'updatedAt': _now()}))
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    self._apply_import_binding(registry, pid, inst, op.assetId, data, rec)
                    finished = registry.finish_operation(op.operationId, 'completed', project_id=pid)
                    self._notify_commit(pid)
                    reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                elif op.kind == 'consolidate':
                    if not allow_commit_adoption:
                        continue
                    if data.get('ownerInstanceId') == self._instance_id:
                        self._discard_staging(pid, data.get('uploadHandle'))
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        registry.abort_request(pid, inst, op.operationId)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    asset = next((a for a in current_snapshot.assets if a.id == op.assetId), None)
                    handle_str = data.get('uploadHandle')
                    if asset is None:
                        self._discard_staging(pid, handle_str)
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        registry.abort_request(pid, inst, op.operationId)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    if asset.effective_storage.kind == 'managed':
                        registry.soft_delete_binding(pid, op.assetId, project_instance=inst)
                        self._discard_staging(pid, handle_str)
                        finished = registry.finish_operation(op.operationId, 'completed', project_id=pid)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    binding = registry.get_binding(pid, op.assetId, project_instance=inst)
                    expected_rev = data.get('expectedAssetRevision')
                    staged_ok = False
                    if handle_str and binding is not None and (op.expectedBindingVersion is None or binding.bindingVersion == op.expectedBindingVersion) and (expected_rev is None or asset.revision == expected_rev):
                        try:
                            with self.assets.uploads.lock(pid, UUID(handle_str)):
                                _, _, record = self.assets.uploads.ready(pid, UUID(handle_str), None)
                                staged_ok = (record.fingerprint, record.metadata.size) == (data.get('fingerprint'), data.get('size'))
                        except (OSError, ValueError, ProjectError):
                            staged_ok = False
                    if not staged_ok:
                        self._discard_staging(pid, handle_str)
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        registry.abort_request(pid, inst, op.operationId)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    command = parse_command({
                        'projectId': pid,
                        'commandId': op.operationId,
                        'type': 'asset.consolidate',
                        'expectedVersions': [{'objectType': 'asset', 'id': op.assetId, 'revision': asset.revision}],
                        'payload': {
                            'assetId': op.assetId,
                            'uploadHandle': UUID(handle_str),
                            'fingerprint': data['fingerprint'],
                            'size': data['size'],
                        },
                    })
                    try:
                        receipt = self.assets.consolidate(command, source='background')
                    except (Timeout, OSError):
                        continue
                    except ProjectError as error:
                        if error.code in {'storage_unavailable', 'storage_busy'} or error.status == 503:
                            continue
                        self._discard_staging(pid, handle_str)
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        registry.abort_request(pid, inst, op.operationId)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    if receipt.status == 'rejected':
                        self._discard_staging(pid, handle_str)
                        finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                        registry.abort_request(pid, inst, op.operationId)
                        reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                        continue
                    registry.soft_delete_binding(pid, op.assetId, project_instance=inst)
                    finished = registry.finish_operation(op.operationId, 'completed', project_id=pid)
                    self._notify_commit(pid)
                    reconciled.append({'operationId': str(op.operationId), 'status': finished.status})
                elif op.kind in {'remove', 'consolidate_undo'}:
                    finished = registry.finish_operation(op.operationId, 'discarded', project_id=pid)
                    reconciled.append({'operationId': str(op.operationId), 'status': finished.status})

            self._reconcile_incomplete_requests(registry, pid_filter, inst_filter, allow_commit_adoption=allow_commit_adoption)
            return reconciled

    def startup_recover(self, *, resume: bool = True) -> dict:
        reconciled = self.reconcile_pending(None)
        resumed: list[str] = []
        if not resume or self._shutdown.is_set():
            return {'reconciled': reconciled, 'resumed': resumed}
        registry = self._registry()
        for rec in registry.list_imports(None, statuses=('probing', 'hashing', 'ready', 'interrupted')):
            key = (rec.projectId, rec.importId)
            with self._lock:
                if key in self._active_imports or key in self._cancelled_imports:
                    continue
            try:
                if self._project_instance(rec.projectId) != rec.projectInstance:
                    continue
            except (OSError, ProjectError):
                continue
            try:
                _, root = self._resolve_grant_and_root(registry, rec.projectId, rec.projectInstance, rec.grantId, rec.relativePath, expected_root_id=rec.rootId)
            except ProjectError as error:
                registry.save_import(
                    rec.model_copy(
                        update={
                            'status': 'failed',
                            'errorCode': error.code or 'source_offline',
                            'updatedAt': _now(),
                        }
                    )
                )
                continue
            device_key = self._device_key(root)
            updated = registry.save_import(
                rec.model_copy(update={'status': 'probing' if rec.status == 'probing' else 'hashing', 'errorCode': None, 'updatedAt': _now()})
            )
            with self._lock:
                if self._shutdown.is_set():
                    registry.save_import(
                        updated.model_copy(update={'status': 'interrupted', 'errorCode': 'process_interrupted', 'updatedAt': _now()})
                    )
                    break
                self._active_tasks_add(key)
            try:
                if updated.status == 'probing':
                    self._device_executor(self._probe_executors, 'probe', device_key).submit(
                        self._run_async_probe_and_queue_hash,
                        updated.projectId,
                        updated.importId,
                        updated.attemptGeneration,
                        device_key,
                        None,
                        'background',
                    )
                else:
                    self._device_executor(self._hash_executors, 'hash', device_key).submit(
                        self._run_background_import,
                        updated.projectId,
                        updated.importId,
                        updated.attemptGeneration,
                        None,
                        'background',
                    )
                resumed.append(str(updated.importId))
            except RuntimeError:
                with self._lock:
                    self._active_imports.discard(key)
                registry.save_import(
                    updated.model_copy(update={'status': 'interrupted', 'errorCode': 'process_interrupted', 'updatedAt': _now()})
                )
        return {'reconciled': reconciled, 'resumed': resumed}

    def _discard_staging(self, project_id: UUID, upload_handle: UUID | str | None) -> None:
        if not upload_handle:
            return
        try:
            self.assets.uploads.discard_trusted(project_id, UUID(str(upload_handle)))
        except (OSError, ValueError, ProjectError):
            pass

    def consolidate(
        self,
        project_id: UUID,
        asset_id: UUID,
        *,
        session: str | None = None,
        source: str = 'ui',
        operation_id: UUID | None = None,
    ) -> dict:
        pid, aid = UUID(str(project_id)), UUID(str(asset_id))
        inst = self._project_instance(pid)
        registry = self._registry()
        req_digest: str | None = None
        if operation_id is not None:
            replayed, cached, req_digest = self._claim_or_replay(
                registry,
                pid,
                inst,
                operation_id,
                'consolidate',
                {'assetId': str(aid)},
                request_meta={'ownerInstanceId': self._instance_id, 'executionMode': 'sync'},
            )
            if replayed:
                return cached
        op_id = operation_id or uuid4()
        cons_key = (pid, op_id)
        req_key = (pid, operation_id) if operation_id is not None else None
        with self._lock:
            self._active_consolidations.add(cons_key)
            if req_key is not None:
                self._active_requests.add(req_key)
        cleanup_handle = None
        try:
            asset = self.assets.get(pid, aid)
            if asset.effective_storage.kind == 'managed':
                result = {'assetId': str(aid), 'storage': 'managed', 'revision': asset.revision}
                if operation_id is not None:
                    registry.complete_request(pid, inst, operation_id, json.dumps(result), expected_digest=req_digest)
                return result
            if source not in {'background', 'external'}:
                self._check_lease(pid, session)
            handle = uuid5(op_id, 'consolidate-upload')
            stream, verified_asset = self.assets.open_media(pid, aid)
            with stream:
                writer = self.assets.uploads.begin(pid, handle, None, verified_asset.name, expected_kind=verified_asset.kind, trusted=True)
                cleanup_handle = handle
                try:
                    copy_verified_asset(
                        stream,
                        writer,
                        size=verified_asset.metadata.size,
                        fingerprint=verified_asset.fingerprint,
                        mismatch_code='source_changed',
                        mismatch_message='引用素材内容已发生变化，无法归并。',
                    )
                    staged = writer.finish()
                finally:
                    writer.abort()
            if (staged.fingerprint, staged.metadata.size) != (verified_asset.fingerprint, verified_asset.metadata.size):
                raise ProjectError('引用素材内容已发生变化，无法归并。', 409, code='source_changed')

            active_binding = registry.get_binding(pid, aid, project_instance=inst)
            registry.prepare_operation(
                PendingOperation(
                    operationId=op_id,
                    projectId=pid,
                    projectInstance=inst,
                    kind='consolidate',
                    assetId=aid,
                    expectedBindingVersion=active_binding.bindingVersion if active_binding is not None else None,
                    payloadJson=json.dumps(
                        {
                            'uploadHandle': str(handle),
                            'fingerprint': staged.fingerprint,
                            'size': staged.metadata.size,
                            'expectedAssetRevision': verified_asset.revision,
                            'ownerInstanceId': self._instance_id,
                            'executionMode': 'sync',
                        },
                        sort_keys=True,
                    ),
                    status='prepared',
                )
            )
            command = parse_command({
                'projectId': pid,
                'commandId': op_id,
                'type': 'asset.consolidate',
                'expectedVersions': [{'objectType': 'asset', 'id': aid, 'revision': verified_asset.revision}],
                'payload': {
                    'assetId': aid,
                    'uploadHandle': handle,
                    'fingerprint': staged.fingerprint,
                    'size': staged.metadata.size,
                },
            })
            cleanup_handle = None
            try:
                receipt = self.assets.consolidate(command, session=session, source=source)
            except ProjectError as error:
                if error.code not in {'storage_unavailable', 'storage_busy'} and error.status != 503:
                    cleanup_handle = handle
                    registry.finish_operation(op_id, 'discarded', project_id=pid)
                raise
            except (Timeout, OSError):
                raise
            except Exception:
                if self.projects.replay(command) is None:
                    cleanup_handle = handle
                    registry.finish_operation(op_id, 'discarded', project_id=pid)
                raise
            if receipt.status == 'rejected':
                cleanup_handle = handle
                registry.finish_operation(op_id, 'discarded', project_id=pid)
                code = receipt.issues[0].code if receipt.issues else 'operation_rejected'
                msg = receipt.issues[0].message if receipt.issues else '归并素材失败。'
                raise ProjectError(msg, 409, code=code)
            registry.soft_delete_binding(pid, aid, project_instance=inst, expected_version=active_binding.bindingVersion if active_binding is not None else None)
            registry.finish_operation(op_id, 'completed', project_id=pid)
            updated = self.assets.get(pid, aid)
            self._notify_commit(pid)
            result = {'assetId': str(aid), 'storage': 'managed', 'revision': updated.revision}
        except BaseException:
            self._discard_staging(pid, cleanup_handle)
            if operation_id is not None:
                registry.abort_request(pid, inst, operation_id)
            raise
        finally:
            with self._lock:
                self._active_consolidations.discard(cons_key)
                if req_key is not None:
                    self._active_requests.discard(req_key)
        if operation_id is not None:
            registry.complete_request(pid, inst, operation_id, json.dumps(result), expected_digest=req_digest)
        return result

    def archive_preflight(self, project_id: UUID, *, asset_ids: set[UUID] | None = None) -> dict:
        pid = UUID(str(project_id))
        snapshot = self.projects.snapshot(pid)
        inst = self._project_instance(pid)
        report = self.status(pid, asset_ids=asset_ids, verify_sync=True)
        assets_report = report['assets']
        offline = [item for item in assets_report if item['availability'] == 'offline']
        access_denied = [item for item in assets_report if item['availability'] == 'access_denied']
        changed = [item for item in assets_report if item['availability'] == 'changed']
        unbound = [item for item in assets_report if item['availability'] == 'unbound']
        unauthorized = [item for item in assets_report if item['availability'] == 'unauthorized']
        verifying = [item for item in assets_report if item['availability'] == 'verifying']
        active_imports = [
            item for item in report['imports']
            if item['status'] in {'probing', 'hashing', 'ready', 'committing', 'interrupted'}
        ]
        linked_by_id = {
            str(asset.id): asset
            for asset in snapshot.assets
            if asset.effective_storage.kind == 'linked'
        }
        linked_assets = [
            {
                'assetId': item['assetId'],
                'name': item['name'],
                'kind': item['kind'],
                'size': linked_by_id[item['assetId']].metadata.size if item['assetId'] in linked_by_id else 0,
            }
            for item in assets_report
        ]
        total_linked = sum(entry['size'] for entry in linked_assets)
        total_managed = sum(
            asset.metadata.size
            for asset in snapshot.assets
            if asset.effective_storage.kind == 'managed'
        )
        return {
            'portable': len(assets_report) == 0 and len(active_imports) == 0,
            'hasLinkedAssets': len(linked_assets) > 0,
            'linkedAssets': linked_assets,
            'totalBytes': total_linked,
            'projectRevision': snapshot.project.revision,
            'eventCursor': snapshot.eventCursor,
            'projectInstance': inst,
            'linkedCount': len(assets_report),
            'totalManagedBytes': total_managed,
            'offlineAssets': offline,
            'accessDeniedAssets': access_denied,
            'changedAssets': changed,
            'unboundAssets': unbound,
            'unauthorizedAssets': unauthorized,
            'verifyingAssets': verifying,
            'activeImports': active_imports,
            'unconsolidatedAssets': assets_report,
        }
