"""GPU probes, weight verification and installation space for ComfyUI."""
from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path

from opendirector import local_hardware
from opendirector.local_comfyui import catalog, modelscope
from opendirector.local_comfyui.errors import ComfyUIError

MIN_DRIVER_MAJOR = 580
GIB = 1024 ** 3


def largest_gpu(devices: tuple[local_hardware.NvidiaGpu, ...]) -> local_hardware.NvidiaGpu | None:
    return max(devices, key=lambda device: device.vram_mb, default=None)


def driver_major(version: str) -> int:
    try:
        return int(version.split('.')[0])
    except (ValueError, IndexError):
        return 0


def weight_path(root: Path, models: Path, item: catalog.Artifact) -> Path:
    primary = models / item.path
    if primary.exists():
        return primary
    existing = root / 'models' / item.path
    return existing if existing.is_file() and existing.stat().st_size == item.size else primary


def _same_volume(root: Path, models: Path) -> bool:
    return local_hardware.existing_parent(root).stat().st_dev == local_hardware.existing_parent(models).stat().st_dev


def application_data_dir() -> Path:
    local = os.environ.get('LOCALAPPDATA')
    return (Path(local) if local else Path.home() / '.local' / 'share') / 'OpenDirector'


def verified_weights_path() -> Path:
    return application_data_dir() / 'verified-weights.json'


def _load_verified_weights() -> dict[str, object]:
    try:
        value = json.loads(verified_weights_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    files = value.get('files') if isinstance(value, dict) else None
    return files if isinstance(files, dict) else {}


def _save_verified_weights(files: dict[str, object]) -> None:
    path = verified_weights_path()
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         prefix=path.name + '.', suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump({'version': 1, 'files': files}, handle, ensure_ascii=False, sort_keys=True)
        os.replace(temporary, path)
    except OSError:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _weight_record(path: Path, stat: os.stat_result, item: catalog.Artifact,
                   verified: bool) -> tuple[str, dict[str, object]]:
    resolved = str(path.resolve())
    return resolved, {'path': resolved, 'size': stat.st_size,
                      'mtime_ns': stat.st_mtime_ns, 'sha256': item.sha256,
                      'verified': verified}


def _credential_state(entry: object, resolved: str, stat: os.stat_result,
                      item: catalog.Artifact) -> bool | None:
    if not isinstance(entry, dict):
        return None
    verified = entry.get('verified')
    if type(verified) is not bool:
        return None
    if entry.get('sha256') != item.sha256:
        return None
    if entry.get('path') not in (None, resolved):
        return None
    try:
        size = int(entry.get('size'))
        mtime_ns = int(entry.get('mtime_ns'))
    except (TypeError, ValueError):
        return None
    if size != item.size or stat.st_size != item.size or mtime_ns != stat.st_mtime_ns:
        return None
    return verified


def remember_verified_weight(path: Path, item: catalog.Artifact) -> None:
    try:
        stat = path.stat()
    except OSError:
        return
    if not path.is_file() or stat.st_size != item.size:
        return
    resolved, record = _weight_record(path, stat, item, True)
    files = _load_verified_weights()
    files[resolved] = record
    _save_verified_weights(files)


def _record_verification(records: dict[str, object], path: Path, stat: os.stat_result,
                         item: catalog.Artifact, present: bool) -> bool:
    resolved, record = _weight_record(path, stat, item, present)
    if records.get(resolved) == record:
        return False
    records[resolved] = record
    return True


def _weight_usage(root: Path, models: Path, files: Iterable[catalog.Artifact],
                  *, verify: bool = False, cancel: threading.Event | None = None) -> list[dict[str, object]]:
    rows = []
    records = _load_verified_weights()
    changed = False
    for item in files:
        path = weight_path(root, models, item)
        present = False
        try:
            stat = path.stat()
        except OSError:
            stat = None
        same_size = stat is not None and path.is_file() and stat.st_size == item.size
        if verify:
            if same_size:
                present = modelscope.verify(path, item.size, item.sha256, cancel=cancel)
                try:
                    current = path.stat()
                except OSError:
                    current = None
                if (current is not None and path.is_file() and current.st_size == item.size
                        and current.st_mtime_ns == stat.st_mtime_ns):
                    changed = _record_verification(records, path, current, item, present) or changed
        elif same_size:
            resolved = str(path.resolve())
            state = _credential_state(records.get(resolved), resolved, stat, item)
            if state is not None:
                present = state
            else:
                present = modelscope.verify(path, item.size, item.sha256)
                try:
                    current = path.stat()
                except OSError:
                    current = None
                if (current is not None and path.is_file() and current.st_size == item.size
                        and current.st_mtime_ns == stat.st_mtime_ns):
                    changed = _record_verification(records, path, current, item, present) or changed
        if present:
            rows.append({'artifact': item, 'path': path, 'location':
                         'models' if path == models / item.path else 'root',
                         'remaining': 0, 'cached': item.size, 'verified': True})
        else:
            remaining = modelscope.remaining_bytes(models / item.path, item.size, item.sha256)
            rows.append({'artifact': item, 'path': models / item.path, 'location': 'models',
                         'remaining': remaining, 'cached': item.size - remaining, 'verified': False})
    if changed:
        _save_verified_weights(records)
    return rows


def volume_label(path: Path) -> str:
    return path.resolve().anchor


def _directory_size(path: Path) -> int:
    total = 0
    try:
        if path.is_dir():
            for entry in path.rglob('*'):
                if entry.is_file():
                    total += entry.stat().st_size
    except OSError:
        pass
    return total


def runtime_space(root: Path, runtime_ready: bool, runtime_dir: Path | None = None,
                  *, cancel: threading.Event | None = None) -> dict[str, object]:
    runtime_dir = runtime_dir or root / 'runtime'
    if runtime_ready:
        occupied = _directory_size(runtime_dir / f'portable-{catalog.COMFYUI_VERSION}')
        return {'ready': True, 'state': 'ready', 'cachedBytes': occupied,
                'remainingDownloadBytes': 0, 'reserveBytes': 0, 'longTermBytes': occupied}
    package_cached = 0
    remaining_download = 0
    for item in catalog.runtime_artifacts():
        target = runtime_dir / item.filename
        if modelscope.verify(target, item.size, item.sha256, cancel=cancel):
            cached = item.size
            remaining = 0
        else:
            remaining = modelscope.remaining_bytes(target, item.size, item.sha256)
            cached = max(0, item.size - remaining)
        package_cached += cached
        remaining_download += remaining
    state = 'partial' if package_cached > 0 else 'missing'
    return {'ready': False, 'state': state, 'cachedBytes': package_cached,
            'remainingDownloadBytes': remaining_download,
            'reserveBytes': max(0, catalog.EXTRA_BYTES - package_cached),
            'longTermBytes': catalog.EXTRA_BYTES}


def _volume_requirements(root: Path, models: Path, runtime_ready: bool, *,
                         runtime_cached: int, weights: int) -> list[tuple[Path, int, int, int]]:
    runtime = 0 if runtime_ready else max(0, catalog.EXTRA_BYTES - max(0, runtime_cached))
    runtime_free = local_hardware.disk_free_bytes(root)
    if _same_volume(root, models):
        return [(root, runtime_free, runtime, weights)]
    return [(root, runtime_free, runtime, 0), (models, local_hardware.disk_free_bytes(models), 0, weights)]


def space_requirements(root: Path, models: Path, files: Iterable[catalog.Artifact],
                       runtime_ready: bool, *, verify: bool = False,
                       runtime_cached: int = 0, runtime_dir: Path | None = None,
                       cancel: threading.Event | None = None) -> list[tuple[Path, int, int, int]]:
    weights = sum(int(row['remaining']) for row in _weight_usage(root, models, files, verify=verify, cancel=cancel))
    return _volume_requirements(runtime_dir or root, models, runtime_ready, runtime_cached=runtime_cached,
                                weights=weights)


def installation_space(root: Path, models: Path, files: Iterable[catalog.Artifact],
                       runtime_ready: bool, *, verify: bool = False,
                       runtime_cached: int = 0, runtime_dir: Path | None = None,
                       cancel: threading.Event | None = None) -> tuple[Path, int, int]:
    volumes = space_requirements(root, models, files, runtime_ready, verify=verify,
                                 runtime_cached=runtime_cached, runtime_dir=runtime_dir, cancel=cancel)
    return min(((path, free, runtime + weights) for path, free, runtime, weights in volumes),
               key=lambda entry: entry[1] - entry[2])


def _unique_artifacts(files: Iterable[catalog.Artifact]) -> tuple[catalog.Artifact, ...]:
    seen, unique = set(), []
    for item in files:
        if item.path in seen:
            continue
        seen.add(item.path)
        unique.append(item)
    return tuple(unique)


def artifact_space_plan(root: Path, models: Path, selected: Iterable[catalog.Artifact], *,
                        retained: Iterable[catalog.Artifact] | None = None,
                        runtime_ready: bool = False, verify: bool = False,
                        capabilities: Iterable[str] = (),
                        installed_capabilities: Iterable[str] = (), runtime_dir: Path | None = None) -> dict[str, object]:
    selected_files = _unique_artifacts(selected)
    retained_files = _unique_artifacts(
        (*selected_files, *(selected_files if retained is None else retained)))
    usage_rows = _weight_usage(root, models, retained_files, verify=verify)
    usage = {row['artifact'].path: row for row in usage_rows}
    runtime = runtime_space(root, runtime_ready, runtime_dir)
    runtime_root = runtime_dir or root
    runtime_cached = int(runtime['cachedBytes'])
    has_selection = bool(selected_files)
    if has_selection:
        selected_remaining = sum(int(usage[item.path]['remaining']) for item in selected_files)
        requirements = _volume_requirements(runtime_root, models, runtime_ready,
                                            runtime_cached=runtime_cached, weights=selected_remaining)
    else:
        requirements = _volume_requirements(runtime_root, models, True, runtime_cached=0, weights=0)
    volumes = [{
        'volume': volume_label(path),
        'freeBytes': free,
        'newDownloadBytes': 0,
        'longTermBytes': 0,
        'installPeakBytes': runtime_needed + weights_remaining if has_selection else 0,
        'cachedBytes': 0,
        'deficitBytes': 0,
    } for path, free, runtime_needed, weights_remaining in requirements]
    volume_paths = [path for path, *_rest in requirements]
    runtime_index = next((index for index, path in enumerate(volume_paths) if path == runtime_root), 0)
    models_index = next((index for index, path in enumerate(volume_paths) if path == models), runtime_index)

    def volume_index(target: Path) -> int:
        resolved = target.resolve()
        matched = next((index for index, path in enumerate(volume_paths) if _same_volume(resolved, path)), None)
        if matched is not None:
            return matched
        volume_paths.append(resolved)
        volumes.append({
            'volume': volume_label(resolved),
            'freeBytes': local_hardware.disk_free_bytes(resolved),
            'newDownloadBytes': 0,
            'longTermBytes': 0,
            'installPeakBytes': 0,
            'cachedBytes': 0,
            'deficitBytes': 0,
        })
        return len(volumes) - 1

    for item in selected_files:
        row = usage[item.path]
        index = models_index if row['location'] == 'models' else volume_index(Path(row['path']))
        volumes[index]['cachedBytes'] += int(row['cached'])
        volumes[index]['newDownloadBytes'] += int(row['remaining'])
    if has_selection:
        volumes[runtime_index]['newDownloadBytes'] += int(runtime['remainingDownloadBytes'])
    if retained_files:
        for item in retained_files:
            row = usage[item.path]
            index = models_index if row['location'] == 'models' else volume_index(Path(row['path']))
            volumes[index]['longTermBytes'] += item.size
        volumes[runtime_index]['cachedBytes'] += runtime_cached
        volumes[runtime_index]['longTermBytes'] += int(runtime['longTermBytes'])
    for row in volumes:
        row['deficitBytes'] = max(0, row['installPeakBytes'] - row['freeBytes'])
    totals = {
        field: sum(int(row[field]) for row in volumes)
        for field in ('newDownloadBytes', 'longTermBytes', 'installPeakBytes', 'cachedBytes', 'deficitBytes')
    }
    return {
        'capabilities': list(capabilities),
        'installedCapabilities': list(installed_capabilities),
        'verifiedArtifacts': [row['artifact'].path for row in usage_rows if row['verified']],
        'runtime': runtime,
        'volumes': volumes,
        'totals': totals,
        'ok': all(row['deficitBytes'] == 0 for row in volumes),
    }


def require_space(target: Path, free: int, needed: int) -> None:
    if free < needed:
        raise ComfyUIError('local_h3_space', needed=f'{needed / GIB:.2f}',
                           volume=volume_label(target), freeBytes=free, requiredBytes=needed)
