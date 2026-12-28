"""Measure project-memory context loading, envelope rendering and shadow delta.

The default run builds 10,000-record and 100-record fixtures with the production
memory store, writes the derived context snapshot through the same refresh
used by memory writes, builds a separate 10,000-record project without a
snapshot to measure snapshot-missing fallback, then samples a fresh
interpreter per run. Pass ``--source PATH`` to measure another worktree; pass
``--compare-source PATH`` to alternate candidate and baseline worker
processes, print both columns and fail on output digest mismatches.

    python scripts/bench_agent_memory.py
    python scripts/bench_agent_memory.py --json --runs 7
    python scripts/bench_agent_memory.py --source . --compare-source ../od-base

Each worker records median/p95/min/max in milliseconds, sample counts, OS load,
errors, output verification checks and stable output digests. The hot render operation reuses a folded
``MemoryIndex``; the cold render operation starts from raw records on every
sample. No model or provider is called.
"""

import argparse
import gc
from hashlib import sha256
from inspect import signature
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import UUID

HERE = Path(__file__).resolve().parents[1]


def _source_argument():
    for index, value in enumerate(sys.argv):
        if value == '--source' and index + 1 < len(sys.argv):
            return Path(sys.argv[index + 1]).resolve()
        if value.startswith('--source='):
            return Path(value.split('=', 1)[1]).resolve()
    return HERE


SOURCE = _source_argument()
sys.path[:0] = [str(SOURCE / 'packages/core/src'), str(SOURCE / 'apps/api/src')]

from opendirector.agent import memory as agent_memory  # noqa: E402
from opendirector.domain.creation.assets import AssetRef  # noqa: E402
from opendirector.domain.memory import MemoryEvidence, MemoryRecord, MemoryScope  # noqa: E402
from opendirector.infrastructure.memory_store import MemoryStore  # noqa: E402

PROJECT = UUID('11111111-1111-1111-1111-111111111111')
FINGERPRINT = 'sha256:' + 'a' * 64
KINDS = ('constraint', 'preference', 'correction', 'observation', 'fact', 'decision')
ENVELOPE_BUDGET = 4094


def make_assets(count=8):
    assets = {}
    for index in range(1, count + 1):
        asset_id = UUID(int=900000 + index)
        assets[str(asset_id)] = {
            'id': asset_id,
            'revision': 1,
            'fingerprint': 'sha256:' + f'{index:064x}',
            'kind': 'image',
            'name': f'asset-{index}.png',
            'metadata': {'mimeType': 'image/png', 'width': 1024, 'height': 768},
        }
    return assets


def make_records(count, *, assets=None):
    records = []
    asset_rows = list(assets.values()) if assets else []
    for index in range(1, count + 1):
        text = f'记录 {index} ' + ('内容' * 20)
        asset = asset_rows[index % len(asset_rows)] if asset_rows and index % 5 == 0 else None
        asset_ref = (
            AssetRef(
                assetId=asset['id'],
                revision=asset['revision'],
                fingerprint=asset['fingerprint'],
                kind=asset['kind'],
            )
            if asset is not None
            else None
        )
        records.append(MemoryRecord(
            seq=index,
            id=UUID(int=index),
            projectId=PROJECT,
            kind=KINDS[index % len(KINDS)],
            status='active',
            scope=MemoryScope(),
            subject=f'subject-{index}',
            text=text,
            summary=text[:1000],
            evidence=(MemoryEvidence(
                turnId=UUID(int=1000000 + index),
                conversationId=UUID(int=2000000 + index),
                configFingerprint=FINGERPRINT,
                source='remember',
                assetRef=asset_ref,
            ),),
            confidence=0.8,
            source='deterministic:v1:remember',
            createdAt='2026-01-01T00:00:00Z',
            updatedAt=f'2026-01-{1 + (index % 28):02d}T{index % 24:02d}:{index % 60:02d}:00Z',
        ))
    return records


def build_fixture(project_root, count, *, write_snapshot=True, assets=None):
    store = MemoryStore(project_root)
    records = make_records(count, assets=assets)
    store.replace_records(records)
    if write_snapshot and hasattr(agent_memory, 'build_context_snapshot'):
        index = agent_memory.fold(records)
        version = agent_memory.memory_version(index)
        params = signature(agent_memory.build_context_snapshot).parameters
        if 'config_fingerprint' in params:
            snapshot = agent_memory.build_context_snapshot(
                index, version=version, config_fingerprint=FINGERPRINT,
                assets=assets or {}, project_id=PROJECT,
                require_config=True, require_assets=True)
        else:
            snapshot = agent_memory.build_context_snapshot(index, version=version)
        store.write_context_index(snapshot)
    return store


def create_fixtures(root, records, typical):
    assets = make_assets()
    build_fixture(root / 'project-10k', records)
    build_fixture(root / 'project-10k-assets', records, assets=assets)
    build_fixture(root / 'project-10k-no-snapshot', records, write_snapshot=False)
    build_fixture(root / 'project-100', typical)
    return {
        'records10k': records,
        'typical': typical,
        'assets10k': len(assets),
        'records10kBytes': (root / 'project-10k/memory/records.jsonl').stat().st_size,
        'cache10kBytes': (
            (root / 'project-10k/memory/context-index.json').stat().st_size
            if (root / 'project-10k/memory/context-index.json').exists() else None
        ),
        'records10kAssetsBytes': (root / 'project-10k-assets/memory/records.jsonl').stat().st_size,
        'cache10kAssetsBytes': (
            (root / 'project-10k-assets/memory/context-index.json').stat().st_size
            if (root / 'project-10k-assets/memory/context-index.json').exists() else None
        ),
        'records10kNoSnapshotBytes': (root / 'project-10k-no-snapshot/memory/records.jsonl').stat().st_size,
        'cache10kNoSnapshotBytes': (
            (root / 'project-10k-no-snapshot/memory/context-index.json').stat().st_size
            if (root / 'project-10k-no-snapshot/memory/context-index.json').exists() else None
        ),
        'records100Bytes': (root / 'project-100/memory/records.jsonl').stat().st_size,
        'cache100Bytes': (
            (root / 'project-100/memory/context-index.json').stat().st_size
            if (root / 'project-100/memory/context-index.json').exists() else None
        ),
    }


def prepare_context(store, mode, assets):
    params = signature(agent_memory.prepare_memory_context).parameters
    kwargs = {'references': [], 'assets': assets}
    if 'config_fingerprint' in params:
        kwargs['config_fingerprint'] = FINGERPRINT
        kwargs['project_id'] = PROJECT
    return agent_memory.prepare_memory_context(store, mode, **kwargs)


def code_sha(source):
    try:
        completed = subprocess.run(
            ['git', '-C', str(source), 'rev-parse', 'HEAD'],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = completed.stdout.strip()
    return value if completed.returncode == 0 and value else None


def timed_call(operation):
    gc.collect()
    start = time.perf_counter()
    value = operation()
    return (time.perf_counter() - start) * 1000, value


def summarize(samples):
    ordered = sorted(samples)
    count = len(ordered)
    p95_index = min(count - 1, max(0, math.ceil(0.95 * count) - 1)) if count else 0
    median = (ordered[count // 2] if count % 2 else
              (ordered[count // 2 - 1] + ordered[count // 2]) / 2) if count else 0.0
    return {
        'samples': [round(value, 4) for value in samples],
        'runs': count,
        'medianMs': round(median, 4),
        'p95Ms': round(ordered[p95_index], 4) if count else 0.0,
        'minMs': round(ordered[0], 4) if count else 0.0,
        'maxMs': round(ordered[-1], 4) if count else 0.0,
    }


def _digest(payload) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
    ).encode('utf-8')
    return 'sha256:' + sha256(encoded).hexdigest()


def _normalized_memory_text(text):
    if not text:
        return text or ''
    header, separator, rest = text.partition('\n')
    if header.startswith('<memory version="') and header.endswith('">'):
        return '<memory version="<version>">' + separator + rest
    return text


def _normalized_version(value):
    return '<version>' if value else value


def _normalized_stats(stats):
    normalized = dict(stats or {})
    if 'version' in normalized:
        normalized['version'] = _normalized_version(normalized['version'])
    return normalized


def _render_digest(rendered) -> str:
    text = _normalized_memory_text(rendered.text)
    return _digest({
        'text': text,
        'bytes': len(text.encode('utf-8')),
        'sections': list(rendered.sections),
        'dropped': rendered.dropped,
    })


def _context_digest(context) -> str:
    event = context.event or {}
    event_fields = (
        'type', 'mode', 'conversationId', 'turnId', 'bytes', 'sections',
        'dropped', 'records', 'version', 'injected',
    )
    event_payload = {key: event.get(key) for key in event_fields} if event else None
    if event_payload is not None and 'version' in event_payload:
        event_payload['version'] = _normalized_version(event_payload['version'])
    return _digest({
        'prefix': _normalized_memory_text(context.prefix),
        'reserve': context.reserve,
        'version': _normalized_version(context.version),
        'stats': _normalized_stats(context.stats),
        'event': event_payload,
    })


def _context_matches(context, expected, *, shadow):
    if shadow:
        return (
            context.prefix == ''
            and context.reserve == 0
            and context.version is None
            and context.stats.get('version') == expected.version
            and context.stats.get('bytes') == expected.bytes
            and context.stats.get('sections') == list(expected.sections)
            and context.stats.get('dropped') == expected.dropped
            and context.event is not None
            and context.event.get('type') == 'shadow_envelope'
            and context.event.get('bytes') == expected.bytes
            and context.event.get('version') == expected.version
        )
    return (
        context.prefix == expected.text
        and context.stats.get('version') == expected.version
        and context.stats.get('bytes') == expected.bytes
        and context.stats.get('sections') == list(expected.sections)
        and context.stats.get('dropped') == expected.dropped
        and context.version == expected.version
        and context.event is not None
        and context.event.get('type') == 'auto_envelope'
        and context.event.get('injected') is True
    )


def worker_main(root):
    root = Path(root)
    root_10k = root / 'project-10k'
    root_10k_assets = root / 'project-10k-assets'
    root_no_snapshot = root / 'project-10k-no-snapshot'
    root_100 = root / 'project-100'
    assets_10k = make_assets()
    samples = {}
    digests = {}
    checks = {'errors': 0, 'verified': 0}
    errors = []

    def record(name, values):
        samples[name] = [round(value, 4) for value in values]

    def fail(name, message):
        checks['errors'] += 1
        errors.append(f'{name}: {message}')

    auto_10k_values = []
    auto_10k_value = None
    for _ in range(5):
        elapsed, value = timed_call(
            lambda: prepare_context(MemoryStore(root_10k), 'auto', {}))
        auto_10k_values.append(elapsed)
        auto_10k_value = value
    record('prepare_auto_10k', auto_10k_values)

    auto_10k_assets_values = []
    auto_10k_assets_value = None
    for _ in range(5):
        elapsed, value = timed_call(
            lambda: prepare_context(MemoryStore(root_10k_assets), 'auto', assets_10k))
        auto_10k_assets_values.append(elapsed)
        auto_10k_assets_value = value
    record('prepare_auto_10k_assets', auto_10k_assets_values)

    shadow_values = []
    off_values = []
    delta_values = []
    shadow_value = None
    off_value = None
    for iteration in range(5):
        if iteration % 2:
            shadow_ms, shadow_value = timed_call(
                lambda: prepare_context(MemoryStore(root_10k), 'shadow', {}))
            off_ms, off_value = timed_call(
                lambda: prepare_context(MemoryStore(root_10k), 'off', {}))
        else:
            off_ms, off_value = timed_call(
                lambda: prepare_context(MemoryStore(root_10k), 'off', {}))
            shadow_ms, shadow_value = timed_call(
                lambda: prepare_context(MemoryStore(root_10k), 'shadow', {}))
        shadow_values.append(shadow_ms)
        off_values.append(off_ms)
        delta_values.append(shadow_ms - off_ms)
    record('prepare_shadow_10k', shadow_values)
    record('prepare_off_10k', off_values)
    record('shadow_delta_10k', delta_values)

    try:
        versions_10k, _ = MemoryStore(root_10k).read_versions()
        index_10k = agent_memory.fold(versions_10k)
        expected_10k = agent_memory.render_envelope(
            versions_10k, [], max_bytes=ENVELOPE_BUDGET, index=index_10k)
        agent_memory.memory_version(index_10k)
        digests['prepare_auto_10k'] = _context_digest(auto_10k_value)
        digests['prepare_shadow_10k'] = _context_digest(shadow_value)
        digests['prepare_off_10k'] = _context_digest(off_value)
        if not _context_matches(auto_10k_value, expected_10k, shadow=False):
            fail('prepare_auto_10k', 'context differs from fallback render')
        elif not _context_matches(shadow_value, expected_10k, shadow=True):
            fail('prepare_shadow_10k', 'shadow context differs from fallback render')
        elif off_value.prefix != '' or off_value.version is not None or off_value.stats:
            fail('prepare_off_10k', 'off context is not empty')
        else:
            checks['verified'] += 3

        versions_10k_assets, _ = MemoryStore(root_10k_assets).read_versions()
        expected_10k_assets = agent_memory.render_envelope(
            versions_10k_assets, [], max_bytes=ENVELOPE_BUDGET, assets=assets_10k)
        digests['prepare_auto_10k_assets'] = _context_digest(auto_10k_assets_value)
        if not _context_matches(auto_10k_assets_value, expected_10k_assets, shadow=False):
            fail('prepare_auto_10k_assets', 'context differs from fallback render')
        else:
            checks['verified'] += 1
        asset_cold_values = []
        asset_cold_value = None
        for _ in range(3):
            elapsed, asset_cold_value = timed_call(
                lambda: agent_memory.render_envelope(
                    versions_10k_assets, [], max_bytes=ENVELOPE_BUDGET, assets=assets_10k))
            asset_cold_values.append(elapsed)
        record('render_cold_10k_assets', asset_cold_values)
        digests['render_cold_10k_assets'] = _render_digest(asset_cold_value)
        if asset_cold_value != expected_10k_assets:
            fail('render_cold_10k_assets', 'cold asset render differs from expected')
        else:
            checks['verified'] += 1
        churn_id = UUID(int=999001)
        churn_fingerprint = 'sha256:' + 'f' * 64
        churn_assets = {
            **{key: dict(value) for key, value in assets_10k.items()},
            str(churn_id): {
                'id': churn_id,
                'revision': 1,
                'fingerprint': churn_fingerprint,
                'kind': 'image',
                'name': 'churn.png',
                'metadata': {'mimeType': 'image/png'},
            },
        }
        churn_root = root / f'project-10k-churn-{os.getpid()}'
        shutil.copytree(root_10k_assets, churn_root)
        churn_store = MemoryStore(churn_root)
        churn_index = agent_memory.fold(versions_10k_assets)
        churn_values = []
        churn_value = None
        churn_sources = []
        snapshot_params = signature(agent_memory.build_context_snapshot).parameters
        for turn in range(5):
            churn_assets = {
                **churn_assets,
                str(churn_id): {
                    **churn_assets[str(churn_id)],
                    'revision': turn + 2,
                    'fingerprint': 'sha256:' + sha256(f'churn:{turn}'.encode('utf-8')).hexdigest(),
                },
            }
            elapsed, churn_value = timed_call(
                lambda current=churn_assets: prepare_context(churn_store, 'auto', current))
            churn_values.append(elapsed)
            churn_sources.append(getattr(churn_value, 'snapshot_source', None))
            if 'config_fingerprint' in snapshot_params:
                churn_snapshot = agent_memory.build_context_snapshot(
                    churn_index,
                    version=agent_memory.memory_version(churn_index),
                    config_fingerprint=FINGERPRINT,
                    assets=churn_assets,
                    project_id=PROJECT,
                    require_config=True,
                    require_assets=True,
                )
            else:
                churn_snapshot = agent_memory.build_context_snapshot(
                    churn_index, version=agent_memory.memory_version(churn_index))
            churn_store.write_context_index(churn_snapshot)
        record('prepare_auto_10k_asset_churn', churn_values)
        expected_churn = agent_memory.render_envelope(
            versions_10k_assets, [], max_bytes=ENVELOPE_BUDGET, assets=churn_assets)
        digests['prepare_auto_10k_asset_churn'] = _context_digest(churn_value)
        if not _context_matches(churn_value, expected_churn, shadow=False):
            fail('prepare_auto_10k_asset_churn', 'changed-asset context differs from fallback render')
        elif (
            'config_fingerprint' in snapshot_params
            and hasattr(churn_value, 'snapshot_source')
            and any(source != 'full-render' for source in churn_sources)
        ):
            fail('prepare_auto_10k_asset_churn', 'changed-asset context did not fall back on every turn')
        else:
            checks['verified'] += 1

        cold_values = []
        cold_value = None
        for _ in range(3):
            elapsed, cold_value = timed_call(
                lambda: agent_memory.render_envelope(versions_10k, [], max_bytes=ENVELOPE_BUDGET))
            cold_values.append(elapsed)
        record('render_cold_10k', cold_values)
        digests['render_cold_10k'] = _render_digest(cold_value)
        if cold_value != expected_10k:
            fail('render_cold_10k', 'cold render differs from expected')
        else:
            checks['verified'] += 1

        hot_index = agent_memory.fold(versions_10k)
        agent_memory.memory_version(hot_index)
        warmup = agent_memory.render_envelope(versions_10k, [], max_bytes=ENVELOPE_BUDGET, index=hot_index)
        hot_values = []
        hot_value = None
        for _ in range(9):
            elapsed, hot_value = timed_call(
                lambda: agent_memory.render_envelope(
                    versions_10k, [], max_bytes=ENVELOPE_BUDGET, index=hot_index))
            hot_values.append(elapsed)
        record('render_hot_index_10k', hot_values)
        digests['render_hot_index_10k'] = _render_digest(hot_value)
        if warmup != expected_10k or hot_value != expected_10k:
            fail('render_hot_index_10k', 'hot render differs from expected')
        else:
            checks['verified'] += 1
    except Exception as error:
        fail('10k_validation', repr(error))

    no_snapshot_values = []
    no_snapshot_value = None
    for _ in range(5):
        elapsed, no_snapshot_value = timed_call(
            lambda: prepare_context(MemoryStore(root_no_snapshot), 'auto', {}))
        no_snapshot_values.append(elapsed)
    record('prepare_auto_10k_no_snapshot', no_snapshot_values)
    try:
        versions_no_snapshot, _ = MemoryStore(root_no_snapshot).read_versions()
        expected_no_snapshot = agent_memory.render_envelope(
            versions_no_snapshot, [], max_bytes=ENVELOPE_BUDGET)
        digests['prepare_auto_10k_no_snapshot'] = _context_digest(no_snapshot_value)
        if not _context_matches(no_snapshot_value, expected_no_snapshot, shadow=False):
            fail('prepare_auto_10k_no_snapshot', 'context differs from fallback render')
        elif (root_no_snapshot / 'memory' / 'context-index.json').exists():
            fail('prepare_auto_10k_no_snapshot', 'prepare created a snapshot')
        else:
            checks['verified'] += 1
    except Exception as error:
        fail('no_snapshot_validation', repr(error))

    auto_100_values = []
    auto_100_value = None
    for _ in range(21):
        elapsed, value = timed_call(
            lambda: prepare_context(MemoryStore(root_100), 'auto', {}))
        auto_100_values.append(elapsed)
        auto_100_value = value
    record('prepare_auto_100', auto_100_values)
    try:
        versions_100, _ = MemoryStore(root_100).read_versions()
        expected_100 = agent_memory.render_envelope(versions_100, [], max_bytes=ENVELOPE_BUDGET)
        digests['prepare_auto_100'] = _context_digest(auto_100_value)
        if not _context_matches(auto_100_value, expected_100, shadow=False):
            fail('prepare_auto_100', 'context differs from fallback render')
        else:
            checks['verified'] += 1
        cold_100_values = []
        cold_100_value = None
        for _ in range(9):
            elapsed, cold_100_value = timed_call(
                lambda: agent_memory.render_envelope(versions_100, [], max_bytes=ENVELOPE_BUDGET))
            cold_100_values.append(elapsed)
        record('render_cold_100', cold_100_values)
        digests['render_cold_100'] = _render_digest(cold_100_value)
        if cold_100_value != expected_100:
            fail('render_cold_100', 'cold render differs from expected')
        else:
            checks['verified'] += 1
        hot_100_index = agent_memory.fold(versions_100)
        agent_memory.memory_version(hot_100_index)
        warmup_100 = agent_memory.render_envelope(
            versions_100, [], max_bytes=ENVELOPE_BUDGET, index=hot_100_index)
        hot_100_values = []
        hot_100_value = None
        for _ in range(9):
            elapsed, hot_100_value = timed_call(
                lambda: agent_memory.render_envelope(
                    versions_100, [], max_bytes=ENVELOPE_BUDGET, index=hot_100_index))
            hot_100_values.append(elapsed)
        record('render_hot_index_100', hot_100_values)
        digests['render_hot_index_100'] = _render_digest(hot_100_value)
        if warmup_100 != expected_100 or hot_100_value != expected_100:
            fail('render_hot_index_100', 'hot render differs from expected')
        else:
            checks['verified'] += 1
    except Exception as error:
        fail('100_validation', repr(error))

    return {
        'codeSha': code_sha(SOURCE),
        'rendererVersion': getattr(agent_memory, 'RENDERER_VERSION', None),
        'python': platform.python_version(),
        'loadAverage': list(os.getloadavg()),
        'nproc': os.cpu_count(),
        'operations': {name: summarize(values) for name, values in samples.items()},
        'digests': digests,
        'checks': checks,
        'errors': errors,
    }


def run_worker(root, source, out_path):
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        '--source', str(source),
        '--worker-root', str(root),
        '--worker-out', str(out_path),
    ]
    completed = subprocess.run(command, capture_output=True, text=True)
    if completed.returncode != 0:
        raise SystemExit(
            f'benchmark worker failed for {source}: {completed.returncode}\n{completed.stderr}')
    return json.loads(Path(out_path).read_text(encoding='utf-8'))


def merge_results(results):
    operations = {}
    names = []
    for result in results:
        for name in result['operations']:
            if name not in names:
                names.append(name)
    for name in names:
        combined = []
        for result in results:
            combined.extend(result['operations'].get(name, {}).get('samples', []))
        operations[name] = summarize(combined)
    digests = {}
    digest_errors = []
    for result in results:
        for name, digest in result.get('digests', {}).items():
            expected = digests.get(name)
            if expected is None:
                digests[name] = digest
            elif expected != digest:
                digest_errors.append(f'{name}: worker digest differs within side')
    errors = sum(result['checks']['errors'] for result in results)
    verified = sum(result['checks']['verified'] for result in results)
    code_shas = sorted({
        result['codeSha'] for result in results if result.get('codeSha')
    })
    renderer_versions = sorted({
        result['rendererVersion'] for result in results if result.get('rendererVersion')
    })
    return {
        'codeSha': (
            code_shas[0] if len(code_shas) == 1
            else (code_shas or None)
        ),
        'rendererVersion': (
            renderer_versions[0] if len(renderer_versions) == 1
            else (renderer_versions or None)
        ),
        'operations': operations,
        'digests': digests,
        'checks': {'errors': errors, 'verified': verified, 'digestErrors': digest_errors},
        'workers': len(results),
        'digestErrors': digest_errors,
        'workerErrors': [message for result in results for message in result['errors']],
    }


def compare_output_digests(candidate, baseline):
    if baseline is None:
        return []
    candidate_digests = candidate.get('digests', {})
    baseline_digests = baseline.get('digests', {})
    return sorted(
        name for name in set(candidate_digests) & set(baseline_digests)
        if candidate_digests[name] != baseline_digests[name]
    )


def renderer_version_skew(candidate, baseline):
    if not baseline:
        return False
    left = candidate.get('rendererVersion')
    right = baseline.get('rendererVersion')
    return bool(left and right and left != right)


def result_errors(candidate, baseline, mismatches, expected_mismatches=()):
    allowed = set(expected_mismatches)
    cross_side = sum(1 for name in mismatches if name not in allowed)
    return (
        candidate['checks']['errors']
        + (baseline['checks']['errors'] if baseline else 0)
        + len(candidate.get('digestErrors', []))
        + (len(baseline.get('digestErrors', [])) if baseline else 0)
        + cross_side
    )


def render_table(candidate, baseline):
    lines = []
    baseline_ops = baseline['operations'] if baseline else {}
    header = f"{'operation':28} {'candidate median/p95/min/max ms':36}"
    if baseline:
        header += f" {'baseline median/p95/min/max ms':36} delta-p95"
    lines.append(header)
    for name, stats in candidate['operations'].items():
        row = (
            f"{name:28} "
            f"{stats['medianMs']:8.3f}/{stats['p95Ms']:8.3f}/{stats['minMs']:8.3f}/{stats['maxMs']:8.3f} "
        )
        if baseline:
            other = baseline_ops.get(name)
            if other:
                row += (
                    f" {other['medianMs']:8.3f}/{other['p95Ms']:8.3f}/"
                    f"{other['minMs']:8.3f}/{other['maxMs']:8.3f} "
                    f"{(stats['p95Ms'] - other['p95Ms']):+9.3f}"
                )
            else:
                row += f" {'-':36}"
        lines.append(row)
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', help='source tree to measure (default: repository root)')
    parser.add_argument('--compare-source', help='baseline source tree to alternate with')
    parser.add_argument('--json', action='store_true', help='print JSON only')
    parser.add_argument('--runs', type=int, default=7, help='fresh worker runs per source')
    parser.add_argument('--records', type=int, default=10000)
    parser.add_argument('--typical', type=int, default=100)
    parser.add_argument('--worker-root', help=argparse.SUPPRESS)
    parser.add_argument('--worker-out', help=argparse.SUPPRESS)
    parser.add_argument('--fixture-root', help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.fixture_root:
        print(json.dumps(create_fixtures(Path(args.fixture_root), args.records, args.typical)))
        return

    if args.worker_root:
        result = worker_main(args.worker_root)
        if args.worker_out:
            Path(args.worker_out).write_text(json.dumps(result), encoding='utf-8')
        else:
            print('BENCH_MEMORY_RESULT ' + json.dumps(result))
        return

    baseline_source = Path(args.compare_source).resolve() if args.compare_source else None
    if baseline_source is not None and not baseline_source.is_dir():
        raise SystemExit(f'baseline source does not exist: {baseline_source}')
    runs = max(1, int(args.runs))
    with tempfile.TemporaryDirectory(prefix='opendirector-bench-memory-') as temp:
        root = Path(temp)
        script = str(Path(__file__).resolve())

        def create_side_fixtures(source, target):
            completed = subprocess.run(
                [sys.executable, script, '--source', str(source),
                 '--fixture-root', str(target),
                 '--records', str(args.records), '--typical', str(args.typical)],
                capture_output=True, text=True,
            )
            if completed.returncode != 0:
                raise SystemExit(
                    f'fixture creation failed for {source}: {completed.returncode}\n{completed.stderr}')
            return json.loads(completed.stdout)

        candidate_root = root / 'candidate-fixtures'
        fixture = create_side_fixtures(SOURCE, candidate_root)
        baseline_root = None
        baseline_fixture = None
        if baseline_source is not None:
            baseline_root = root / 'baseline-fixtures'
            baseline_fixture = create_side_fixtures(baseline_source, baseline_root)
        worker_results = {'candidate': [], 'baseline': []}
        for run_index in range(runs):
            order = [('candidate', SOURCE, candidate_root)]
            if baseline_source is not None:
                order.append(('baseline', baseline_source, baseline_root))
            if run_index % 2:
                order.reverse()
            for label, source, fixture_root in order:
                out_path = root / f'worker-{label}-{run_index}.json'
                worker_results[label].append(run_worker(fixture_root, source, out_path))
        candidate = merge_results(worker_results['candidate'])
        baseline = merge_results(worker_results['baseline']) if baseline_source is not None else None
        mismatches = compare_output_digests(candidate, baseline)
        compared = sorted(
            set(candidate['digests']) & set(baseline['digests'])) if baseline is not None else []
        cross_side = {
            'compared': compared,
            'mismatches': mismatches,
            'rendererVersionSkew': renderer_version_skew(candidate, baseline),
        }
        report = {
            'fixture': fixture,
            'baselineFixture': baseline_fixture,
            'runs': runs,
            'candidate': candidate,
            'baseline': baseline,
            'crossSide': cross_side,
            'platform': platform.platform(),
            'python': platform.python_version(),
            'loadAverage': list(os.getloadavg()),
            'nproc': os.cpu_count(),
        }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"fixture: 10k={fixture['records10kBytes']} bytes cache={fixture['cache10kBytes']} "
            f"noSnapshot={fixture['records10kNoSnapshotBytes']} bytes "
            f"cache={fixture['cache10kNoSnapshotBytes']} "
            f"typical={fixture['records100Bytes']} bytes cache={fixture['cache100Bytes']} "
            f"assets10k={fixture['records10kAssetsBytes']} bytes "
            f"cache={fixture['cache10kAssetsBytes']}")
        print(
            f"runs={runs} nproc={report['nproc']} load={report['loadAverage']} "
            f"candidateCodeSha={candidate.get('codeSha')} "
            f"baselineCodeSha={baseline.get('codeSha') if baseline else None} "
            f"candidateErrors={candidate['checks']['errors']} "
            f"baselineErrors={baseline['checks']['errors'] if baseline else 0} "
            f"crossSideCompared={len(compared)} crossSideMismatches={len(mismatches)} "
            f"rendererVersionSkew={cross_side['rendererVersionSkew']}")
        print(render_table(candidate, baseline))
    errors = result_errors(candidate, baseline, cross_side['mismatches'])
    if errors:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
