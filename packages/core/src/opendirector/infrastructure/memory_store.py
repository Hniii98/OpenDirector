from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import tempfile
from uuid import UUID

from filelock import FileLock
from pydantic import ValidationError

from opendirector.domain.memory import (
    MEDIA_CARD_ROLES,
    MEMORY_SECTION_NAMES,
    RENDERER_VERSION,
    JournalEntry,
    MemoryJournalEntry,
    MemoryObservationEntry,
    MemoryRecord,
    MemoryState,
)
from opendirector.domain.projects import ProjectError
from opendirector.infrastructure.creation_records import durable_json
from opendirector.infrastructure.directories import directory, sync_directory
from opendirector.infrastructure.local_projects import append_jsonl, child, write_jsonl


JOURNAL_MAX_ENTRIES = 200
JOURNAL_MAX_BYTES = 512 * 1024
EVENTS_MAX_BYTES = 1024 * 1024
EVENTS_KEEP_ENTRIES = 500
CONTEXT_INDEX_VERSION = 4
CONTEXT_INDEX_MAX_BYTES = 256 * 1024


class MemoryCorrupt(Exception):
    pass


def _internal_child(directory: Path, name: str) -> Path:
    target = directory / name
    if target.is_symlink():
        raise ProjectError('项目内部文件不能是符号链接。', 409)
    return target


def _jsonl_lines(raw: str) -> list[str]:
    return raw.split('\n')


class MemoryStore:
    def __init__(self, root: Path):
        self.root = Path(os.path.abspath(root))
        self.directory = child(self.root, 'memory')
        self.journal_directory = _internal_child(self.directory, 'journal')
        self.records_path = _internal_child(self.directory, 'records.jsonl')
        self.state_path = _internal_child(self.directory, 'state.json')
        self.events_path = _internal_child(self.directory, 'events.jsonl')
        self.context_index_path = self.directory / 'context-index.json'
        self.lock_path = _internal_child(self.directory, '.lock')
        self._lock: FileLock | None = None
        self._cache: tuple[tuple[int, int], list[MemoryRecord], bool] | None = None

    @property
    def lock(self) -> FileLock:
        lock = self._lock
        if lock is None:
            lock = FileLock(self.lock_path, timeout=15)
            self._lock = lock
        return lock

    def exists(self) -> bool:
        try:
            info = os.lstat(self.directory)
        except OSError:
            return False
        return stat.S_ISDIR(info.st_mode)

    def ensure(self) -> None:
        directory(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        directory(self.directory)
        directory(self.journal_directory)
        self.journal_directory.mkdir(exist_ok=True)
        directory(self.journal_directory)

    def journal_path(self, conversation_id: UUID | str) -> Path:
        return child(self.journal_directory, f'{UUID(str(conversation_id))}.jsonl')

    @staticmethod
    def _parse_records(raw: str) -> tuple[list[MemoryRecord], bool]:
        lines = _jsonl_lines(raw)
        nonempty = [index for index, line in enumerate(lines) if line.strip()]
        last = nonempty[-1] if nonempty else None
        versions: list[MemoryRecord] = []
        corrupt_tail = False
        for index, line in enumerate(lines):
            if not line.strip():
                continue
            tail = index == last
            try:
                value = json.loads(line)
            except json.JSONDecodeError as error:
                if tail:
                    corrupt_tail = True
                    break
                raise MemoryCorrupt('records.jsonl contains an unreadable line') from error
            if not isinstance(value, dict) or value.get('v') != 1:
                raise MemoryCorrupt('records.jsonl uses an unknown schema')
            try:
                versions.append(MemoryRecord.model_validate(value))
            except ValidationError as error:
                if tail:
                    corrupt_tail = True
                    break
                raise MemoryCorrupt('records.jsonl contains an invalid record') from error
        return versions, corrupt_tail

    def read_versions(self) -> tuple[list[MemoryRecord], bool]:
        if not self.exists():
            return [], False
        if self.records_path.is_symlink():
            raise ProjectError('不能读取符号链接记忆文件。', 409)
        try:
            info = self.records_path.stat()
        except FileNotFoundError:
            return [], False
        if not stat.S_ISREG(info.st_mode):
            raise ProjectError('记忆文件必须是常规文件。', 409)
        signature = (info.st_size, info.st_mtime_ns)
        if self._cache is not None and self._cache[0] == signature:
            return list(self._cache[1]), self._cache[2]
        try:
            raw = self.records_path.read_text(encoding='utf-8')
        except FileNotFoundError:
            return [], False
        versions, corrupt_tail = self._parse_records(raw)
        self._cache = (signature, versions, corrupt_tail)
        return list(versions), corrupt_tail

    @staticmethod
    def _context_checksum(value: dict) -> str:
        body = {key: item for key, item in value.items() if key != 'checksum'}
        encoded = json.dumps(
            body, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
        ).encode('utf-8')
        return sha256(encoded).hexdigest()

    def read_context_index(self) -> dict | None:
        if not self.exists():
            return None
        try:
            records_info = os.lstat(self.records_path)
        except OSError:
            return None
        if not stat.S_ISREG(records_info.st_mode):
            return None
        cache_path = self.context_index_path
        try:
            cache_info = cache_path.lstat()
        except OSError:
            return None
        if not stat.S_ISREG(cache_info.st_mode) or cache_info.st_size > CONTEXT_INDEX_MAX_BYTES:
            return None
        try:
            descriptor = os.open(cache_path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        except OSError:
            return None
        try:
            opened_info = os.fstat(descriptor)
            if (
                (opened_info.st_dev, opened_info.st_ino) != (cache_info.st_dev, cache_info.st_ino)
                or not stat.S_ISREG(opened_info.st_mode)
                or opened_info.st_size > CONTEXT_INDEX_MAX_BYTES
            ):
                return None
            with os.fdopen(descriptor, 'rb') as stream:
                descriptor = -1
                raw = stream.read(CONTEXT_INDEX_MAX_BYTES + 1)
        except OSError:
            return None
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        if len(raw) > CONTEXT_INDEX_MAX_BYTES:
            return None
        try:
            value = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None
        if (
            not isinstance(value, dict)
            or set(value) != {
                'v', 'signature', 'checksum', 'seq', 'version', 'active',
                'activeObservations', 'sections', 'renderer', 'media', 'basis',
            }
            or value.get('v') != CONTEXT_INDEX_VERSION
            or value.get('renderer') != RENDERER_VERSION
        ):
            return None
        signature = value.get('signature')
        expected_signature = [
            records_info.st_dev,
            records_info.st_ino,
            records_info.st_size,
            records_info.st_mtime_ns,
            records_info.st_ctime_ns,
        ]
        if (
            not isinstance(signature, list)
            or len(signature) != 5
            or any(type(item) is not int or item != expected for item, expected in zip(signature, expected_signature))
        ):
            return None
        checksum = value.get('checksum')
        if not isinstance(checksum, str) or len(checksum) != 64:
            return None
        try:
            if self._context_checksum(value) != checksum:
                return None
        except (TypeError, ValueError, RecursionError):
            return None
        seq = value.get('seq')
        active = value.get('active')
        version = value.get('version')
        sections = value.get('sections')
        if type(seq) is not int or seq < 0:
            return None
        if type(active) is not int or active < 0:
            return None
        if (
            not isinstance(version, str)
            or len(version) != 71
            or not version.startswith('sha256:')
            or any(character not in '0123456789abcdef' for character in version[7:])
        ):
            return None
        if not isinstance(sections, dict) or set(sections) != set(MEMORY_SECTION_NAMES):
            return None
        total_active = 0
        for name in MEMORY_SECTION_NAMES:
            entry = sections[name]
            if not isinstance(entry, dict) or set(entry) != {'total', 'lines'}:
                return None
            total = entry.get('total')
            lines = entry.get('lines')
            if type(total) is not int or total < 0:
                return None
            if (
                not isinstance(lines, list)
                or len(lines) > total
                or any(not isinstance(line, str) for line in lines)
            ):
                return None
            total_active += total
        if total_active != active:
            return None
        active_observations = value.get('activeObservations')
        if (
            type(active_observations) is not int
            or active_observations < 0
            or active_observations > sections['observations']['total']
        ):
            return None
        basis = value.get('basis')
        if not isinstance(basis, dict) or set(basis) != {
            'configFingerprint', 'configStrict', 'assetsDigest', 'assetsStrict', 'projectId',
        }:
            return None
        config_fingerprint = basis.get('configFingerprint')
        assets_digest = basis.get('assetsDigest')
        project_id = basis.get('projectId')
        if (
            type(basis.get('configStrict')) is not bool
            or type(basis.get('assetsStrict')) is not bool
            or (config_fingerprint is not None and not isinstance(config_fingerprint, str))
            or (assets_digest is not None and not isinstance(assets_digest, str))
            or (project_id is not None and not isinstance(project_id, str))
        ):
            return None
        media = value.get('media')
        if not isinstance(media, dict) or set(media) != {
            'observations', 'roles', 'tombstones', 'complete',
        }:
            return None
        if type(media.get('complete')) is not bool:
            return None
        observations = media.get('observations')
        roles = media.get('roles')
        tombstones = media.get('tombstones')
        if (
            not isinstance(observations, dict)
            or any(not isinstance(key, str) or not isinstance(summary, str)
                   for key, summary in observations.items())
            or not isinstance(roles, dict)
            or any(
                not isinstance(key, str) or role not in MEDIA_CARD_ROLES
                for key, role in roles.items()
            )
            or not isinstance(tombstones, list)
            or any(not isinstance(asset_id, str) for asset_id in tombstones)
        ):
            return None
        return value

    def write_context_index(self, snapshot: dict) -> bool:
        if not self.exists():
            return False
        try:
            if self.records_path.is_symlink():
                return False
            records_info = self.records_path.stat()
        except OSError:
            return False
        if not stat.S_ISREG(records_info.st_mode):
            return False
        cache_path = self.context_index_path
        try:
            try:
                cache_info = cache_path.lstat()
            except FileNotFoundError:
                cache_info = None
            if cache_path.is_symlink():
                return False
            if cache_info is not None and not stat.S_ISREG(cache_info.st_mode):
                return False
        except OSError:
            return False
        payload = {key: value for key, value in snapshot.items() if key not in {'v', 'signature', 'checksum'}}
        payload['v'] = CONTEXT_INDEX_VERSION
        payload['signature'] = [
            records_info.st_dev,
            records_info.st_ino,
            records_info.st_size,
            records_info.st_mtime_ns,
            records_info.st_ctime_ns,
        ]
        payload['checksum'] = self._context_checksum(payload)
        try:
            encoded = json.dumps(
                payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
            ).encode('utf-8')
        except (TypeError, ValueError):
            return False
        if len(encoded) > CONTEXT_INDEX_MAX_BYTES:
            return False
        temporary = None
        try:
            fd, name = tempfile.mkstemp(
                prefix='.opendirector-', suffix='.tmp', dir=str(self.directory),
            )
            temporary = Path(name)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(encoded)
            if cache_path.is_symlink():
                return False
            os.replace(temporary, cache_path)
            temporary = None
        except OSError:
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink()
                except OSError:
                    pass
        return True

    def read_state(self) -> MemoryState | None:
        if not self.exists() or not self.state_path.exists():
            return None
        if self.state_path.is_symlink():
            return None
        try:
            raw = self.state_path.read_text(encoding='utf-8')
            value = json.loads(raw)
            if not isinstance(value, dict) or value.get('v') != 1:
                return None
            return MemoryState.model_validate(value)
        except (OSError, ValueError, ValidationError):
            return None

    def read_journal(self, conversation_id: UUID | str) -> tuple[list[JournalEntry], bool]:
        if not self.exists():
            return [], False
        path = self.journal_path(conversation_id)
        if not path.is_file():
            return [], False
        raw = path.read_text(encoding='utf-8')
        lines = _jsonl_lines(raw)
        nonempty = [index for index, line in enumerate(lines) if line.strip()]
        last = nonempty[-1] if nonempty else None
        entries: list[JournalEntry] = []
        corrupt_tail = False
        for index, line in enumerate(lines):
            if not line.strip():
                continue
            tail = index == last
            try:
                value = json.loads(line)
            except json.JSONDecodeError as error:
                if tail:
                    corrupt_tail = True
                    break
                raise MemoryCorrupt('journal contains an unreadable line') from error
            if not isinstance(value, dict) or value.get('v') != 1:
                raise MemoryCorrupt('journal uses an unknown schema')
            try:
                entry_model = (
                    MemoryObservationEntry if value.get('type') == 'observation' else MemoryJournalEntry
                )
                entries.append(entry_model.model_validate(value))
            except ValidationError as error:
                if tail:
                    corrupt_tail = True
                    break
                raise MemoryCorrupt('journal contains an invalid entry') from error
        return entries, corrupt_tail

    def append_record(self, record: MemoryRecord) -> None:
        self.ensure()
        append_jsonl(self.records_path, record.model_dump(mode='json'))
        if self._cache is not None:
            try:
                info = self.records_path.stat()
                self._cache = ((info.st_size, info.st_mtime_ns), [*self._cache[1], record], False)
            except OSError:
                self._cache = None

    def replace_records(self, versions: list[MemoryRecord]) -> None:
        self.ensure()
        write_jsonl(self.records_path, [item.model_dump(mode='json') for item in versions])
        sync_directory(self.records_path.parent)
        self._cache = None

    def records_bytes(self) -> int:
        try:
            return self.records_path.stat().st_size
        except OSError:
            return 0

    def compact_records(self, versions: list[MemoryRecord], latest: dict[str, MemoryRecord]) -> list[MemoryRecord]:
        latest_seq = {key: item.seq for key, item in latest.items()}
        selected = {
            (str(item.id), item.seq): item
            for item in versions
            if item.status in {'tombstone', 'suppressed'} or latest_seq.get(str(item.id)) == item.seq
        }
        kept = sorted(selected.values(), key=lambda item: (item.seq, str(item.id)))
        self.replace_records(kept)
        return kept

    def append_journal_entry(self, conversation_id: UUID | str, entry: JournalEntry) -> None:
        self.ensure()
        path = self.journal_path(conversation_id)
        if path.is_symlink():
            raise ProjectError('不能写入符号链接记忆文件。', 409)
        entries, corrupt_tail = self.read_journal(conversation_id)
        all_entries = [*entries, entry]
        sizes = [len((json.dumps(item.model_dump(mode='json'), ensure_ascii=False) + '\n').encode('utf-8')) for item in all_entries]
        if not corrupt_tail and len(all_entries) <= JOURNAL_MAX_ENTRIES and sum(sizes) <= JOURNAL_MAX_BYTES:
            append_jsonl(path, entry.model_dump(mode='json'))
            return
        keep: list[JournalEntry] = []
        used = 0
        for item, size in reversed(list(zip(all_entries, sizes))):
            if keep and (len(keep) >= JOURNAL_MAX_ENTRIES or used + size > JOURNAL_MAX_BYTES):
                break
            keep.append(item)
            used += size
        keep.reverse()
        write_jsonl(path, [item.model_dump(mode='json') for item in keep])
        sync_directory(path.parent)

    def delete_journal(self, conversation_id: UUID | str) -> bool:
        if not self.exists():
            return False
        path = self.journal_path(conversation_id)
        if path.is_symlink():
            raise ProjectError('不能删除符号链接记忆文件。', 409)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        sync_directory(path.parent)
        return True

    def write_state(self, state: MemoryState) -> None:
        self.ensure()
        durable_json(self.state_path, state.model_dump(mode='json'))

    def append_event(self, event: dict) -> None:
        self.ensure()
        append_jsonl(self.events_path, event, sync=False)
        try:
            size = self.events_path.stat().st_size
        except OSError:
            return
        if size <= EVENTS_MAX_BYTES:
            return
        raw = self.events_path.read_text(encoding='utf-8')
        parsed = []
        for line in _jsonl_lines(raw):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                parsed.append(value)
        keep: list[dict] = []
        used = 0
        for value in reversed(parsed):
            size = len((json.dumps(value, ensure_ascii=False) + '\n').encode('utf-8'))
            if keep and (len(keep) >= EVENTS_KEEP_ENTRIES or used + size > EVENTS_MAX_BYTES):
                break
            keep.append(value)
            used += size
        keep.reverse()
        write_jsonl(self.events_path, keep)
        sync_directory(self.events_path.parent)
