import importlib.util
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from process_helpers import directory_link, native_user_directory, project_heartbeat

from scripts.ci import docker_release as release

# Daily benchmark

# Daily benchmark comparison: fixed #180 scale, notify only past the threshold.


ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / 'scripts/nightly/benchmark.json'
SCRIPT = ROOT / 'scripts/nightly/daily_benchmark.py'

spec = importlib.util.spec_from_file_location('daily_benchmark', SCRIPT)
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)

NOW = datetime(2026, 11, 8, 18, 0, tzinfo=timezone.utc)


def config():
    return bench.load_config(CONFIG)


def storage(snapshot=40, open_ms=38, listing=120, read=35, trash=12):
    return {
        'cold-open': {'ok': True, 'data': {'snapshot': snapshot, 'open': open_ms}},
        'catalog': {'ok': True, 'data': {'list_projects_first': listing}},
        'delete': {'ok': True, 'data': {'client_snapshot': read, 'trash': trash}},
    }


def ui(node=14, pan=11, render_ms=900, passed=True):
    return {
        'drag': {'node': {'frameP95': node}, 'pan': {'frameP95': pan}},
        'render': {'passed': passed, 'renderMs': render_ms},
    }


def previous(metrics, recorded_at='2026-11-07T18:00:00Z'):
    return {'version': 1, 'sha': 'prev', 'runId': 9, 'recordedAt': recorded_at, 'metrics': metrics}


def report(storage_results, *, previous_payload=None, sample=None, ui_required=False, ui_error=None):
    return bench.build_report(
        config(), storage_results, sample, previous_payload,
        sha='abc', run_id=7, now=NOW, ui_required=ui_required, ui_error=ui_error)


@pytest.mark.cpu
def test_fixed_scenario_matches_canvas_acceptance_scale():
    loaded = config()
    assert loaded['storage']['cold-open'] == {'commits': 600, 'nodes': 200, 'projects': 0}
    assert loaded['storage']['catalog'] == {'commits': 0, 'nodes': 3, 'projects': 200}
    assert loaded['storage']['delete'] == {'commits': 600, 'nodes': 200, 'projects': 0}
    assert loaded['regressionRatio'] == 1.5
    assert loaded['reference'] == 'baseline-else-previous'
    assert loaded['baseline']['metrics'] == {}


@pytest.mark.cpu
def test_within_threshold_records_yesterday_without_notifying():
    check_within_threshold_records_yesterday_without_notifying()
    check_recent_rerun_is_labeled_previous_not_yesterday()
    check_regression_uses_baseline_when_seeded_and_still_reports_yesterday()
    check_render_probe_failure_is_not_a_benchmark_regression()


def check_within_threshold_records_yesterday_without_notifying():
    prior = previous({
        'storage.coldOpen.snapshot': 42, 'storage.coldOpen.open': 40,
        'storage.catalog.listFirst': 110, 'storage.delete.clientSnapshot': 36,
        'storage.delete.trash': 13, 'ui.drag.node.frameP95': 15, 'ui.drag.pan.frameP95': 12,
    })
    result = report(storage(), previous_payload=prior, sample=ui())
    assert result['notify'] is False
    assert result['regressions'] == []
    assert result['comparison']['previous']['label'] == 'yesterday'
    assert 'within threshold' in result['summary']
    assert 'baseline unseeded' in result['summary']
    assert '-5%/-5% vs yesterday' in result['summary']
    assert '\n' not in result['summary']
    assert result['samples']['ui']['render']['renderMs'] == 900


def check_recent_rerun_is_labeled_previous_not_yesterday():
    prior = previous({'storage.coldOpen.snapshot': 40}, recorded_at='2026-11-08T12:00:00Z')
    result = report(storage(), previous_payload=prior, sample=ui())
    assert result['comparison']['previous']['label'] == 'previous'
    assert 'vs previous' in result['summary']


def check_regression_uses_baseline_when_seeded_and_still_reports_yesterday():
    loaded = config()
    loaded['baseline']['metrics'] = {'storage.coldOpen.snapshot': 100}
    prior = previous({'storage.coldOpen.snapshot': 390})
    quiet = report(storage(snapshot=120), previous_payload=prior, sample=ui())
    built = bench.build_report(
        loaded, storage(snapshot=400), ui(), prior,
        sha='abc', run_id=7, now=NOW, ui_required=False, ui_error=None)
    assert quiet['notify'] is False
    assert built['notify'] is True
    assert built['regressions'] == ['storage.coldOpen.snapshot']
    assert 'vs yesterday' in built['summary']
    assert 'vs baseline' in built['summary']
    assert built['comparison']['metrics']['storage.coldOpen.snapshot']['reference'] == 'baseline'


@pytest.mark.cpu
def test_ratio_alone_under_min_delta_does_not_notify():
    check_ratio_alone_under_min_delta_does_not_notify()
    check_no_previous_and_unseeded_baseline_does_not_notify()
    check_incomparable_previous_artifact_is_ignored()


def check_ratio_alone_under_min_delta_does_not_notify():
    loaded = config()
    loaded['baseline']['metrics'] = {
        'storage.coldOpen.snapshot': 100, 'storage.coldOpen.open': 100,
        'storage.catalog.listFirst': 100, 'storage.delete.clientSnapshot': 100,
        'storage.delete.trash': 20, 'ui.drag.node.frameP95': 10, 'ui.drag.pan.frameP95': 10,
    }
    # 1.6× snapshot but only +60 ms, under the 100 ms storage floor.
    result = bench.build_report(
        loaded, storage(snapshot=160, open_ms=100, listing=100, read=100, trash=20),
        ui(node=10, pan=10), None,
        sha='abc', run_id=7, now=NOW, ui_required=False, ui_error=None)
    assert result['notify'] is False
    assert result['regressions'] == []


def check_no_previous_and_unseeded_baseline_does_not_notify():
    result = report(storage(), sample=ui())
    assert result['notify'] is False
    assert result['summary'].count('no yesterday') == 1
    assert 'baseline unseeded' in result['summary']
    assert result['comparison']['baselineSeeded'] is False


@pytest.mark.cpu
def test_storage_scenario_failure_notifies_even_without_a_slower_metric():
    broken = storage()
    broken['catalog'] = {'ok': False, 'error': 'disk full'}
    result = report(broken, sample=ui())
    assert result['notify'] is True
    assert 'SUITE catalog' in result['summary']
    assert result['errors'] == [{'scenario': 'catalog', 'message': 'disk full'}]


@pytest.mark.cpu
def test_missing_ui_sample_is_advisory_until_the_lane_requires_it():
    check_missing_ui_sample_is_advisory_until_the_lane_requires_it()
    check_empty_ui_sample_is_incomplete_when_the_lane_requires_it()
    check_storage_sample_missing_a_required_field_is_incomplete()
    check_partial_ui_sample_stays_advisory_while_the_lane_is_optional()


def check_missing_ui_sample_is_advisory_until_the_lane_requires_it():
    optional = report(storage(), ui_error='perf file missing')
    required = report(storage(), ui_required=True, ui_error='perf file missing')
    assert optional['notify'] is False
    assert 'drag p95 unavailable' in optional['summary']
    assert required['notify'] is True
    assert 'SUITE ui sample missing' in required['summary']


def check_empty_ui_sample_is_incomplete_when_the_lane_requires_it():
    # The artifact parsed, so ui is not None, but it carries no frame sample.
    empty = {'drag': {}, 'render': {}}
    optional = report(storage(), sample=empty)
    required = report(storage(), sample=empty, ui_required=True)
    assert optional['notify'] is False
    assert required['notify'] is True
    assert required['incomplete'] == ['ui.drag.node.frameP95', 'ui.drag.pan.frameP95']
    assert 'INCOMPLETE ui.drag.node.frameP95,ui.drag.pan.frameP95' in required['summary']
    assert 'within threshold' not in required['summary']


def check_storage_sample_missing_a_required_field_is_incomplete():
    partial = storage()
    del partial['cold-open']['data']['open']
    result = report(partial, sample=ui())
    assert result['notify'] is True
    assert result['incomplete'] == ['storage.coldOpen.open']
    assert 'INCOMPLETE storage.coldOpen.open' in result['summary']
    # The clause still shows the gap, but the run is no longer reported quiet.
    assert 'FAILED' in result['summary']
    assert 'within threshold' not in result['summary']


def check_partial_ui_sample_stays_advisory_while_the_lane_is_optional():
    partial = {'drag': {'node': {'frameP95': 14}}, 'render': {}}
    result = report(storage(), sample=partial)
    assert result['notify'] is False
    assert result['incomplete'] == []
    assert result['missing'] == ['ui.drag.pan.frameP95']
    assert 'within threshold' in result['summary']


def check_render_probe_failure_is_not_a_benchmark_regression():
    result = report(storage(), sample=ui(passed=False))
    assert result['notify'] is False
    assert result['samples']['ui']['render']['passed'] is False
    assert result['regressions'] == []


def check_incomparable_previous_artifact_is_ignored():
    result = report(storage(), previous_payload={'version': 2, 'metrics': {}}, sample=ui())
    assert result['notify'] is False
    assert result['comparison']['previous']['ignored'] == 'previous artifact version is not comparable'
    assert 'no yesterday' in result['summary']


@pytest.mark.cpu
def test_zero_reference_regresses_only_past_the_absolute_floor():
    prior = previous({'ui.drag.node.frameP95': 0, 'ui.drag.pan.frameP95': 11})
    under = report(storage(), previous_payload=prior, sample=ui(node=40, pan=11))
    over = report(storage(), previous_payload=prior, sample=ui(node=80, pan=11))
    assert under['notify'] is False
    assert over['regressions'] == ['ui.drag.node.frameP95']
    assert over['notify'] is True


@pytest.mark.cpu
@pytest.mark.merge
def test_storage_bench_emits_the_fields_the_suite_tracks():
    loaded = config()
    tiny = {
        'cold-open': {'commits': 2, 'nodes': 2, 'projects': 0},
        'catalog': {'commits': 0, 'nodes': 2, 'projects': 2},
        'delete': {'commits': 2, 'nodes': 2, 'projects': 0},
    }
    ran = {}
    for metric in loaded['metrics']:
        if metric['source'] != 'storage' or metric['scenario'] in ran:
            continue
        ran[metric['scenario']] = bench.run_scenario(metric['scenario'], tiny[metric['scenario']])
    for metric in loaded['metrics']:
        if metric['source'] != 'storage':
            continue
        result = ran[metric['scenario']]
        assert result['ok'], result
        assert metric['field'] in result['data']
        assert isinstance(result['data'][metric['field']], float)


@pytest.mark.cpu
def test_cli_exits_with_the_notify_bit_and_writes_one_line(tmp_path):
    prior_path = tmp_path / 'previous.json'
    prior_path.write_text(json.dumps(previous({
        'storage.coldOpen.snapshot': 40, 'storage.coldOpen.open': 38,
        'storage.catalog.listFirst': 120, 'storage.delete.clientSnapshot': 35,
        'storage.delete.trash': 12,
    })), encoding='utf-8')
    out = tmp_path / 'daily-benchmark.json'
    quiet = subprocess.run(
        [sys.executable, str(SCRIPT), '--storage', str(_write(tmp_path / 'quiet.json', storage())),
         '--previous', str(prior_path), '--out', str(out), '--sha', 'abc', '--run-id', '7',
         '--now', '2026-11-08T18:00:00Z'],
        check=False, capture_output=True, text=True)
    written = json.loads(out.read_text(encoding='utf-8'))
    assert quiet.returncode == 0
    assert quiet.stdout.strip() == written['summary']
    assert written['notify'] is False
    loud = subprocess.run(
        [sys.executable, str(SCRIPT), '--storage', str(_write(tmp_path / 'loud.json', storage(snapshot=4000))),
         '--previous', str(prior_path), '--out', str(out), '--sha', 'abc', '--run-id', '7',
         '--now', '2026-11-08T18:00:00Z'],
        check=False, capture_output=True, text=True)
    assert loud.returncode == 1
    assert json.loads(out.read_text(encoding='utf-8'))['notify'] is True


def _write(path, payload):
    path.write_text(json.dumps(payload), encoding='utf-8')
    return path


# Nightly perf artifact

# Nightly perf artifact layout: the daily benchmark must find this run's sample (#299).
#
# actions/upload-artifact roots an artifact at the least common ancestor of every
# uploaded path. Mixing the workspace-relative report with absolute /tmp profiles
# made that ancestor `/`, so the report landed at
# `home/runner/work/<repo>/<repo>/nightly-perf.json` inside the artifact while the
# consumer only looked for `nightly-perf/nightly-perf.json` and silently dropped
# the UI sample. These tests model that rooting rule against the workflow itself.


WORKFLOW = ROOT / '.github/workflows/nightly.yml'
WORKSPACE = '/home/runner/work/OpenDirector/OpenDirector'
RUNNER_TEMP = '/home/runner/work/_temp'


def load_jobs():
    return yaml.safe_load(WORKFLOW.read_text(encoding='utf-8'))['jobs']


def step(job, *, uses=None, name=None):
    for candidate in job['steps']:
        if uses and candidate.get('uses', '').startswith(uses):
            if name is None or candidate.get('with', {}).get('name') == name:
                return candidate
        if not uses and candidate.get('name') == name:
            return candidate
    raise AssertionError(f'step not found: uses={uses} name={name}')


@pytest.mark.cpu
@pytest.mark.skipif(sys.platform != "linux", reason="Exercises the GitHub-hosted Linux shell step")
@pytest.mark.parametrize(("event", "expected"), [("schedule", 57), ("workflow_dispatch", 58)])
def test_nightly_previous_trend_uses_scheduled_baseline_for_scheduled_runs(tmp_path, event, expected):
    run = step(load_jobs()["daily-benchmark"], name="Download the previous trend artifact")["run"]
    gh = """gh() {
      case "$2" in
        list)
          case " $* " in
            *" --branch main --event schedule "*) printf '56\\n57\\n' ;;
            *) printf '58\\n56\\n57\\n' ;;
          esac ;;
        download) [[ "$3" != 56 ]] ;;
        *) return 2 ;;
      esac
    }
    """
    result = subprocess.run(
        ["bash", "-c", gh + run.replace("${{ github.run_id }}", "59")],
        cwd=tmp_path,
        env=dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_REF_NAME="main", GITHUB_REPOSITORY="Org/Repo"),
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == f"previous run {expected}"


def resolve(path):
    path = path.replace('${{ runner.temp }}', RUNNER_TEMP).replace('$RUNNER_TEMP', RUNNER_TEMP)
    return path if path.startswith('/') else posixpath.join(WORKSPACE, path)


def static_prefix(pattern):
    """Directory part of a glob before its first wildcard, as upload-artifact sees it."""
    head = re.split(r'[*?\[]', pattern, maxsplit=1)[0]
    return head.rstrip('/') if head.endswith('/') or head == pattern else posixpath.dirname(head)


def artifact_root(paths):
    """upload-artifact v4 root: the least common ancestor of the search paths.

    A single directory path becomes the root itself; files and globs contribute
    their containing directory.
    """
    resolved = [resolve(p) for p in paths]
    if len(resolved) == 1 and not re.search(r'[*?\[]', resolved[0]) and not resolved[0].endswith('.json'):
        return resolved[0].rstrip('/')
    dirs = [static_prefix(p) if re.search(r'[*?\[]', p) else posixpath.dirname(p) for p in resolved]
    return posixpath.commonpath(dirs)


def upload_paths(job):
    upload = step(job, uses='actions/upload-artifact@', name='nightly-perf')
    return [line.strip() for line in upload['with']['path'].splitlines() if line.strip()]


def report_destination(job):
    """Where the render/drag step writes nightly-perf.json, workspace-resolved."""
    run = step(job, name='Render probe and drag performance')['run']
    match = re.search(r"'\{sha: \$sha.*?\}'\s*>\s*(\S+)", run, re.S)
    assert match, 'perf report write not found'
    return resolve(match.group(1).replace('"', ''))


def consumer_perf_path(job):
    run = step(job, name='Run the fixed suite and compare')['run']
    match = re.search(r'--perf (\S+)\)', run)
    assert match, 'consumer --perf argument not found'
    return match.group(1)


@pytest.mark.cpu
def test_report_is_at_the_artifact_root_where_the_benchmark_reads_it():
    check_report_is_at_the_artifact_root_where_the_benchmark_reads_it()
    check_profiles_ride_in_the_same_artifact_directory_not_absolute_tmp()


def check_report_is_at_the_artifact_root_where_the_benchmark_reads_it():
    jobs = load_jobs()
    producer = jobs['perf-outputs']
    root = artifact_root(upload_paths(producer))
    member = posixpath.relpath(report_destination(producer), root)
    assert not member.startswith('..'), f'report {member} is outside the uploaded tree'

    download = step(jobs['daily-benchmark'], uses='actions/download-artifact@', name='nightly-perf')
    expected = posixpath.join(download['with']['path'], member)
    assert consumer_perf_path(jobs['daily-benchmark']) == expected
    run = step(jobs['daily-benchmark'], name='Run the fixed suite and compare')['run']
    assert f'if [ -f {expected} ]' in run


def check_profiles_ride_in_the_same_artifact_directory_not_absolute_tmp():
    jobs = load_jobs()
    paths = upload_paths(jobs['perf-outputs'])
    assert all(not p.startswith('/tmp') for p in paths), paths
    root = artifact_root(paths)
    assert root not in ('/', '/home', WORKSPACE), f'artifact root too wide: {root}'
    prepare = ' '.join(s.get('run', '') for s in jobs['perf-outputs']['steps'])
    assert re.search(r'cpuprofile', prepare), 'profiles are no longer staged into the artifact'


@pytest.mark.cpu
def test_missing_sample_still_fails_a_required_ui_lane():
    run = step(load_jobs()['daily-benchmark'], name='Run the fixed suite and compare')['run']
    assert '--ui-required' in run
    assert "needs.perf-outputs.result }}\" = \"success\"" in run


@pytest.mark.cpu
def test_rooting_model_matches_upload_artifact():
    for paths, root in [
        (['nightly-perf.json', '/tmp/opendirector-drag-nightly-*.cpuprofile'], '/'),
        (['nightly-perf/'], f'{WORKSPACE}/nightly-perf'),
        (['nightly-perf/nightly-perf.json', 'nightly-perf/profiles/*.cpuprofile'], f'{WORKSPACE}/nightly-perf'),
    ]:
        assert artifact_root(paths) == root


# Process helpers

# Private native fixture setup preserves caller identity and permission bits.


@pytest.mark.cpu
def test_native_directory_uses_same_owner_and_is_idempotent(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    check_native_directory_uses_same_owner_and_is_idempotent(tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    check_native_directory_preserves_denials_and_parent(tmp_path)


def check_native_directory_uses_same_owner_and_is_idempotent(tmp_path):
    before = tmp_path.stat()
    report = native_user_directory(tmp_path)
    assert tmp_path.stat().st_ino == before.st_ino
    if os.name == 'nt':
        assert report['owner'] in report['descriptor'].split('G:', 1)[0]
        assert native_user_directory(tmp_path) == report
    else:
        assert report is None
        assert stat.S_IMODE(tmp_path.stat().st_mode) == stat.S_IMODE(before.st_mode)


@pytest.mark.cpu
def test_native_directory_refuses_nonempty_directory(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('case')
    check_native_directory_refuses_nonempty_directory(tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    check_native_directory_refuses_file(tmp_path)
    tmp_path = tmp_path_factory.mktemp('case')
    check_native_directory_refuses_alias(tmp_path)


def check_native_directory_refuses_nonempty_directory(tmp_path):
    sentinel = tmp_path / 'sentinel'; sentinel.write_bytes(b'keep')
    with pytest.raises(ValueError, match='empty'):
        native_user_directory(tmp_path)
    assert sentinel.read_bytes() == b'keep'


def check_native_directory_refuses_file(tmp_path):
    sentinel = tmp_path / 'sentinel'; sentinel.write_bytes(b'keep')
    with pytest.raises(ValueError, match='ordinary directory'):
        native_user_directory(sentinel)
    assert sentinel.read_bytes() == b'keep'


def check_native_directory_refuses_alias(tmp_path):
    target = tmp_path / 'target'; target.mkdir()
    alias = tmp_path / 'alias'; directory_link(alias, target)
    try:
        with pytest.raises(ValueError, match='ordinary directory'):
            native_user_directory(alias)
        assert target.is_dir() and list(target.iterdir()) == []
    finally:
        alias.rmdir() if os.name == 'nt' else alias.unlink()


def check_native_directory_preserves_denials_and_parent(tmp_path):
    if os.name == 'nt':
        import subprocess
        parent_before = subprocess.check_output(['icacls.exe', str(tmp_path.parent)])
        subprocess.run(['icacls.exe', str(tmp_path), '/deny', '*S-1-1-0:(DC)'], check=True, capture_output=True)
        before = subprocess.check_output(['icacls.exe', str(tmp_path)])
        report = native_user_directory(tmp_path)
        assert subprocess.check_output(['icacls.exe', str(tmp_path)]) == before
        assert '(D;' in report['descriptor'] and ';;;WD)' in report['descriptor']
        assert native_user_directory(tmp_path) == report
        assert subprocess.check_output(['icacls.exe', str(tmp_path.parent)]) == parent_before
    else:
        tmp_path.chmod(0o500)
        try:
            assert native_user_directory(tmp_path) is None
            assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o500
        finally:
            tmp_path.chmod(0o700)


@pytest.mark.cpu
def test_project_heartbeat_uses_one_existing_identity_and_stops():
    check_project_heartbeat_uses_one_existing_identity_and_stops()
    check_project_heartbeat_surfaces_a_refused_renewal()
    check_project_heartbeat_stops_when_the_stream_fails()


def check_project_heartbeat_uses_one_existing_identity_and_stops():
    import time
    from types import SimpleNamespace
    calls = []
    class Client:
        def put(self, path, json):
            calls.append((path, json))
            return SimpleNamespace(status_code=200, text='ok')
    with project_heartbeat(Client(), 'project', 'session', interval=.01) as result:
        deadline = time.monotonic() + 2
        while result['count'] < 2 and time.monotonic() < deadline: time.sleep(.01)
        assert result['count'] >= 2
    final = list(calls); time.sleep(.03)
    assert calls == final
    assert all(item == ('/api/creation/sessions/session', {'projectId': 'project'}) for item in calls)


def check_project_heartbeat_surfaces_a_refused_renewal():
    import time
    from types import SimpleNamespace
    calls = []
    class Client:
        def put(self, path, json):
            calls.append((path, json))
            return SimpleNamespace(status_code=200 if len(calls) == 1 else 409, text='locked')
    with pytest.raises(AssertionError, match='409'):
        with project_heartbeat(Client(), 'project', 'session', interval=.01) as result:
            deadline = time.monotonic() + 2
            while not result['failures'] and time.monotonic() < deadline: time.sleep(.01)
            assert result['failures']
    assert len(calls) == 2


def check_project_heartbeat_stops_when_the_stream_fails():
    import time
    from types import SimpleNamespace
    calls = []
    class Client:
        def put(self, path, json):
            calls.append((path, json))
            return SimpleNamespace(status_code=200, text='ok')
    with pytest.raises(RuntimeError, match='stream failed'):
        with project_heartbeat(Client(), 'project', 'session', interval=.01):
            raise RuntimeError('stream failed')
    final = list(calls); time.sleep(.03)
    assert calls == final


# Docker release

TAG = "v0.2.0"
SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
SOURCE_LABEL = "https://github.com/" + release.REPO
AMD64_DIGEST = "sha256:" + "1" * 64
ARM64_DIGEST = "sha256:" + "2" * 64
HEALTHCHECK = {"Test": ["CMD", "python", "-c", "pass"], "Interval": 15000000000, "Timeout": 5000000000}
BASE_CONFIG = {
    "User": "director",
    "WorkingDir": "/data",
    "Entrypoint": None,
    "Cmd": ["python", "-m", "opendirector_api.server", "--container"],
    "Env": ["HOME=/data", "OPENDIRECTOR_ROOT=/data"],
    "ExposedPorts": {"8000/tcp": {}},
    "Volumes": {"/data": {}},
    "StopSignal": "SIGTERM",
    "StopTimeout": 10,
    "Shell": ["/bin/sh", "-c"],
    "OnBuild": [],
    "ArgsEscaped": False,
}
SINGLE_MANIFEST = json.dumps({
    "schemaVersion": 2,
    "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
    "config": {"digest": "sha256:" + "3" * 64},
    "layers": [],
}).encode("utf-8")


def _index_bytes(platform_digests, *, attestation=False):
    manifests = [
        {
            "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
            "digest": digest_value,
            "size": 1000,
            "platform": dict(zip(("os", "architecture"), platform.split("/", 1))),
        }
        for platform, digest_value in platform_digests.items()
    ]
    if attestation:
        manifests.append({
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": "sha256:" + "9" * 64,
            "size": 500,
            "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
            "platform": {"os": "unknown", "architecture": "unknown"},
        })
    return json.dumps({
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": manifests,
    }).encode("utf-8")


def _config_payload(*, revision=SHA, healthcheck=HEALTHCHECK, overrides=None):
    config = {
        **BASE_CONFIG,
        "Labels": {
            "org.opencontainers.image.revision": revision,
            "org.opencontainers.image.source": SOURCE_LABEL,
        },
    }
    if healthcheck is not None:
        config["Healthcheck"] = healthcheck
    if overrides:
        config.update(overrides)
    return config


def _image_inspect(arch, layers, *, revision=SHA, healthcheck=HEALTHCHECK, overrides=None):
    config = _config_payload(revision=revision, healthcheck=healthcheck, overrides=overrides)
    return json.dumps([{"Id": "tested", "Os": "linux", "Architecture": arch, "Config": config, "RootFS": {"Layers": layers}}])


def _write_oci_arch(layout, arch, layers, *, healthcheck=HEALTHCHECK, overrides=None):
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True, exist_ok=True)
    inner = _config_payload(healthcheck=healthcheck, overrides=overrides)
    inner.pop("Entrypoint", None)
    cfg = json.dumps({"os": "linux", "architecture": arch, "config": inner, "rootfs": {"type": "layers", "diff_ids": layers}}).encode("utf-8")
    cfg_digest = release.sha256_digest(cfg)
    (blobs / cfg_digest.split(":", 1)[1]).write_bytes(cfg)
    manifest = json.dumps({
        "schemaVersion": 2,
        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
        "config": {"mediaType": "application/vnd.docker.container.image.v1+json", "digest": cfg_digest, "size": len(cfg)},
        "layers": [],
    }).encode("utf-8")
    manifest_digest = release.sha256_digest(manifest)
    (blobs / manifest_digest.split(":", 1)[1]).write_bytes(manifest)
    index_path = layout / "index.json"
    existing = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else {
        "schemaVersion": 2,
        "manifests": [],
    }
    existing["manifests"] = [
        item for item in existing["manifests"]
        if (item.get("annotations") or {}).get("org.opencontainers.image.ref.name") != arch
    ]
    existing["manifests"].append({
        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
        "digest": manifest_digest,
        "size": len(manifest),
        "annotations": {"org.opencontainers.image.ref.name": arch},
    })
    (layout / "oci-layout").write_text(json.dumps({"imageLayoutVersion": "1.0.0"}), encoding="utf-8")
    index_path.write_text(json.dumps(existing), encoding="utf-8")
    return manifest_digest


def _git_files_stub(compose_source, *, legacy=False):
    script = 'IMAGE = "x"\n' if legacy else "RUNNERS = {'linux/amd64': 'ubuntu-latest', 'linux/arm64': 'ubuntu-24.04-arm'}\n"
    return {"docker-compose.yml": compose_source, "scripts/ci/docker_release.py": script}


def test_template_and_permissions():
    config = yaml.safe_load(release.template(TAG))
    service = config["services"]["opendirector"]
    assert release.IMAGE + ":" + TAG in service["image"]
    assert "build" not in service and "pull_policy" not in service
    assert service["read_only"] and service["ports"][0].startswith("127.0.0.1:")
    workflows = Path(".github/workflows")
    smoke = yaml.safe_load((workflows / "docker-smoke.yml").read_text(encoding="utf-8"))
    assert smoke["permissions"] == {"contents": "read"}
    assert "docker-compose.yml" in smoke[True]["pull_request"]["paths"]
    assert smoke["jobs"]["smoke"]["strategy"]["fail-fast"] is False
    assert {(item["platform"], item["runner"]) for item in smoke["jobs"]["smoke"]["strategy"]["matrix"]["include"]} == {
        ("linux/amd64", "ubuntu-latest"),
        ("linux/arm64", "ubuntu-24.04-arm"),
    }
    publish_wf = yaml.safe_load((workflows / "docker-release.yml").read_text(encoding="utf-8"))
    assert set(publish_wf[True]) == {"release", "workflow_dispatch"}
    assert publish_wf[True]["release"]["types"] == ["published"]
    assert publish_wf["concurrency"] == {"group": "docker-release-ghcr", "cancel-in-progress": False}
    assert publish_wf["jobs"]["prepare"]["permissions"] == {"contents": "read", "packages": "read"}
    assert "ThinkFlowLab/OpenDirector" in publish_wf["jobs"]["prepare"]["if"]
    assert publish_wf["jobs"]["prepare"]["outputs"]["orchestrator_sha"] == "${{ steps.plan.outputs.orchestrator_sha }}"
    assert publish_wf["jobs"]["prepare"]["steps"][0]["with"]["ref"] == "main"
    build_job = publish_wf["jobs"]["build"]
    assert build_job["needs"] == "prepare"
    assert build_job["permissions"] == {"contents": "read", "packages": "read"}
    assert build_job["steps"][0]["with"]["ref"] == "${{ needs.prepare.outputs.orchestrator_sha }}"
    assert build_job["strategy"]["matrix"] == "${{ fromJson(needs.prepare.outputs.matrix) }}"
    build_step = next(s for s in build_job["steps"] if s.get("name") == "Build and smoke test native image")
    assert "${{" not in build_step["run"]
    assert build_step["env"]["PLATFORM"] == "${{ matrix.platform }}"
    assert build_step["env"]["EXISTING_DIGEST"] == "${{ matrix.existing_digest }}"
    assert publish_wf["jobs"]["publish"]["needs"] == ["prepare", "build"]
    assert publish_wf["jobs"]["publish"]["permissions"] == {"packages": "write", "contents": "write"}
    assert publish_wf["jobs"]["publish"]["steps"][0]["with"]["ref"] == "${{ needs.prepare.outputs.orchestrator_sha }}"
    assert "ThinkFlowLab/OpenDirector" in publish_wf["jobs"]["publish"]["if"]
    assert "success()" in publish_wf["jobs"]["publish"]["if"]
    smoke_script = Path("scripts/ci/docker_smoke.sh").read_text(encoding="utf-8")
    assert "source=$readonly_volume,destination=/data,readonly" in smoke_script
    assert "type=volume,destination=/data,readonly" not in smoke_script
    with pytest.raises(ValueError):
        release.template("v0.2.0/other")


def test_verify_release_template_preserves_trailing_newline_from_real_git(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    download = tmp_path / "download"
    repo.mkdir()
    download.mkdir()
    compose = Path("docker-compose.yml").read_bytes().decode("utf-8")
    assert compose.endswith("\n") and "\r\n" not in compose
    (repo / "docker-compose.yml").write_bytes(compose.encode("utf-8"))
    env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
           "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "docker-compose.yml"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, env=env, check=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    monkeypatch.chdir(repo)
    pinned = release.template(TAG, source=compose)
    monkeypatch.setattr(
        release, "run",
        lambda *args, **kwargs: (download / "docker-compose.yml").write_bytes(pinned.encode("utf-8")),
    )
    release.verify_release_template(TAG, revision, download)
    for mutated in (pinned.rstrip("\n"), pinned.replace("\n", "\r\n")):
        monkeypatch.setattr(
            release, "run",
            lambda *args, text=mutated, **kwargs: (download / "docker-compose.yml").write_bytes(text.encode("utf-8")),
        )
        with pytest.raises(ValueError, match="Release template differs"):
            release.verify_release_template(TAG, revision, download)


def test_registry_errors_are_not_missing_tags(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1, stderr=b"access denied"))
    with pytest.raises(RuntimeError, match="access denied"):
        release.digest("example.invalid/app:v1")


def test_supported_platforms_and_manifest_parsing(monkeypatch):
    monkeypatch.setattr(
        release, "git_file",
        lambda rev, path: "RUNNERS = {'linux/amd64': 'ubuntu-latest', 'linux/arm64': 'ubuntu-24.04-arm'}\n",
    )
    assert release.supported_platforms(SHA) == ("linux/amd64", "linux/arm64")
    monkeypatch.setattr(release, "git_file", lambda rev, path: 'IMAGE = "ghcr.io/thinkflowlab/opendirector"\n')
    assert release.supported_platforms(SHA) == ("linux/amd64",)

    assert release.manifest_platforms(
        release.IMAGE + "@sha256:x", _index_bytes({"linux/amd64": AMD64_DIGEST, "linux/arm64": ARM64_DIGEST}),
    ) == {"linux/amd64": AMD64_DIGEST, "linux/arm64": ARM64_DIGEST}
    assert release.manifest_platforms(
        release.IMAGE + "@sha256:x", _index_bytes({"linux/amd64": AMD64_DIGEST}, attestation=True),
    ) == {"linux/amd64": AMD64_DIGEST}
    with pytest.raises(ValueError, match="Invalid manifest index entry"):
        release.manifest_platforms(release.IMAGE + "@sha256:x", _index_bytes({"linux/amd64": "sha256:not-hex"}))
    monkeypatch.setattr(release, "output", lambda *a: json.dumps({"os": "linux", "architecture": "amd64"}))
    assert release.manifest_platforms(release.IMAGE + "@sha256:x", SINGLE_MANIFEST) == {
        "linux/amd64": release.sha256_digest(SINGLE_MANIFEST),
    }


def test_prepare_and_build(tmp_path_factory):
    compose_source = Path("docker-compose.yml").read_bytes().decode("utf-8")
    prepare_cases = [
        ("multi-fresh", False, None),
        ("multi-recovery", False, _index_bytes({"linux/amd64": AMD64_DIGEST, "linux/arm64": ARM64_DIGEST})),
        ("legacy-fresh", True, None),
        ("legacy-index", True, _index_bytes({"linux/amd64": AMD64_DIGEST}, attestation=True)),
        ("legacy-single", True, SINGLE_MANIFEST),
        ("multi-missing-arm64", False, _index_bytes({"linux/amd64": AMD64_DIGEST}, attestation=True)),
    ]
    for case, is_legacy, raw in prepare_cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp(case)
            git_files = _git_files_stub(compose_source, legacy=is_legacy)
            before = release.sha256_digest(raw) if raw is not None else ""

            orchestrator_sha = "f" * 40
            run_calls = []

            def output(*args):
                if args == ("git", "rev-parse", "HEAD"):
                    return orchestrator_sha
                if args[:2] == ("git", "rev-parse"):
                    return SHA
                if args[0] == "gh":
                    body = f"<!-- docker-digest: {before} -->" if before and case != "multi-missing-arm64" else ""
                    return json.dumps({"id": 12, "tag_name": TAG, "draft": False, "prerelease": False, "body": body})
                if args[:3] == ("skopeo", "inspect", "--config"):
                    return json.dumps({"os": "linux", "architecture": "amd64"})
                raise AssertionError(args)

            def run(*args, **kwargs):
                run_calls.append(args)
                if args[:3] == ("gh", "release", "download"):
                    (tmp_path / "docker-compose.yml").write_bytes(
                        release.template(TAG, source=compose_source).encode("utf-8"),
                    )

            monkeypatch.setattr(release, "git_file", lambda rev, path: git_files[path])
            monkeypatch.setattr(release, "output", output)
            monkeypatch.setattr(release, "run", run)
            monkeypatch.setattr(release, "inspect_raw", lambda ref, anonymous=False: raw if ref.endswith(TAG) else None)
            if case == "multi-missing-arm64":
                with pytest.raises(ValueError, match="platforms mismatch"):
                    release.prepare(TAG, tmp_path)
                continue
            plan = release.prepare(TAG, tmp_path)
            assert set(plan) == {"orchestrator_sha", "revision", "before", "release_id", "recorded", "matrix"}
            assert (plan["orchestrator_sha"], plan["revision"], plan["before"], plan["release_id"]) == (
                orchestrator_sha, SHA, before, "12",
            )
            assert ("git", "merge-base", "--is-ancestor", SHA, "HEAD") in run_calls
            assert plan["recorded"] == (before if before else "")
            rows = plan["matrix"]["include"]
            expected_runners = ["ubuntu-latest"] if is_legacy else ["ubuntu-latest", "ubuntu-24.04-arm"]
            assert [r["runner"] for r in rows] == expected_runners
            if case == "multi-recovery":
                assert [r["existing_digest"] for r in rows] == [AMD64_DIGEST, ARM64_DIGEST]
            elif case == "legacy-single":
                assert rows[0]["existing_digest"] == before
            elif case == "legacy-index":
                assert rows[0]["existing_digest"] == AMD64_DIGEST
            else:
                assert all(r["existing_digest"] == "" for r in rows)

    for case in ["fresh-arm64", "recovery-amd64", "smoke-failure", "wrong-revision", "wrong-arch", "missing-healthcheck"]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp(case)
            platform = "linux/arm64" if case == "fresh-arm64" else "linux/amd64"
            arch = platform.split("/", 1)[1]
            existing = "sha256:" + "5" * 64 if case == "recovery-amd64" else None
            src, out = tmp_path / "src", tmp_path / "out"
            src.mkdir()
            calls = []

            def run_build(*args, **kwargs):
                calls.append((args, kwargs.get("cwd")))
                if args[0] == "env" and case == "smoke-failure":
                    raise ValueError("smoke failed")
                if args[:2] == ("docker", "save"):
                    Path(args[3]).write_bytes(b"tar")

            monkeypatch.setattr(
                release, "output",
                lambda *a: _image_inspect(
                    "arm64" if case == "wrong-arch" else arch,
                    [f"sha256:layer-{arch}"],
                    revision="wrong" if case == "wrong-revision" else SHA,
                    healthcheck=None if case == "missing-healthcheck" else HEALTHCHECK,
                ),
            )
            monkeypatch.setattr(release, "run", run_build)
            if case in {"smoke-failure", "wrong-revision", "wrong-arch", "missing-healthcheck"}:
                with pytest.raises(ValueError):
                    release.build(TAG, platform, SHA, src, out, existing_digest=existing)
                assert not (out / f"receipt-{arch}.json").exists()
                continue
            receipt = release.build(TAG, platform, SHA, src, out, existing_digest=existing)
            assert receipt == {
                "platform": platform,
                "revision": SHA,
                "rootfs_layers": [f"sha256:layer-{arch}"],
                "runtime_config": release._runtime_config(_config_payload()),
                "existing_digest": existing,
            }
            assert (out / f"image-{arch}.tar").is_file() == (existing is None)
            assert any(c[:3] == ("docker", "pull", "--platform") for c, _ in calls) == (existing is not None)
            smoke_calls = [(c, cwd) for c, cwd in calls if c[0] == "env"]
            assert smoke_calls == [(
                ("env", "-u", "GH_TOKEN", f"OPENDIRECTOR_IMAGE=opendirector:release-test-{arch}",
                 "bash", str(Path("scripts/ci/docker_smoke.sh").resolve())),
                src,
            )]


def test_publication(tmp_path_factory):
    compose_source = Path("docker-compose.yml").read_bytes().decode("utf-8")
    layers_by_arch = {"amd64": ["sha256:" + "c" * 64], "arm64": ["sha256:" + "d" * 64]}
    for case in [
        "stable", "draft", "prerelease", "older", "interrupted", "idempotent-rerun",
        "legacy-recovery", "mismatch", "replaced-during-build", "digest-removed-during-build",
        "digest-removed-during-verify", "tag-changed-during-pull",
        "missing-receipt", "tampered-layers", "dropped-healthcheck",
        "tampered-archive-user", "tampered-archive-cmd", "tampered-archive-stopsignal",
        "tampered-pulled-user", "tampered-pulled-cmd", "tampered-pulled-stopsignal", "anon-mismatch",
    ]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp(case)
            artifacts, work = tmp_path / "artifacts", tmp_path / "work"
            artifacts.mkdir()
            work.mkdir()
            is_legacy = case == "legacy-recovery"
            is_recovery = case in {
                "interrupted", "idempotent-rerun", "legacy-recovery", "mismatch",
                "digest-removed-during-build", "digest-removed-during-verify",
            }
            platforms = ("linux/amd64",) if is_legacy else ("linux/amd64", "linux/arm64")
            arch_digests = {"linux/amd64": AMD64_DIGEST, "linux/arm64": ARM64_DIGEST}
            ref = release.IMAGE + ":" + TAG
            registry = {}
            before = None
            if is_recovery:
                raw = _index_bytes(
                    {"linux/amd64": AMD64_DIGEST} if is_legacy else arch_digests, attestation=is_legacy,
                )
                before = release.sha256_digest(raw)
                registry[ref] = registry[release.IMAGE + "@" + before] = raw
            for platform in platforms:
                arch = platform.split("/", 1)[1]
                if case == "missing-receipt" and arch == "arm64":
                    continue
                (artifacts / f"receipt-{arch}.json").write_text(json.dumps({
                    "platform": platform,
                    "revision": SHA,
                    "rootfs_layers": layers_by_arch[arch],
                    "runtime_config": release._runtime_config(_config_payload()),
                    "existing_digest": arch_digests[platform] if is_recovery else None,
                }), encoding="utf-8")
                if not is_recovery:
                    (artifacts / f"image-{arch}.tar").write_bytes(b"tar")

            body = "Maintainer edit during smoke"
            if case == "mismatch":
                body = "<!-- docker-digest: different -->"
            elif case in {"idempotent-rerun", "digest-removed-during-verify"}:
                body = f"Existing notes\n<!-- docker-digest: {before} -->\n"
            current = {
                "id": 13 if case == "replaced-during-build" else 12, "tag_name": TAG, "draft": case == "draft",
                "prerelease": case == "prerelease", "body": body,
            }
            initial_recorded = before if case in {"idempotent-rerun", "digest-removed-during-build"} else None
            versions = [current, dict(current, tag_name="v0.10.0" if case == "older" else "v0.1.9")]
            git_files = _git_files_stub(compose_source, legacy=is_legacy)
            calls, pulled_platforms, anon_targets = [], [], []
            digest_to_platform = {d: p for p, d in arch_digests.items()}

            def inspect_raw(target, *, anonymous=False):
                if anonymous:
                    anon_targets.append(target)
                raw_value = registry.get(target)
                if anonymous and case == "anon-mismatch" and raw_value is not None:
                    return b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[]}'
                return raw_value

            def output(*args):
                if args[0] == "gh":
                    return json.dumps([versions]) if "--paginate" in args else json.dumps(current)
                if args[:3] == ("docker", "image", "inspect"):
                    arch = digest_to_platform[args[3].split("@", 1)[1]].split("/", 1)[1]
                    overrides = None
                    if arch == "arm64" and case == "tampered-pulled-user":
                        overrides = {"User": "root"}
                    elif arch == "arm64" and case == "tampered-pulled-cmd":
                        overrides = {"Cmd": ["sh"]}
                    elif arch == "arm64" and case == "tampered-pulled-stopsignal":
                        overrides = {"StopSignal": "SIGKILL"}
                    return _image_inspect(arch, layers_by_arch[arch], overrides=overrides)
                raise AssertionError(args)

            def run(*args, **kwargs):
                calls.append(args)
                if args[:3] == ("gh", "release", "download"):
                    (work / "docker-compose.yml").write_bytes(
                        release.template(TAG, source=compose_source).encode("utf-8"),
                    )
                elif args[:2] == ("skopeo", "copy") and args[-1].startswith("oci:"):
                    assert args[2:4] == ("--format", "v2s2")
                    layout_str, arch = args[-1][len("oci:"):].rsplit(":", 1)
                    layers = ["sha256:tampered"] if case == "tampered-layers" and arch == "arm64" else layers_by_arch[arch]
                    hc = None if case == "dropped-healthcheck" and arch == "arm64" else HEALTHCHECK
                    overrides = None
                    if arch == "arm64" and case == "tampered-archive-user":
                        overrides = {"User": "root"}
                    elif arch == "arm64" and case == "tampered-archive-cmd":
                        overrides = {"Cmd": ["sh"]}
                    elif arch == "arm64" and case == "tampered-archive-stopsignal":
                        overrides = {"StopSignal": "SIGKILL"}
                    digest_to_platform[
                        _write_oci_arch(Path(layout_str), arch, layers, healthcheck=hc, overrides=overrides)
                    ] = f"linux/{arch}"
                elif args[:2] == ("skopeo", "copy") and args[-1] == "docker://" + ref:
                    layout_str, ref_name = args[-2][len("oci:"):].rsplit(":", 1)
                    layout_dir = Path(layout_str)
                    entry = next(
                        item for item in json.loads((layout_dir / "index.json").read_text(encoding="utf-8"))["manifests"]
                        if (item.get("annotations") or {}).get("org.opencontainers.image.ref.name") == ref_name
                    )
                    blob = (layout_dir / "blobs" / "sha256" / entry["digest"].split(":", 1)[1]).read_bytes()
                    registry[ref] = registry[release.IMAGE + "@" + entry["digest"]] = blob
                elif args[:2] == ("skopeo", "copy") and args[-1] == "docker://" + release.IMAGE + ":latest":
                    registry[release.IMAGE + ":latest"] = registry[args[-2][len("docker://"):]]
                elif args[:2] == ("docker", "--config"):
                    pulled_platforms.append(args[args.index("--platform") + 1])
                    if case == "digest-removed-during-verify":
                        current["body"] = "Notes edited without digest marker"
                    elif case == "tag-changed-during-pull":
                        registry[ref] = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[]}'
                elif "PATCH" in args:
                    current.update(json.loads(Path(args[-1]).read_text(encoding="utf-8")))

            monkeypatch.setattr(release, "git_file", lambda rev, path: git_files[path])
            monkeypatch.setattr(release, "inspect_raw", inspect_raw)
            monkeypatch.setattr(release, "output", output)
            monkeypatch.setattr(release, "run", run)

            if case in {
                "draft", "mismatch", "replaced-during-build", "digest-removed-during-build",
                "digest-removed-during-verify", "tag-changed-during-pull",
                "missing-receipt", "tampered-layers", "dropped-healthcheck",
                "tampered-archive-user", "tampered-archive-cmd", "tampered-archive-stopsignal",
                "tampered-pulled-user", "tampered-pulled-cmd", "tampered-pulled-stopsignal", "anon-mismatch",
            }:
                with pytest.raises(ValueError):
                    release.publish(
                        TAG, SHA, artifacts, work,
                        before=before, release_id=12, initial_recorded=initial_recorded,
                    )
                if case in {
                    "replaced-during-build", "digest-removed-during-build",
                    "tampered-layers", "dropped-healthcheck",
                    "tampered-archive-user", "tampered-archive-cmd", "tampered-archive-stopsignal",
                }:
                    assert not any(c[:2] == ("skopeo", "copy") and c[-1].startswith("docker://") for c in calls)
                assert not any("PATCH" in c for c in calls)
                assert release.IMAGE + ":latest" not in registry
                continue

            release.publish(
                TAG, SHA, artifacts, work,
                before=before, release_id=12, initial_recorded=initial_recorded,
            )
            assert any(c[:2] == ("skopeo", "copy") and c[-1] == "docker://" + ref for c in calls) == (not is_recovery)
            assert (release.IMAGE + ":latest" in registry) == (
                case in {"stable", "interrupted", "idempotent-rerun", "legacy-recovery"}
            )
            assert pulled_platforms == list(platforms)
            assert anon_targets == [ref, ref]
            final_digest = release.sha256_digest(registry[ref])
            assert final_digest in current["body"]
            if is_recovery:
                assert final_digest == before
            if case == "idempotent-rerun":
                assert not any("PATCH" in c for c in calls)
            else:
                heading = "### Docker (linux/amd64)\n" if is_legacy else "### Docker (linux/amd64, linux/arm64)\n"
                assert heading in current["body"]


def test_notes_conflict_and_recovery(tmp_path_factory):
    for case in ["before", "after", "replaced", "removed", "mismatch", "retry"]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp('case')
            check_notes_conflict_and_recovery(tmp_path, monkeypatch, case)


def check_notes_conflict_and_recovery(tmp_path, monkeypatch, case):
    marker = f"<!-- docker-digest: {DIGEST} -->"
    initial = {"id": 12, "body": marker if case in {"retry", "removed"} else ""}
    latest = dict(initial, body="Edited notes")
    if case == "replaced":
        latest["id"] += 1
    if case in {"retry", "mismatch"}:
        latest["body"] += marker if case == "retry" else "<!-- docker-digest: other -->"
    changed = dict(latest, body="Another edit")
    reads = iter([latest, changed if case == "before" else latest, changed])
    writes = []
    monkeypatch.setattr(release, "read_release", lambda tag: next(reads))
    monkeypatch.setattr(release, "run", lambda *args: writes.append(args))
    if case == "retry":
        assert release.record_digest(TAG, initial, DIGEST, tmp_path) == latest
    else:
        with pytest.raises(ValueError):
            release.record_digest(TAG, initial, DIGEST, tmp_path)
    assert len(writes) == int(case == "after")


def test_workspace_identity_and_upgrade(tmp_path, monkeypatch):
    from opendirector_api.server import check_workspace, register_workspace

    workspace = tmp_path / "workspace"
    guard = tmp_path / "guard"
    workspace.mkdir()
    guard.mkdir()
    monkeypatch.setattr(Path, "is_mount", lambda path: path in {workspace, guard})
    with pytest.raises(ValueError, match="Missing catalog"):
        check_workspace(workspace, guard, True)
    check_workspace(workspace, guard, False)
    assert not any(workspace.iterdir()) and not any(guard.iterdir())
    check_workspace(workspace, guard, False)
    catalog = workspace / ".opendirector/catalog.sqlite3"
    catalog.parent.mkdir()
    catalog.touch()
    register_workspace(workspace, guard)
    check_workspace(workspace, guard, True)
    (workspace / ".opendirector-volume").unlink()
    with pytest.raises(ValueError, match="Workspace changed"):
        check_workspace(workspace, guard, False)
    assert not (workspace / ".opendirector-volume").exists()
