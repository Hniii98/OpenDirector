"""SQLite-backed Host-local LinkRegistry stored outside project files and catalog.lock."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Literal
from uuid import UUID

from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.local_projects import _retry_sqlite
from opendirector.ports.link_registry import (
    AssetBinding,
    LinkedImportRecord,
    PendingOperation,
    SourceGrant,
    VerificationRecord,
)
from opendirector.ports.media_sources import SourceRoot

_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_roots (
    root_id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    location TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_grants (
    grant_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    project_instance TEXT NOT NULL,
    root_id TEXT NOT NULL,
    scope_kind TEXT NOT NULL,
    allowed_paths_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_source_grants_project ON source_grants(project_id, project_instance);
CREATE TABLE IF NOT EXISTS asset_bindings (
    project_id TEXT NOT NULL,
    project_instance TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    root_id TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    binding_version INTEGER NOT NULL,
    verification_json TEXT,
    deleted_at TEXT,
    PRIMARY KEY (project_id, project_instance, asset_id)
);
CREATE INDEX IF NOT EXISTS idx_asset_bindings_project ON asset_bindings(project_id, project_instance);
CREATE TABLE IF NOT EXISTS linked_imports (
    import_id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_instance TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    root_id TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    original_name TEXT NOT NULL,
    expected_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    asset_id TEXT,
    fingerprint TEXT,
    size INTEGER,
    bytes_hashed INTEGER NOT NULL DEFAULT 0,
    attempt_generation INTEGER NOT NULL DEFAULT 1,
    error_code TEXT,
    initial_change_token TEXT,
    initial_token_strength TEXT,
    sample_hash TEXT,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_linked_imports_project ON linked_imports(project_id, project_instance, status);
CREATE TABLE IF NOT EXISTS pending_operations (
    operation_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_instance TEXT NOT NULL,
    kind TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    expected_binding_version INTEGER,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    PRIMARY KEY (project_id, project_instance, operation_id)
);
CREATE INDEX IF NOT EXISTS idx_pending_operations_project ON pending_operations(project_id, project_instance, status);
CREATE TABLE IF NOT EXISTS operation_requests (
    project_id TEXT NOT NULL,
    project_instance TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    request_json TEXT NOT NULL,
    receipt_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, project_instance, operation_id)
);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_root(row: sqlite3.Row) -> SourceRoot:
    return SourceRoot(
        rootId=row['root_id'],
        providerId=row['provider_id'],
        displayName=row['display_name'],
        location=row['location'],
    )


def _row_to_grant(row: sqlite3.Row) -> SourceGrant:
    return SourceGrant(
        grantId=row['grant_id'],
        projectId=UUID(row['project_id']),
        projectInstance=row['project_instance'],
        rootId=row['root_id'],
        scopeKind=row['scope_kind'],
        allowedPaths=tuple(json.loads(row['allowed_paths_json'])),
        createdAt=datetime.fromisoformat(row['created_at']),
        revokedAt=datetime.fromisoformat(row['revoked_at']) if row['revoked_at'] else None,
        expiresAt=datetime.fromisoformat(row['expires_at']) if row['expires_at'] else None,
    )


def _row_to_binding(row: sqlite3.Row) -> AssetBinding:
    ver_raw = row['verification_json']
    del_raw = row['deleted_at']
    return AssetBinding(
        projectId=UUID(row['project_id']),
        projectInstance=row['project_instance'],
        assetId=UUID(row['asset_id']),
        rootId=row['root_id'],
        relativePath=row['relative_path'],
        grantId=row['grant_id'],
        bindingVersion=int(row['binding_version']),
        verification=VerificationRecord.model_validate_json(ver_raw) if ver_raw else None,
        deletedAt=datetime.fromisoformat(del_raw) if del_raw else None,
    )


def _row_to_import(row: sqlite3.Row) -> LinkedImportRecord:
    return LinkedImportRecord(
        importId=UUID(row['import_id']),
        operationId=UUID(row['operation_id']),
        projectId=UUID(row['project_id']),
        projectInstance=row['project_instance'],
        grantId=row['grant_id'],
        rootId=row['root_id'],
        relativePath=row['relative_path'],
        originalName=row['original_name'],
        expectedKind=row['expected_kind'],
        status=row['status'],
        assetId=UUID(row['asset_id']) if row['asset_id'] else None,
        fingerprint=row['fingerprint'],
        size=row['size'],
        bytesHashed=int(row['bytes_hashed'] or 0),
        attemptGeneration=int(row['attempt_generation'] or 1),
        errorCode=row['error_code'],
        initialChangeToken=row['initial_change_token'],
        initialTokenStrength=row['initial_token_strength'],
        sampleHash=row['sample_hash'],
        metadataJson=row['metadata_json'],
        createdAt=datetime.fromisoformat(row['created_at']),
        updatedAt=datetime.fromisoformat(row['updated_at']),
    )


def _row_to_operation(row: sqlite3.Row) -> PendingOperation:
    return PendingOperation(
        operationId=UUID(row['operation_id']),
        projectId=UUID(row['project_id']),
        projectInstance=row['project_instance'],
        kind=row['kind'],
        assetId=UUID(row['asset_id']),
        expectedBindingVersion=row['expected_binding_version'],
        payloadJson=row['payload_json'],
        status=row['status'],
    )


class SqliteLinkRegistry:
    """Host-local SQLite store for linked-media bindings and recovery."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.database = self.state_dir / 'linked-media-v2.sqlite'

        def init_db():
            db = sqlite3.connect(self.database, timeout=15, isolation_level=None)
            try:
                db.execute('PRAGMA busy_timeout=15000')
                db.execute('PRAGMA journal_mode=WAL')
                db.executescript(_SCHEMA)
            finally:
                db.close()

        _retry_sqlite(init_db, timeout=15.0)

    @contextmanager
    def _tx(self, *, immediate: bool = False):
        def open_conn():
            conn = sqlite3.connect(self.database, timeout=15, isolation_level=None)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute('PRAGMA busy_timeout=15000')
                if not immediate:
                    conn.execute('PRAGMA query_only=ON')
                return conn
            except BaseException:
                conn.close()
                raise

        db = _retry_sqlite(open_conn, timeout=15.0)
        try:
            if immediate:
                _retry_sqlite(lambda: db.execute('BEGIN IMMEDIATE'), timeout=15.0, db=db)
            yield db
            if immediate and db.in_transaction:
                db.execute('COMMIT')
        except BaseException:
            if immediate and db.in_transaction:
                db.execute('ROLLBACK')
            raise
        finally:
            db.close()

    @staticmethod
    def _require_active_grant(
        db: sqlite3.Connection,
        project_id: UUID,
        project_instance: str,
        grant_id: str,
        root_id: str,
        relative_path: str,
        now_iso: str,
    ) -> None:
        grant_row = db.execute(
            'SELECT * FROM source_grants WHERE grant_id=? AND project_instance=?',
            (grant_id, project_instance),
        ).fetchone()
        if grant_row is None:
            raise ProjectError('当前工程缺少读取所选文件的授权。', 403, code='source_unauthorized')
        grant = _row_to_grant(grant_row)
        if (
            grant.projectId != project_id
            or grant.rootId != root_id
            or not grant.allows(relative_path, now=datetime.fromisoformat(now_iso))
        ):
            raise ProjectError('当前工程缺少读取所选文件的授权。', 403, code='source_unauthorized')

    def upsert_root(self, root: SourceRoot) -> SourceRoot:
        with self._tx(immediate=True) as db:
            db.execute(
                """
                INSERT INTO source_roots (root_id, provider_id, display_name, location)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(root_id) DO UPDATE SET
                    provider_id=excluded.provider_id,
                    display_name=excluded.display_name,
                    location=excluded.location
                """,
                (root.rootId, root.providerId, root.displayName, root.location),
            )
        return root

    def get_root(self, root_id: str) -> SourceRoot | None:
        with self._tx() as db:
            row = db.execute('SELECT * FROM source_roots WHERE root_id=?', (root_id,)).fetchone()
        return _row_to_root(row) if row else None

    def create_grant(self, grant: SourceGrant) -> SourceGrant:
        with self._tx(immediate=True) as db:
            db.execute(
                """
                INSERT INTO source_grants (
                    grant_id, project_id, project_instance, root_id, scope_kind,
                    allowed_paths_json, created_at, revoked_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(grant_id) DO UPDATE SET
                    project_id=excluded.project_id,
                    project_instance=excluded.project_instance,
                    root_id=excluded.root_id,
                    scope_kind=excluded.scope_kind,
                    allowed_paths_json=excluded.allowed_paths_json,
                    revoked_at=excluded.revoked_at,
                    expires_at=excluded.expires_at
                """,
                (
                    grant.grantId,
                    str(grant.projectId),
                    grant.projectInstance,
                    grant.rootId,
                    grant.scopeKind,
                    json.dumps(list(grant.allowedPaths), ensure_ascii=False),
                    grant.createdAt.isoformat(),
                    grant.revokedAt.isoformat() if grant.revokedAt else None,
                    grant.expiresAt.isoformat() if grant.expiresAt else None,
                ),
            )
        return grant

    def get_grant(self, grant_id: str, *, project_instance: str | None = None) -> SourceGrant | None:
        with self._tx() as db:
            if project_instance is None:
                row = db.execute('SELECT * FROM source_grants WHERE grant_id=?', (grant_id,)).fetchone()
            else:
                row = db.execute(
                    'SELECT * FROM source_grants WHERE grant_id=? AND project_instance=?',
                    (grant_id, project_instance),
                ).fetchone()
        return _row_to_grant(row) if row else None

    def list_grants(self, project_id: UUID, *, project_instance: str | None = None) -> tuple[SourceGrant, ...]:
        with self._tx() as db:
            if project_instance is None:
                rows = db.execute(
                    'SELECT * FROM source_grants WHERE project_id=? ORDER BY created_at',
                    (str(project_id),),
                ).fetchall()
            else:
                rows = db.execute(
                    'SELECT * FROM source_grants WHERE project_id=? AND project_instance=? ORDER BY created_at',
                    (str(project_id), project_instance),
                ).fetchall()
        return tuple(_row_to_grant(row) for row in rows)

    def revoke_grant(self, project_id: UUID, grant_id: str, *, project_instance: str) -> SourceGrant | None:
        now = _now_iso()
        with self._tx(immediate=True) as db:
            cur = db.execute(
                'UPDATE source_grants SET revoked_at=COALESCE(revoked_at, ?) WHERE grant_id=? AND project_id=? AND project_instance=?',
                (now, grant_id, str(project_id), project_instance),
            )
            if cur.rowcount == 0:
                return None
            row = db.execute(
                'SELECT * FROM source_grants WHERE grant_id=? AND project_id=? AND project_instance=?',
                (grant_id, str(project_id), project_instance),
            ).fetchone()
        return _row_to_grant(row) if row else None

    def get_binding(
        self,
        project_id: UUID,
        asset_id: UUID,
        *,
        project_instance: str,
        include_deleted: bool = False,
    ) -> AssetBinding | None:
        clause = '' if include_deleted else ' AND deleted_at IS NULL'
        with self._tx() as db:
            row = db.execute(
                f'SELECT * FROM asset_bindings WHERE project_id=? AND project_instance=? AND asset_id=?{clause}',
                (str(project_id), project_instance, str(asset_id)),
            ).fetchone()
        return _row_to_binding(row) if row else None

    def upsert_binding(
        self,
        binding: AssetBinding,
        *,
        expected_version: int | None = None,
        create_only: bool = False,
        require_active_grant: bool = False,
    ) -> AssetBinding:
        pid, inst, aid = str(binding.projectId), binding.projectInstance, str(binding.assetId)
        ver_json = binding.verification.model_dump_json() if binding.verification else None
        del_iso = binding.deletedAt.isoformat() if binding.deletedAt else None
        now_iso = _now_iso()
        with self._tx(immediate=True) as db:
            if require_active_grant:
                self._require_active_grant(db, binding.projectId, inst, binding.grantId, binding.rootId, binding.relativePath, now_iso)
            existing = db.execute(
                'SELECT binding_version FROM asset_bindings WHERE project_id=? AND project_instance=? AND asset_id=?',
                (pid, inst, aid),
            ).fetchone()
            if existing is None:
                if expected_version is not None:
                    raise ProjectError('素材绑定版本已变化，请刷新后重试。', 409, code='revision_conflict')
                try:
                    db.execute(
                        """
                        INSERT INTO asset_bindings (
                            project_id, project_instance, asset_id, root_id, relative_path, grant_id,
                            binding_version, verification_json, deleted_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (pid, inst, aid, binding.rootId, binding.relativePath, binding.grantId, binding.bindingVersion, ver_json, del_iso),
                    )
                except sqlite3.IntegrityError:
                    raise ProjectError('素材绑定版本已变化，请刷新后重试。', 409, code='revision_conflict') from None
                return binding

            current_version = int(existing['binding_version'])
            if create_only or (expected_version is not None and current_version != expected_version):
                raise ProjectError('素材绑定版本已变化，请刷新后重试。', 409, code='revision_conflict')
            next_version = current_version + 1
            cur = db.execute(
                """
                UPDATE asset_bindings SET
                    root_id=?, relative_path=?, grant_id=?, binding_version=?, verification_json=?, deleted_at=?
                WHERE project_id=? AND project_instance=? AND asset_id=? AND binding_version=?
                """,
                (binding.rootId, binding.relativePath, binding.grantId, next_version, ver_json, del_iso, pid, inst, aid, current_version),
            )
            if cur.rowcount == 0:
                raise ProjectError('素材绑定版本已变化，请刷新后重试。', 409, code='revision_conflict')
            return binding.model_copy(update={'bindingVersion': next_version})

    def update_verification(
        self,
        project_id: UUID,
        asset_id: UUID,
        verification: VerificationRecord,
        *,
        project_instance: str,
        expected_version: int | None = None,
        require_active_grant: bool = False,
    ) -> AssetBinding | None:
        pid, aid = str(project_id), str(asset_id)
        ver_json = verification.model_dump_json()
        now_iso = _now_iso()
        with self._tx(immediate=True) as db:
            row = db.execute(
                'SELECT * FROM asset_bindings WHERE project_id=? AND project_instance=? AND asset_id=? AND deleted_at IS NULL',
                (pid, project_instance, aid),
            ).fetchone()
            if row is None:
                return None
            binding = _row_to_binding(row)
            if expected_version is not None and binding.bindingVersion != expected_version:
                raise ProjectError('素材绑定版本已变化，请刷新后重试。', 409, code='revision_conflict')
            if require_active_grant:
                self._require_active_grant(db, binding.projectId, project_instance, binding.grantId, binding.rootId, binding.relativePath, now_iso)
            cur = db.execute(
                'UPDATE asset_bindings SET verification_json=? WHERE project_id=? AND project_instance=? AND asset_id=? AND binding_version=? AND deleted_at IS NULL',
                (ver_json, pid, project_instance, aid, binding.bindingVersion),
            )
            if cur.rowcount == 0:
                raise ProjectError('素材绑定版本已变化，请刷新后重试。', 409, code='revision_conflict')
            return binding.model_copy(update={'verification': verification})

    def soft_delete_binding(
        self,
        project_id: UUID,
        asset_id: UUID,
        *,
        project_instance: str,
        expected_version: int | None = None,
    ) -> AssetBinding | None:
        now_iso = _now_iso()
        pid, aid = str(project_id), str(asset_id)
        with self._tx(immediate=True) as db:
            row = db.execute(
                'SELECT * FROM asset_bindings WHERE project_id=? AND project_instance=? AND asset_id=?',
                (pid, project_instance, aid),
            ).fetchone()
            if row is None:
                return None
            binding = _row_to_binding(row)
            if binding.deletedAt is not None:
                return binding
            if expected_version is not None and binding.bindingVersion != expected_version:
                raise ProjectError('素材绑定版本已变化，请刷新后重试。', 409, code='revision_conflict')
            next_version = binding.bindingVersion + 1
            cur = db.execute(
                'UPDATE asset_bindings SET deleted_at=?, binding_version=? WHERE project_id=? AND project_instance=? AND asset_id=? AND binding_version=?',
                (now_iso, next_version, pid, project_instance, aid, binding.bindingVersion),
            )
            if cur.rowcount == 0:
                raise ProjectError('素材绑定版本已变化，请刷新后重试。', 409, code='revision_conflict')
            return binding.model_copy(update={'deletedAt': datetime.fromisoformat(now_iso), 'bindingVersion': next_version})

    def purge_deleted_bindings(self, project_id: UUID, active_asset_ids: set[UUID], *, project_instance: str) -> int:
        keep = {str(aid) for aid in active_asset_ids}
        with self._tx(immediate=True) as db:
            rows = db.execute(
                'SELECT asset_id FROM asset_bindings WHERE project_id=? AND project_instance=? AND deleted_at IS NOT NULL',
                (str(project_id), project_instance),
            ).fetchall()
            to_delete = [row['asset_id'] for row in rows if row['asset_id'] not in keep]
            for aid in to_delete:
                db.execute(
                    'DELETE FROM asset_bindings WHERE project_id=? AND project_instance=? AND asset_id=? AND deleted_at IS NOT NULL',
                    (str(project_id), project_instance, aid),
                )
        return len(to_delete)

    def save_import(self, record: LinkedImportRecord) -> LinkedImportRecord:
        with self._tx(immediate=True) as db:
            db.execute(
                """
                INSERT INTO linked_imports (
                    import_id, operation_id, project_id, project_instance, grant_id, root_id, relative_path,
                    original_name, expected_kind, status, asset_id, fingerprint, size, bytes_hashed, attempt_generation,
                    error_code, initial_change_token, initial_token_strength, sample_hash, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(import_id) DO UPDATE SET
                    grant_id=excluded.grant_id,
                    root_id=excluded.root_id,
                    relative_path=excluded.relative_path,
                    original_name=excluded.original_name,
                    expected_kind=excluded.expected_kind,
                    status=excluded.status,
                    asset_id=excluded.asset_id,
                    fingerprint=excluded.fingerprint,
                    size=excluded.size,
                    bytes_hashed=excluded.bytes_hashed,
                    attempt_generation=excluded.attempt_generation,
                    error_code=excluded.error_code,
                    initial_change_token=excluded.initial_change_token,
                    initial_token_strength=excluded.initial_token_strength,
                    sample_hash=excluded.sample_hash,
                    metadata_json=excluded.metadata_json,
                    updated_at=excluded.updated_at
                """,
                (
                    str(record.importId),
                    str(record.operationId),
                    str(record.projectId),
                    record.projectInstance,
                    record.grantId,
                    record.rootId,
                    record.relativePath,
                    record.originalName,
                    record.expectedKind,
                    record.status,
                    str(record.assetId) if record.assetId else None,
                    record.fingerprint,
                    record.size,
                    record.bytesHashed,
                    record.attemptGeneration,
                    record.errorCode,
                    record.initialChangeToken,
                    record.initialTokenStrength,
                    record.sampleHash,
                    record.metadataJson,
                    record.createdAt.isoformat(),
                    record.updatedAt.isoformat(),
                ),
            )
        return record

    def transition_import_status(
        self,
        project_id: UUID,
        import_id: UUID,
        *,
        project_instance: str,
        expected_statuses: tuple[str, ...],
        new_status: str,
        expected_generation: int | None = None,
        error_code: str | None = None,
        asset_id: UUID | None = None,
        fingerprint: str | None = None,
        size: int | None = None,
        bytes_hashed: int | None = None,
    ) -> LinkedImportRecord | None:
        if not expected_statuses:
            return None
        placeholders = ','.join('?' for _ in expected_statuses)
        now = _now_iso()
        with self._tx(immediate=True) as db:
            gen_clause = ' AND attempt_generation=?' if expected_generation is not None else ''
            params: list[object] = [
                new_status,
                error_code,
                str(asset_id) if asset_id is not None else None,
                fingerprint,
                size,
                bytes_hashed,
                now,
                str(project_id),
                project_instance,
                str(import_id),
                *expected_statuses,
            ]
            if expected_generation is not None:
                params.append(expected_generation)
            cur = db.execute(
                f"""
                UPDATE linked_imports SET
                    status=?,
                    error_code=?,
                    asset_id=COALESCE(?, asset_id),
                    fingerprint=COALESCE(?, fingerprint),
                    size=COALESCE(?, size),
                    bytes_hashed=COALESCE(?, bytes_hashed),
                    updated_at=?
                WHERE project_id=? AND project_instance=? AND import_id=? AND status IN ({placeholders}){gen_clause}
                """,
                params,
            )
            if cur.rowcount == 0:
                return None
            row = db.execute(
                'SELECT * FROM linked_imports WHERE project_id=? AND project_instance=? AND import_id=?',
                (str(project_id), project_instance, str(import_id)),
            ).fetchone()
        return _row_to_import(row) if row else None

    def get_import(self, project_id: UUID, import_id: UUID, *, project_instance: str | None = None) -> LinkedImportRecord | None:
        with self._tx() as db:
            if project_instance is None:
                row = db.execute(
                    'SELECT * FROM linked_imports WHERE project_id=? AND import_id=?',
                    (str(project_id), str(import_id)),
                ).fetchone()
            else:
                row = db.execute(
                    'SELECT * FROM linked_imports WHERE project_id=? AND project_instance=? AND import_id=?',
                    (str(project_id), project_instance, str(import_id)),
                ).fetchone()
        return _row_to_import(row) if row else None

    def list_imports(
        self,
        project_id: UUID | None = None,
        *,
        project_instance: str | None = None,
        statuses: tuple[str, ...] | None = None,
    ) -> tuple[LinkedImportRecord, ...]:
        clauses: list[str] = []
        params: list[object] = []
        if project_id is not None:
            clauses.append('project_id=?')
            params.append(str(project_id))
        if project_instance is not None:
            clauses.append('project_instance=?')
            params.append(project_instance)
        if statuses:
            placeholders = ','.join('?' for _ in statuses)
            clauses.append(f'status IN ({placeholders})')
            params.extend(statuses)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ''
        with self._tx() as db:
            rows = db.execute(
                f'SELECT * FROM linked_imports{where} ORDER BY created_at',
                params,
            ).fetchall()
        return tuple(_row_to_import(row) for row in rows)

    def prepare_operation(self, operation: PendingOperation) -> PendingOperation:
        with self._tx(immediate=True) as db:
            db.execute(
                """
                INSERT INTO pending_operations (
                    operation_id, project_id, project_instance, kind, asset_id,
                    expected_binding_version, payload_json, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, project_instance, operation_id) DO UPDATE SET
                    kind=excluded.kind,
                    asset_id=excluded.asset_id,
                    expected_binding_version=excluded.expected_binding_version,
                    payload_json=excluded.payload_json,
                    status=excluded.status
                """,
                (
                    str(operation.operationId),
                    str(operation.projectId),
                    operation.projectInstance,
                    operation.kind,
                    str(operation.assetId),
                    operation.expectedBindingVersion,
                    operation.payloadJson,
                    operation.status,
                ),
            )
        return operation

    def get_operation(self, operation_id: UUID, *, project_id: UUID | None = None, project_instance: str | None = None) -> PendingOperation | None:
        clauses = ['operation_id=?']
        params: list[object] = [str(operation_id)]
        if project_id is not None:
            clauses.append('project_id=?')
            params.append(str(project_id))
        if project_instance is not None:
            clauses.append('project_instance=?')
            params.append(project_instance)
        with self._tx() as db:
            row = db.execute(
                f"SELECT * FROM pending_operations WHERE {' AND '.join(clauses)}",
                params,
            ).fetchone()
        return _row_to_operation(row) if row else None

    def list_pending_operations(self, project_id: UUID | None = None, *, project_instance: str | None = None) -> tuple[PendingOperation, ...]:
        clauses = ["status='prepared'"]
        params: list[object] = []
        if project_id is not None:
            clauses.append('project_id=?')
            params.append(str(project_id))
        if project_instance is not None:
            clauses.append('project_instance=?')
            params.append(project_instance)
        with self._tx() as db:
            rows = db.execute(
                f"SELECT * FROM pending_operations WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()
        return tuple(_row_to_operation(row) for row in rows)

    def finish_operation(
        self,
        operation_id: UUID,
        status: Literal['completed', 'discarded'],
        *,
        project_id: UUID | None = None,
    ) -> PendingOperation | None:
        with self._tx(immediate=True) as db:
            if project_id is None:
                db.execute(
                    'UPDATE pending_operations SET status=? WHERE operation_id=?',
                    (status, str(operation_id)),
                )
                row = db.execute('SELECT * FROM pending_operations WHERE operation_id=?', (str(operation_id),)).fetchone()
            else:
                db.execute(
                    'UPDATE pending_operations SET status=? WHERE project_id=? AND operation_id=?',
                    (status, str(project_id), str(operation_id)),
                )
                row = db.execute(
                    'SELECT * FROM pending_operations WHERE project_id=? AND operation_id=?',
                    (str(project_id), str(operation_id)),
                ).fetchone()
        return _row_to_operation(row) if row else None

    def begin_request(
        self,
        project_id: UUID,
        project_instance: str,
        operation_id: UUID,
        kind: str,
        request_digest: str,
        request_json: str,
    ) -> tuple[Literal['claimed', 'replayed', 'inflight'], str | None]:
        now = _now_iso()
        pid, oid = str(project_id), str(operation_id)
        with self._tx(immediate=True) as db:
            row = db.execute(
                'SELECT * FROM operation_requests WHERE project_id=? AND project_instance=? AND operation_id=?',
                (pid, project_instance, oid),
            ).fetchone()
            if row is not None:
                if row['request_digest'] != request_digest or row['kind'] != kind:
                    raise ProjectError('同一操作标识不能用于不同参数的请求。', 409, code='idempotency_conflict')
                if row['receipt_json'] is not None:
                    return 'replayed', row['receipt_json']
                return 'inflight', None
            db.execute(
                """
                INSERT INTO operation_requests (
                    project_id, project_instance, operation_id, kind, request_digest,
                    request_json, receipt_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (pid, project_instance, oid, kind, request_digest, request_json, now, now),
            )
            return 'claimed', None

    def complete_request(
        self,
        project_id: UUID,
        project_instance: str,
        operation_id: UUID,
        receipt_json: str,
        *,
        expected_digest: str | None = None,
    ) -> None:
        now = _now_iso()
        with self._tx(immediate=True) as db:
            if expected_digest is None:
                db.execute(
                    'UPDATE operation_requests SET receipt_json=?, updated_at=? WHERE project_id=? AND project_instance=? AND operation_id=?',
                    (receipt_json, now, str(project_id), project_instance, str(operation_id)),
                )
            else:
                db.execute(
                    'UPDATE operation_requests SET receipt_json=?, updated_at=? WHERE project_id=? AND project_instance=? AND operation_id=? AND request_digest=?',
                    (receipt_json, now, str(project_id), project_instance, str(operation_id), expected_digest),
                )

    def abort_request(self, project_id: UUID, project_instance: str, operation_id: UUID) -> None:
        with self._tx(immediate=True) as db:
            db.execute(
                'DELETE FROM operation_requests WHERE project_id=? AND project_instance=? AND operation_id=? AND receipt_json IS NULL',
                (str(project_id), project_instance, str(operation_id)),
            )

    def list_incomplete_requests(self, project_id: UUID | None = None, *, project_instance: str | None = None) -> tuple[dict, ...]:
        clauses = ['receipt_json IS NULL']
        params: list[object] = []
        if project_id is not None:
            clauses.append('project_id=?')
            params.append(str(project_id))
        if project_instance is not None:
            clauses.append('project_instance=?')
            params.append(project_instance)
        with self._tx() as db:
            rows = db.execute(
                f"SELECT * FROM operation_requests WHERE {' AND '.join(clauses)} ORDER BY created_at",
                params,
            ).fetchall()
        return tuple(
            {
                'projectId': UUID(row['project_id']),
                'projectInstance': row['project_instance'],
                'operationId': UUID(row['operation_id']),
                'kind': row['kind'],
                'requestDigest': row['request_digest'],
                'requestJson': row['request_json'],
            }
            for row in rows
        )
