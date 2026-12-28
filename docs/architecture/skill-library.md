# Skill library contract

[中文](skill-library.zh-CN.md)

The global skill library stores reusable skills independently of any one project. It extends the global asset, subject and voice libraries with three discovery/import layers, immutable user versions, read-only preview and export, idempotent management operations and a dedicated application-level store.

The service lives in `packages/core/src/opendirector/application/library/skill_library.py`, the domain contracts in `packages/core/src/opendirector/domain/creation/library_skills.py`, the storage adapter in `packages/core/src/opendirector/infrastructure/skill_library_store.py`, and the HTTP router in `apps/api/src/opendirector_api/skills.py`. Application code reaches storage through the `skill_library` port declared in `ports/gateway.py`; it does not import infrastructure modules. The generated contract artifacts are `apps/web/src/contracts/creation.schema.json` and `apps/web/src/contracts/generated.ts`.

## Sources and precedence

| Source | Location | Editing |
| --- | --- | --- |
| `builtin` | Bundled skills under `packages/agent/skills/` (or the installed bundled resource path) | Read-only |
| `user` | Entries in the application-level skill library store | Import, update, copy, export, delete |
| `project` | Project overlay from `<project>/.opendirector/skills/` (`layer=project`) and `<repository>/.opendirector/skills/` (`layer=workspace`) | Read-only discovery |

Effective precedence is `project > workspace > user > builtin`. When multiple layers contain the same canonical name, only the highest-priority entry enters the effective list; lower entries are not repeated there and are reported through `shadowedSources` and `shadowedLayers`. The API exposes `source=project` for both read-only project layers, with `layer` distinguishing them. Discovery is pure Python and does not require `opencode`, `pi`, a CLI binary or a subprocess.

The API list query `source=all` returns `builtin` and `user` entries without a project context; when `projectId` is supplied it also includes the project and workspace layers. `source=project` requires `projectId` and rejects the request without it; an unknown `projectId` still returns the workspace layer without project-specific entries. Read-only identifiers are stable UUIDv5 values derived from the layer, project identity and canonical name; user identifiers are stored UUIDv4 values.

## Read-only layers and user document limits

Read-only `builtin` and `project`/`workspace` entries retain their complete resource trees, including `.py` scripts, `.yaml` files and large JSON files. Import limits below apply only to portable single-text and ZIP user documents. Listing scans source paths and stats, parses only `SKILL.md` metadata to discover, deduplicate, search, sort, paginate and check names, and never reads skill-library blob storage. Document fingerprints and summaries are materialized only for the returned page or the requested read-only entry using the same normalization as detail, so list summaries agree with detail and export fingerprints. A bounded LRU cache (256 entries) stores metadata and materialized fingerprints keyed by source file signatures; it retains no resource bodies, and source changes invalidate both cached entries and list cursors. Lookups by ID, built-in name checks and shadow inspection likewise scan metadata without loading unrelated resource trees. Each read-only root scan captures a complete tree snapshot (relative paths, device/inode/mode, size, mtime_ns, ctime_ns and directory entries) and rechecks the complete root tree after reading all skill metadata; any skill directory or file that appeared, disappeared, changed or was renamed during the scan restarts the entire root scan from scratch within a bounded retry budget, never returning a partial or mixed view. Metadata reads, page fingerprint computation and full materialization validate the bound snapshot after reading; full materialization also validates before reading and rechecks the name-derived identity and parsed metadata. When a read-only source changes during an operation, the service retries from a fresh snapshot within the same bounded budget: list rescans, rebuilds its view and rechecks the cursor (so an existing cursor fails with `skill_cursor_stale` once the view changes), preview matches come from the root-validated snapshot, and detail/export/copy re-resolve the requested ID so a renamed skill's old ID returns `skill_not_found` instead of new content. Persistent changes return the controlled `skill_source_stale` error instead of committing a mixed document/resource snapshot.

A read-only entry can be inspected even when it contains resources that user imports would reject. Copying or exporting a read-only tree verifies that the entire normalized document and every resource can be represented under the user-document rules. If any resource cannot be represented, the operation fails with the controlled `skill_export_unsupported` error instead of silently dropping files. A resource path longer than the contract's 512-character limit is rejected the same way for read-only detail, copy and export; the effective list remains available.

## User document parsing and validation

Portable input is either one UTF-8 text document (`SKILL.md` content with YAML frontmatter and body) or a ZIP archive containing one root `SKILL.md`, optionally below a single nested root directory, plus relative resources.

| Rule | Limit / behavior |
| --- | --- |
| Raw input | At most 2 MiB for single text or ZIP |
| ZIP entries | At most 64 entries including directories |
| Resources | At most 32 resources besides `SKILL.md` |
| Entry and single text | Normalized `SKILL.md` at most 64 KiB |
| Resource size | Each normalized resource at most 64 KiB; resource paths at most 512 characters |
| Normalized total | `SKILL.md` plus resources at most 256 KiB |
| Resource extensions | Lowercase or uppercase suffix in `.md`, `.txt`, `.json`, `.csv` only |
| Text normalization | UTF-8 with optional BOM; CRLF and CR normalized to LF |
| Paths | Relative POSIX paths only; reject empty/absolute/drive/backslash/NUL/control/traversal/out-of-root paths, symlinks, special entries and duplicate or case-insensitive/NFC-conflicting paths |
| YAML metadata | Parse as data; reject missing `name`/`description`/body, duplicate keys, non-string keys, aliases, anchors, explicit tags, non-finite numbers, nesting deeper than 16, more than 2048 syntax nodes, more than 128 object fields per level or more than 256 array items per level |
| Name identity | Canonical name is `NFC(name.strip())`; uniqueness key is `NFC(name.strip()).casefold()` |
| Metadata | `requiredTools` is preserved as metadata only and never grants capability authorization; extra frontmatter fields are preserved |
| Fingerprint | Deterministic SHA-256 over sorted normalized file paths and their content digests (`sha256:<hex>`) |

Corrupt or unsupported ZIP streams (including damaged deflate data, truncated archives, unsupported compression and unsupported ZIP versions) produce `skill_format_invalid`. Single-text and ZIP resource paths over 512 characters produce `skill_format_invalid`. Errors never echo uploaded document content.

Preview (`POST /api/library/skills/preview`) performs the same parsing without writing the store, index, blobs or operation receipts. It returns normalized metadata, normalized document, resource manifest, document fingerprint, same-name matches across layers (marking the effective winner) and optional target information for an existing user skill.

## Independent storage

The skill library uses its own application-level store at `<state_dir>/skill-library/` (normally `<repository>/.opendirector/skill-library/`):

```text
<state_dir>/skill-library/
  index.json
  blobs/<sha256>
  skill-library.lock
```

It never writes into `library/blobs/`. The existing asset library garbage collection only scans its own index-referenced library blobs, so asset trash/purge and skill deletion cannot remove each other's content. Blobs are content-addressed by SHA-256; every blob read verifies the actual bytes against the requested SHA-256 and rejects missing (`skill_blob_missing`) or corrupt (`skill_blob_corrupt`) content.

`index.json` is the single atomic commit document containing all user entries, immutable version manifests and durable operation receipts. Writes use a temporary file, `fsync` and atomic replace, with a cross-thread and cross-process lock around read-check-write transactions. Once `index.json` has been replaced, a later directory `fsync` failure keeps the committed index and its new blobs consistent instead of deleting referenced blobs; a failure before replacement cleans up only newly created unreferenced blobs.

An existing `index.json` is parsed strictly before use. The root must contain exactly `version`, `revision`, `entries` and `operations`, with `version` as strict integer `1` and `revision` as strict positive integer. Every persisted entry, version, metadata, resource, operation receipt and nested summary field must exist with the expected type and value constraints; missing fields, unknown fields, boolean/float versions, invalid operation responses and unsupported formats are rejected with `skill_storage_corrupt` without overwriting the original bytes. A missing index file still represents an empty new store.

## Versions, naming and deletion

Each user skill has immutable versions numbered sequentially from 1. Importing a new name creates version 1. Updating requires `skillId` and `expectedVersion` matching the current latest version, appends a new version and retains every older version's document, resources, fingerprint and metadata. Older versions remain readable and exportable by explicit `?version=`.

Updates cannot rename a skill (`skill_name_changed`); a different name must be imported as a new skill. A new import cannot silently overwrite an active same-name user skill (`skill_name_conflict`) and cannot reuse a name already occupied by a built-in skill (`skill_builtin_name_conflict`). Stale updates or deletes fail with `skill_version_conflict`. Built-in and project entries reject update/delete with `skill_read_only`.

Deletion removes the entry from the active directory and marks its identity deleted without removing its versions or blobs. Reading a deleted skill without a version returns `skill_not_found`; a fixed version remains readable/exportable for existing execution records, but the deleted identity cannot be updated or used to accept new work. The same name may then be imported as a new identity with a new ID.

## Idempotency and concurrency

Every mutation carries a client `operationId`. A successful write stores its full response receipt in the same atomic index commit as the entry/version change. Replaying the same `operationId` with the same request returns the original receipt even after later updates, copies or deletion, and even after restart. Reusing the same `operationId` with different request input fails with `skill_operation_conflict`. Failed validation or rejected writes do not consume the operation ID.

Transactions publish and fsync `index.json` only when they actually changed the index; replaying an existing receipt or rejecting a request does not write or fsync storage. Concurrent same-name imports use a file lock and in-process lock around the transaction; exactly one active entry can be created for a name. Concurrent identical `operationId` requests replay one committed receipt, and concurrent distinct requests conflict without lost updates.

## HTTP API

All routes inherit the local/loopback host check, cross-origin rejection, `X-OpenDirector-Request: 1` requirement, CSRF convention and bilingual error presentation of `/api/*`. Every skill route and skill error response sets `Cache-Control: no-store`.

| Method and path | Contract |
| --- | --- |
| `GET /api/library/skills` | Query `source=all\|builtin\|user\|project`, `search`, `projectId?`, `limit` (1–200, default 50), `cursor?`. Returns effective items ordered by `name.casefold()` then ID and an opaque `nextCursor`. Cursors embed a view fingerprint over entry identity, version or read-only source signature, shadowing and query; any catalog or read-only source change invalidates the cursor with `skill_cursor_stale` |
| `GET /api/library/skills/{skill_id}?version=` | Returns metadata, normalized document, resource contents, fingerprint, version list and shadowing metadata. Optional `projectId` assists project-layer lookup |
| `POST /api/library/skills/preview` | Read-only preflight. JSON body fields `content`, `encoding=utf8\|base64`, `format=auto\|text\|zip`, optional `projectId`/`skillId`; a raw document body with query parameters is also accepted |
| `POST /api/library/skills/import` | Create or explicit update. JSON fields include `operationId`, document fields, optional `skillId` and `expectedVersion`; raw document body with query `operationId`, `skillId`, `expectedVersion`, `format` is also accepted |
| `POST /api/library/skills/{skill_id}/copy` | Copy an active skill into a new user item under a new `name`; requires `operationId`. JSON or query parameters are accepted |
| `DELETE /api/library/skills/{skill_id}` | Delete an active user entry; requires `operationId` and `expectedVersion` via JSON body or query |
| `GET /api/library/skills/{skill_id}/export?version=` | Returns `application/zip` with root `SKILL.md` and relative resources, plus an attachment filename containing `<skill name>.zip` (RFC 5987 encoded when non-ASCII). The archive injects no host ID, source, internal version or local path, and re-importing it produces the same normalized document fingerprint |

Request bodies are bounded before JSON decoding or document parsing. Oversized `Content-Length` or streamed raw document bodies are rejected with `skill_too_large` (413) as soon as the 2 MiB raw limit is exceeded; JSON envelope bodies are bounded at 3 MiB before JSON parsing. Deeply nested JSON that triggers recursion limits returns `invalid_input` (422), not an internal error.

### Error codes

Stable lowercase snake_case codes are returned with Chinese and English (`ENGLISH_BY_CODE`) messages. Principal codes include:

| Code | Meaning |
| --- | --- |
| `skill_not_found` | No active skill or requested identity exists |
| `skill_version_not_found` | The fixed version does not exist |
| `skill_version_conflict` | Optimistic `expectedVersion` does not match the latest version |
| `skill_name_conflict` | Another active user skill uses the canonical name |
| `skill_name_changed` | An update tried to change the canonical name |
| `skill_builtin_name_conflict` | A built-in skill already uses the name |
| `skill_read_only` | Update/delete was attempted on a built-in or project skill |
| `skill_format_invalid` | Invalid text, YAML, ZIP, path or container structure |
| `skill_too_large` | Input, request body, entry count, resource count or normalized size exceeds limits |
| `skill_cursor_stale` | Cursor is malformed or the list view changed |
| `skill_source_stale` | Read-only skill source files changed throughout a bounded snapshot retry |
| `skill_operation_conflict` | `operationId` was reused with different request input |
| `skill_storage_corrupt` | Existing index is damaged, incomplete or an unknown format; original bytes are retained |
| `skill_blob_missing` / `skill_blob_corrupt` | Stored blob is missing or fails SHA-256 verification |
| `skill_export_unsupported` | Read-only resource tree/path cannot be represented as a portable user skill without dropping content |
| `skill_project_required` | Project layer query omitted `projectId` |
