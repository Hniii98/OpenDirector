import ast
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.cpu, pytest.mark.ready]


# CI scope

# Exercise the actual Git range: skips must never hide code or unknown scope.


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / 'scripts/ci/select_checks.py'
spec = importlib.util.spec_from_file_location('check_scope', SCRIPT)
scope = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scope)


def git(repo, *args):
    return subprocess.check_output(
        ['git', '-c', 'user.name=CI test', '-c', 'user.email=ci@example.invalid', *args],
        cwd=repo, stderr=subprocess.DEVNULL,
    ).decode('utf-8').strip()


def make_repository_case(tmp_path):
    git(tmp_path, 'init', '-q')
    for name in ['README.md', 'src/app.py']:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('baseline\n', encoding='utf-8')
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'baseline')
    return tmp_path, git(tmp_path, 'rev-parse', 'HEAD')


@pytest.fixture
def repository(tmp_path):
    return make_repository_case(tmp_path)


def commit(repo, *names):
    for name in names:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('changed\n', encoding='utf-8')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'change')


def test_only_allowlisted_nonempty_documentation_can_skip(tmp_path_factory):
    for names, docs in [
        (['README.md', 'docs/development/validation.md'], True),
        (['docs/guides/images/preview.png', 'docs/guide with spaces.md'], True),
        (['docs/中文说明.md'], True),
        (['docs/guide.md', 'src/app.py'], False),
        (['.github/workflows/ci.yml'], False),
        (['.pre-commit-config.yaml'], False),
        (['requirements.txt'], False),
        (['AGENTS.md'], False),
        (['.agents/skills/example/SKILL.md'], False),
        (['docs/helper.py'], False),
        (['docs/config.json'], False),
        (['tests/README.md'], False),
    ]:
        tmp_path = tmp_path_factory.mktemp('case')
        repository = make_repository_case(tmp_path)
        repo, base = repository
        commit(repo, *names)
        decision = scope.select('pull_request', base, repository=repo)
        assert decision['run-heavy'] == ('false' if docs else 'true')
        assert decision['scope-reason'] == ('docs_only' if docs else 'non_documentation')
        assert int(decision['changed-files']) == len(names)


def test_desktop_check_follows_packaged_inputs(tmp_path_factory):
    for event in ['pull_request', 'merge_group', 'push']:
        for name, run_desktop in [
        ('apps/web/src/features/canvas/WelcomeScreen.tsx', 'true'),
        ('apps/desktop/scripts/smoke-window.mjs', 'true'),
        ('packages/core/src/opendirector/installation.py', 'true'),
        ('tests/fixtures/timeline-text/audio-b.wav', 'true'),
        ('.github/workflows/desktop-installers.yml', 'true'),
        ('docs/development/desktop.md', 'false'),
        ('tests/browser/first_run.mjs', 'false'),
    ]:
            tmp_path = tmp_path_factory.mktemp('case')
            repository = make_repository_case(tmp_path)
            repo, base = repository
            commit(repo, name)
            commit(repo, 'docs/latest.md')
            decision = scope.select(event, base, head=git(repo, 'rev-parse', 'HEAD'), repository=repo)
            assert decision['run-desktop'] == run_desktop


def test_whole_pr_not_only_last_commit(repository):
    repo, base = repository
    commit(repo, 'src/app.py')
    commit(repo, 'docs/guide.md')
    assert scope.select('pull_request', base, repository=repo)['run-heavy'] == 'true'


def test_code_renamed_into_docs_is_still_code(repository):
    repo, base = repository
    (repo / 'docs').mkdir()
    git(repo, 'mv', 'src/app.py', 'docs/guide.md')
    git(repo, 'commit', '-qm', 'rename')
    decision = scope.select('pull_request', base, repository=repo)
    assert decision['run-heavy'] == 'true'
    assert decision['changed-files'] == '2'


def test_deleted_document_is_documentation(repository):
    repo, base = repository
    git(repo, 'rm', 'README.md')
    git(repo, 'commit', '-qm', 'remove')
    assert scope.select('pull_request', base, repository=repo)['run-heavy'] == 'false'


def test_merge_base_excludes_unrelated_base_branch_changes(repository):
    repo, base = repository
    commit(repo, 'docs/guide.md')
    tip = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'checkout', '-qb', 'base-update', base)
    commit(repo, 'src/base-only.py')
    updated_base = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'checkout', '-q', tip)
    assert scope.select('pull_request', updated_base, repository=repo)['run-heavy'] == 'false'


def test_other_events_always_keep_full_bar(tmp_path_factory):
    for event in ['push', 'workflow_dispatch', 'schedule', None]:
        tmp_path = tmp_path_factory.mktemp('case')
        repository = make_repository_case(tmp_path)
        repo, base = repository
        commit(repo, 'docs/guide.md')
        decision = scope.select(event, base, repository=repo)
        assert decision['run-heavy'] == 'true'
        assert decision['scope-reason'] == 'event_requires_full'


def test_missing_or_invalid_comparison_falls_back_to_full(tmp_path_factory):
    for base in [None, '', '0' * 40, '--output=unexpected']:
        tmp_path = tmp_path_factory.mktemp('case')
        repository = make_repository_case(tmp_path)
        repo, _ = repository
        commit(repo, 'docs/guide.md')
        decision = scope.select('pull_request', base, repository=repo)
        assert decision['run-heavy'] == 'true'
        assert decision['run-desktop'] == 'true'
        assert decision['scope-reason'] == 'comparison_unavailable'


def test_empty_diff_does_not_authorize_skip(repository):
    repo, base = repository
    decision = scope.select('pull_request', base, repository=repo)
    assert decision['scope-reason'] == 'empty_diff'
    assert decision['run-desktop'] == 'true'


def test_git_execution_failure_keeps_full_checks(tmp_path_factory):
    for failure in [OSError('git unavailable'), subprocess.TimeoutExpired('git', 30)]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp('case')
            repository = make_repository_case(tmp_path)
            check_git_execution_failure_keeps_full_checks(repository, monkeypatch, failure)


def check_git_execution_failure_keeps_full_checks(repository, monkeypatch, failure):
    repo, base = repository
    def failed(*_args, **_kwargs):
        raise failure
    monkeypatch.setattr(scope.subprocess, 'check_output', failed)
    assert scope.select('pull_request', base, repository=repo)['scope-reason'] == 'comparison_unavailable'


def test_unparseable_diff_keeps_full_checks(tmp_path_factory):
    for output in [b'docs/guide.md', b'docs/invalid-\xff.md\0']:
        with pytest.MonkeyPatch.context() as monkeypatch:
            tmp_path = tmp_path_factory.mktemp('case')
            repository = make_repository_case(tmp_path)
            check_unparseable_diff_keeps_full_checks(repository, monkeypatch, output)


def check_unparseable_diff_keeps_full_checks(repository, monkeypatch, output):
    repo, base = repository
    monkeypatch.setattr(scope.subprocess, 'check_output', lambda *_args, **_kwargs: output)
    assert scope.select('pull_request', base, repository=repo)['run-heavy'] == 'true'


def test_real_selector_outputs_drive_real_aggregate(tmp_path_factory):
    for event in ['pull_request', 'merge_group']:
        tmp_path = tmp_path_factory.mktemp('case')
        repository = make_repository_case(tmp_path)
        repo, base = repository
        commit(repo, 'docs/guide.md')
        output, summary = tmp_path / 'outputs', tmp_path / 'summary'
        env = {**os.environ, 'GITHUB_EVENT_NAME': event, 'PR_BASE_SHA': base,
               'MERGE_GROUP_BASE_SHA': base, 'GITHUB_SHA': git(repo, 'rev-parse', 'HEAD'),
               'GITHUB_OUTPUT': str(output), 'GITHUB_STEP_SUMMARY': str(summary), 'PYTHONIOENCODING': 'utf-8'}
        selected = subprocess.run([sys.executable, str(SCRIPT)], cwd=repo, env=env,
                                  capture_output=True, text=True, encoding='utf-8', check=True)
        decision = dict(line.split('=', 1) for line in output.read_text(encoding='utf-8').splitlines())
        assert decision == json.loads(selected.stdout)
        results = {'static': {'result': 'success', 'outputs': decision}, 'review-first': {'result': 'skipped'},
                   **{lane: {'result': 'skipped'} for lane in ['python', 'python-native', 'windows-cli', 'frontend', 'browser', 'desktop']}}
        aggregated = subprocess.run([sys.executable, str(ROOT / 'scripts/ci/summarize_checks.py')],
            env={**env, 'CHECK_RESULTS': json.dumps(results), 'STATIC_ENABLED': 'true', 'REVIEW_FIRST_ENABLED': 'false'},
            capture_output=True, text=True, encoding='utf-8')
        assert aggregated.returncode == 0, aggregated.stderr
        assert 'Documentation-only PR' in summary.read_text(encoding='utf-8')


def test_queue_range_includes_preceding_prs(tmp_path_factory):
    for earlier, latest, heavy, plugin in [
        ('src/app.py', 'docs/latest.md', 'true', 'false'),
        ('plugins/deepseek-harness/index.js', 'docs/latest.md', 'true', 'true'),
        ('docs/earlier.md', 'docs/latest.md', 'false', 'false'),
        ('docs/earlier.md', 'plugins/deepseek-harness/index.js', 'true', 'true'),
    ]:
        tmp_path = tmp_path_factory.mktemp('case')
        repository = make_repository_case(tmp_path)
        repo, base = repository
        commit(repo, earlier)
        commit(repo, latest)
        head = git(repo, 'rev-parse', 'HEAD')
        decision = scope.select('merge_group', base, head=head, repository=repo)
        assert decision['run-heavy'] == heavy
        assert decision['changed-files'] == '2'
        assert scope.select_dsh('merge_group', base, head=head, repository=repo)['run-dsh'] == plugin


def test_unproven_queue_range_runs_both_suites(tmp_path_factory):
    for invalid in ['missing_base', 'missing_head', 'wrong_head', 'diverged_base']:
        tmp_path = tmp_path_factory.mktemp('case')
        repository = make_repository_case(tmp_path)
        repo, base = repository
        if invalid == 'diverged_base':
            git(repo, 'checkout', '-qb', 'other')
            commit(repo, 'src/other.py')
            other = git(repo, 'rev-parse', 'HEAD')
            git(repo, 'checkout', '-q', base)
            base = other
        commit(repo, 'docs/guide.md')
        head = git(repo, 'rev-parse', 'HEAD')
        if invalid == 'missing_base':
            base = None
        elif invalid == 'missing_head':
            head = None
        elif invalid == 'wrong_head':
            head = base
        assert scope.select('merge_group', base, head=head, repository=repo)['run-heavy'] == 'true'
        assert scope.select_dsh('merge_group', base, head=head, repository=repo)['run-dsh'] == 'true'


def test_plugin_paths_use_the_full_range(tmp_path_factory):
    for event in ['pull_request', 'push', 'merge_group']:
        for name, relevant in [
        ('plugins/deepseek-harness/test/example.mjs', True),
        ('.github/workflows/dsh-local-smoke.yml', True),
        ('.github/workflows/dsh-plugin.yml', True), ('.github/workflows/dsh-npm-release.yml', True),
        ('scripts/ci/verify_dsh_install.sh', True), ('plugins/deepseek-harness/.nvmrc', True),
        ('scripts/ci/select_checks.py', True), ('docs/guide.md', False), ('src/app.py', False),
    ]:
            tmp_path = tmp_path_factory.mktemp('case')
            repository = make_repository_case(tmp_path)
            repo, base = repository
            commit(repo, name)
            result = scope.select_dsh(event, base, head=git(repo, 'rev-parse', 'HEAD'), repository=repo)
            assert result['run-dsh'] == ('true' if relevant else 'false')


def test_plugin_rename_out_of_scope_still_runs_tests(repository):
    repo, base = repository
    commit(repo, 'plugins/deepseek-harness/guide.md')
    base = git(repo, 'rev-parse', 'HEAD')
    (repo / 'docs').mkdir()
    git(repo, 'mv', 'plugins/deepseek-harness/guide.md', 'docs/guide.md')
    git(repo, 'commit', '-qm', 'move plugin input out of scope')
    result = scope.select_dsh('merge_group', base, head=git(repo, 'rev-parse', 'HEAD'), repository=repo)
    assert result['run-dsh'] == 'true'
    assert result['changed-files'] == '2'


def test_plugin_cannot_skip_without_nonempty_proven_diff(tmp_path_factory):
    for event in ['pull_request', 'merge_group']:
        for base_kind in ['missing', 'empty']:
            tmp_path = tmp_path_factory.mktemp('case')
            repository = make_repository_case(tmp_path)
            repo, base = repository
            head = git(repo, 'rev-parse', 'HEAD')
            result = scope.select_dsh(event, base if base_kind == 'empty' else None, head=head, repository=repo)
            assert result['run-dsh'] == 'true'


def test_actual_plugin_command_reports_scope(tmp_path_factory):
    for name, relevant in [('docs/guide.md', 'false'), ('plugins/deepseek-harness/.nvmrc', 'true')]:
        for event in ['pull_request', 'merge_group', 'push']:
            tmp_path = tmp_path_factory.mktemp('case')
            repository = make_repository_case(tmp_path)
            repo, base = repository
            commit(repo, name)
            output, summary = tmp_path / 'outputs', tmp_path / 'summary'
            env = {**os.environ, 'GITHUB_EVENT_NAME': event, 'PR_BASE_SHA': base,
                   'MERGE_GROUP_BASE_SHA': base, 'PUSH_BASE_SHA': base,
                   'GITHUB_SHA': git(repo, 'rev-parse', 'HEAD'), 'GITHUB_OUTPUT': str(output),
                   'GITHUB_STEP_SUMMARY': str(summary), 'PYTHONIOENCODING': 'utf-8'}
            result = subprocess.run([sys.executable, str(SCRIPT), '--dsh'], cwd=repo, env=env,
                                    capture_output=True, text=True, encoding='utf-8', timeout=30)
            assert result.returncode == 0, result.stderr
            decision = dict(line.split('=', 1) for line in output.read_text(encoding='utf-8').splitlines())
            assert decision == json.loads(result.stdout)
            assert decision['run-dsh'] == relevant
            assert decision['changed-files'] == '1'
            assert 'Plugin' in summary.read_text(encoding='utf-8') or 'plugin' in summary.read_text(encoding='utf-8')


def test_all_queue_workflows_report_without_event_path_filters():
    for name in ['ci', 'codeql', 'dsh-plugin']:
        workflow = yaml.safe_load((ROOT / f'.github/workflows/{name}.yml').read_text(encoding='utf-8'))
        events = workflow[True]
        assert events['merge_group'] == {'types': ['checks_requested'], 'branches': ['main']}
        assert events['pull_request'] is None
        assert 'github.run_id' in workflow['concurrency']['group']
        assert workflow['concurrency']['cancel-in-progress'] == "${{ github.event_name == 'pull_request' }}"
    release = yaml.safe_load((ROOT / '.github/workflows/release-checks.yml').read_text(encoding='utf-8'))
    assert release[True]['workflow_call']['inputs']['python-mark-expression']['default'] == ''
    static = release['jobs']['static']['steps']
    assert "github.event_name == 'merge_group'" in static[0]['with']['fetch-depth']
    gate = next(step for step in static if step.get('name') == 'Check static configuration')
    assert gate['env']['MERGE_GROUP_BASE_SHA'] == '${{ github.event.merge_group.base_sha }}'
    assert '--from-ref "$MERGE_GROUP_BASE_SHA" --to-ref HEAD' in gate['run']
    assert next(step for step in static if step.get('id') == 'scope')['env']['MERGE_GROUP_BASE_SHA'] == '${{ github.event.merge_group.base_sha }}'


def test_workflow_wires_every_heavy_lane_to_successful_static_scope():
    jobs = yaml.safe_load((ROOT / '.github/workflows/release-checks.yml').read_text(encoding='utf-8'))['jobs']
    scope_step = next(step for step in jobs['static']['steps'] if step.get('id') == 'scope')
    assert scope_step['run'] == 'python scripts/ci/select_checks.py'
    assert set(jobs['static']['outputs']) == {'run-heavy', 'run-desktop', 'scope-reason', 'changed-files'}
    for lane in ['python', 'python-native', 'windows-cli', 'frontend', 'browser']:
        assert jobs[lane]['needs'] == ['static', 'review-first']
        assert "(!inputs.review-first-pilot || needs.review-first.result == 'success')" in jobs[lane]['if']
        assert "needs.static.result == 'success' && needs.static.outputs.run-heavy != 'false'" in jobs[lane]['if']
        assert "!inputs.static-checks && needs.static.result == 'skipped'" in jobs[lane]['if']
    shards = json.loads((ROOT / 'scripts/ci/python_shards.json').read_text(encoding='utf-8'))['shards']
    windows = jobs['windows-cli']
    assert windows['runs-on'] == 'windows-latest'
    assert any('pytest tests/python/desktop/test_launcher.py' in step.get('run', '') for step in windows['steps'])
    for case in ('test_windows_moss_engine.py::test_shutdown_interrupts_stalled_comfy_download',
                 'test_local_models.py::test_host_exit_waits_for_comfy_install_and_prevents_late_registration',
                 'test_deepseek_runtime.py::test_install_dsh_while_welcome_is_open',
                 'test_deepseek_runtime.py::test_workspace_denial_keeps_input_for_explicit_retry',
                 'test_owner_rights.py::TestWindowsOwnerRights::test_original_root_and_outside_acl_survive',
                 'test_owner_rights.py::TestWindowsOwnerRights::test_partial_preparation_is_rolled_back',
                 'test_assistant_conversations.py::test_windows_stop_bounds_failed_taskkill',
                 'test_native_runtime.py::test_windows_stop_parent_exits_during_taskkill'):
        assert any(case in step.get('run', '') for step in windows['steps'])
    assert jobs['python']['strategy']['fail-fast'] is False
    assert jobs['python']['strategy']['matrix']['shard'] == list(shards)
    assert jobs['checks']['if'] == 'always()'
    assert set(jobs['checks']['needs']) == {'static', 'review-first', 'python', 'python-native', 'windows-cli', 'frontend', 'browser', 'desktop'}
    checkout, summarize = jobs['checks']['steps']
    assert summarize['env']['REVIEW_FIRST_ENABLED'] == '${{ toJSON(inputs.review-first-pilot) }}'
    assert checkout['uses'].startswith('actions/checkout@')
    assert summarize['run'] == 'python scripts/ci/summarize_checks.py'
    assert summarize['env']['CHECK_RESULTS'] == '${{ toJSON(needs) }}'
    audit = next(step for step in jobs['python']['steps'] if '--check-shards' in step.get('run', ''))
    assert '--collect-only' in audit['run']
    assert "matrix.shard == 'core'" in audit['if']


def test_ci_and_release_share_read_only_installer_checks():
    def workflow(name):
        return yaml.safe_load((ROOT / f'.github/workflows/{name}.yml').read_text(encoding='utf-8'))

    desktop = workflow('release-checks')['jobs']['desktop']
    assert desktop['needs'] == ['static', 'review-first']
    assert "(!inputs.review-first-pilot || needs.review-first.result == 'success')" in desktop['if']
    assert "needs.static.outputs.run-desktop != 'false'" in desktop['if']
    assert '!inputs.static-checks' in desktop['if']
    assert desktop['uses'] == workflow('desktop-release')['jobs']['installers']['uses']
    installers = workflow('desktop-installers')
    assert installers['permissions'] == {'contents': 'read'}
    assert set(installers['jobs']) == {'macos', 'windows'}


def release_job_runs(job, results, cancelled, source_run_id=''):
    condition = job['if'].removeprefix('${{').removesuffix('}}').strip()
    for dependency in job['needs']:
        condition = condition.replace(f'needs.{dependency}.result', repr(results[dependency]))
    condition = condition.replace('inputs.source-run-id', repr(source_run_id))
    condition = condition.replace('!cancelled()', repr(not cancelled)).replace('&&', 'and').replace('||', 'or')

    def value(node):
        if isinstance(node, ast.BoolOp):
            combine = all if isinstance(node.op, ast.And) else any
            return combine(value(operand) for operand in node.values)
        if isinstance(node, ast.Compare):
            assert len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq))
            equal = ast.literal_eval(node.left) == ast.literal_eval(node.comparators[0])
            return equal if isinstance(node.ops[0], ast.Eq) else not equal
        return ast.literal_eval(node)

    return value(ast.parse(condition, mode='eval').body)


def test_release_artifact_and_pypi_gates():
    for installers, wheels, attachment, cancelled, attach, publish in [
        ('success', 'success', 'success', False, True, True),
        ('success', 'skipped', 'success', False, True, False),
        ('success', 'failure', 'skipped', False, False, False),
        ('success', 'cancelled', 'skipped', False, False, False),
        ('failure', 'success', 'skipped', False, False, False),
        ('success', 'success', 'failure', False, True, False),
        ('success', 'success', 'success', True, False, False),
    ]:
        jobs = yaml.safe_load((ROOT / '.github/workflows/desktop-release.yml').read_text(encoding='utf-8'))['jobs']
        assert set(jobs['attach-installers']['needs']) == {'installers', 'wheels'}
        assert set(jobs['publish-pypi']['needs']) == {'wheels', 'attach-installers'}
        results = {'installers': installers, 'wheels': wheels, 'attach-installers': attachment}
        assert release_job_runs(jobs['attach-installers'], results, cancelled) is attach
        assert release_job_runs(jobs['publish-pypi'], results, cancelled) is publish


def test_release_recovery_requires_verified_wheels():
    for wheels, attachment, cancelled, attach, publish in [
        ('success', 'success', False, True, True),
        ('failure', 'skipped', False, False, False),
        ('skipped', 'skipped', False, False, False),
        ('success', 'failure', False, True, False),
        ('success', 'success', True, False, False),
    ]:
        jobs = yaml.safe_load((ROOT / '.github/workflows/desktop-release.yml').read_text(encoding='utf-8'))['jobs']
        results = {'installers': 'skipped', 'wheels': wheels, 'attach-installers': attachment}
        assert release_job_runs(jobs['attach-installers'], results, cancelled, '48565684857') is attach
        assert release_job_runs(jobs['publish-pypi'], results, cancelled, '48565684857') is publish


def test_release_staging_requires_a_build_or_validated_source_run():
    for source_run_id, release_ref, build, cancelled, check_staging in [
        ('', 'success', 'success', False, True),
        ('', 'success', 'failure', False, False),
        ('', 'success', 'skipped', False, False),
        ('48565684857', 'success', 'skipped', False, True),
        ('48565684857', 'failure', 'skipped', False, False),
        ('48565684857', 'success', 'skipped', True, False),
    ]:
        jobs = yaml.safe_load((ROOT / '.github/workflows/pypi-wheels.yml').read_text(encoding='utf-8'))['jobs']
        results = {'release-ref': release_ref, 'build': build}
        assert release_job_runs(jobs['testpypi'], results, cancelled, source_run_id) is check_staging


def test_release_reuses_the_staged_hashes_for_install_attachment_and_upload():
    wheels = yaml.safe_load((ROOT / '.github/workflows/pypi-wheels.yml').read_text(encoding='utf-8'))
    jobs = yaml.safe_load((ROOT / '.github/workflows/desktop-release.yml').read_text(encoding='utf-8'))['jobs']
    verify = wheels['jobs']['verify']
    assert verify['env']['VERIFIED_WHEEL_HASHES'] == '${{ needs.testpypi.outputs.wheel-hashes }}'
    assert any('release_wheel_hashes index-wheels --single' in step.get('run', '') for step in verify['steps'])

    attach = jobs['attach-installers']['steps']
    verify_attachment, upload_attachment = attach[-2:]
    assert 'release_wheel_hashes release-assets' in verify_attachment['run']
    assert 'gh release upload' in upload_attachment['run']
    publish = jobs['publish-pypi']['steps'][-1]
    assert 'pypi_release pypi' in publish['run']
    for step in (verify_attachment, publish):
        assert step['env']['VERIFIED_WHEEL_HASHES'] == '${{ needs.wheels.outputs.wheel-hashes }}'


# CI summary

# Exercise the actual aggregate command against failure/skip/cancel receipts.


SUMMARY_SCRIPT = Path(__file__).resolve().parents[3] / 'scripts/ci/summarize_checks.py'
LANES = ['static', 'python', 'python-native', 'windows-cli', 'frontend', 'browser', 'desktop']


def run_summary(tmp_path, statuses, enabled=True, *, scope=None, event='pull_request', pilot=False):
    summary = tmp_path / 'summary.md'
    results = {lane: {'result': status} for lane, status in statuses.items()}
    results.setdefault('review-first', {'result': 'success' if pilot else 'skipped'})
    if scope is not None:
        results['static']['outputs'] = scope
    result = subprocess.run(
        [sys.executable, str(SUMMARY_SCRIPT)],
        env={**os.environ, 'CHECK_RESULTS': json.dumps(results), 'GITHUB_EVENT_NAME': event,
            'STATIC_ENABLED': json.dumps(enabled), 'REVIEW_FIRST_ENABLED': json.dumps(pilot),
            'GITHUB_STEP_SUMMARY': str(summary),
            'PYTHONIOENCODING': 'utf-8'},
        capture_output=True, text=True, encoding='utf-8', timeout=10,
    )
    return result, summary


def test_success_writes_summary(tmp_path):
    result, summary = run_summary(tmp_path, dict.fromkeys(LANES, 'success'))
    assert result.returncode == 0, result.stderr
    assert '| browser | success |' in summary.read_text(encoding='utf-8')


def test_unsuccessful_required_lane_blocks_merge(tmp_path_factory):
    for status in ['failure', 'cancelled', 'skipped']:
        for lane in LANES:
            tmp_path = tmp_path_factory.mktemp('case')
            statuses = dict.fromkeys(LANES, 'success')
            statuses[lane] = status
            result, _ = run_summary(tmp_path, statuses)
            assert result.returncode != 0
            assert lane in result.stderr


def test_static_failure_and_skipped_test_jobs_do_not_pass(tmp_path):
    result, _ = run_summary(tmp_path, {
        'static': 'failure', 'python': 'skipped', 'python-native': 'skipped', 'windows-cli': 'skipped',
        'frontend': 'skipped', 'browser': 'skipped', 'desktop': 'skipped',
    })
    assert result.returncode != 0


def test_intentionally_disabled_static_lane_is_allowed(tmp_path):
    result, _ = run_summary(tmp_path, {
        'static': 'skipped', 'python': 'success', 'python-native': 'success', 'windows-cli': 'success',
        'frontend': 'success', 'browser': 'success', 'desktop': 'success',
    }, enabled=False)
    assert result.returncode == 0, result.stderr


def test_missing_receipt_fails_closed(tmp_path_factory):
    for missing in LANES:
        tmp_path = tmp_path_factory.mktemp('case')
        statuses = dict.fromkeys(LANES, 'success')
        del statuses[missing]
        result, _ = run_summary(tmp_path, statuses)
        assert result.returncode != 0


DOC_SCOPE = {'run-heavy': 'false', 'run-desktop': 'false', 'scope-reason': 'docs_only', 'changed-files': '2'}
DOC_RESULTS = {**dict.fromkeys(LANES, 'skipped'), 'static': 'success'}


def test_proven_docs_only_skip_succeeds_and_reports_reason(tmp_path_factory):
    for event in ['pull_request', 'merge_group']:
        tmp_path = tmp_path_factory.mktemp('case')
        result, summary = run_summary(tmp_path, DOC_RESULTS, scope=DOC_SCOPE, event=event)
        assert result.returncode == 0, result.stderr
        text = summary.read_text(encoding='utf-8')
        assert 'Documentation-only PR' in text and 'docs_only' in text
        assert '| browser | skipped |' in text


def test_docs_only_never_hides_failed_or_cancelled_jobs(tmp_path_factory):
    for event in ['pull_request', 'merge_group']:
        for status in ['failure', 'cancelled']:
            for lane in LANES:
                tmp_path = tmp_path_factory.mktemp('case')
                result, _ = run_summary(tmp_path, {**DOC_RESULTS, lane: status}, scope=DOC_SCOPE, event=event)
                assert result.returncode != 0


def test_missing_or_invalid_skip_evidence_fails_closed(tmp_path_factory):
    for scope in [
        {}, {'run-heavy': 'false'}, {**DOC_SCOPE, 'scope-reason': 'comparison_unavailable'},
        {**DOC_SCOPE, 'changed-files': '0'}, {**DOC_SCOPE, 'changed-files': 'unknown'},
        {**DOC_SCOPE, 'run-heavy': 'invalid'},
    ]:
        tmp_path = tmp_path_factory.mktemp('case')
        result, _ = run_summary(tmp_path, DOC_RESULTS, scope=scope)
        assert result.returncode != 0


def test_other_events_cannot_claim_docs_only_skip(tmp_path_factory):
    for event in ['push', 'schedule', 'workflow_dispatch']:
        tmp_path = tmp_path_factory.mktemp('case')
        result, _ = run_summary(tmp_path, DOC_RESULTS, scope=DOC_SCOPE, event=event)
        assert result.returncode != 0


def test_disabled_static_cannot_authorize_heavy_skip(tmp_path):
    result, _ = run_summary(tmp_path, DOC_RESULTS, enabled=False, scope=DOC_SCOPE)
    assert result.returncode != 0


def test_docs_only_still_requires_every_lane_receipt(tmp_path_factory):
    for missing in LANES:
        tmp_path = tmp_path_factory.mktemp('case')
        statuses = dict(DOC_RESULTS)
        del statuses[missing]
        result, _ = run_summary(tmp_path, statuses, scope=DOC_SCOPE if missing != 'static' else None)
        assert result.returncode != 0


def test_only_proven_desktop_skip_can_pass(tmp_path_factory):
    for status in ['skipped', 'failure', 'cancelled']:
        for event, reason in [
        ('pull_request', 'non_documentation'),
        ('merge_group', 'non_documentation'),
        ('push', 'event_requires_full'),
    ]:
            tmp_path = tmp_path_factory.mktemp('case')
            statuses = {**dict.fromkeys(LANES, 'success'), 'desktop': status}
            scope = {'run-heavy': 'true', 'run-desktop': 'false', 'scope-reason': reason, 'changed-files': '2'}
            result, _ = run_summary(tmp_path, statuses, scope=scope, event=event)
            assert (result.returncode == 0) == (status == 'skipped')

            unproven, _ = run_summary(tmp_path, statuses, scope={**scope, 'changed-files': '0'}, event=event)
            assert unproven.returncode != 0


@pytest.mark.parametrize('admission', ['failure', 'cancelled', 'skipped'])
def test_pilot_never_passes_without_admission_even_if_other_jobs_are_green(tmp_path, admission):
    result, _ = run_summary(tmp_path, {**dict.fromkeys(LANES, 'success'), 'review-first': admission},
                            pilot=True)
    assert result.returncode != 0
    assert 'review-first' in result.stderr


def test_pilot_static_only_attempt_stays_red_and_admitted_attempt_passes(tmp_path):
    waiting = {**dict.fromkeys(LANES, 'skipped'), 'static': 'success', 'review-first': 'failure'}
    result, _ = run_summary(tmp_path, waiting, pilot=True)
    assert result.returncode != 0
    assert 'PRECHECK admission' in result.stdout
    result, _ = run_summary(tmp_path, dict.fromkeys(LANES, 'success'), pilot=True)
    assert result.returncode == 0, result.stderr


def test_pilot_docs_only_retains_existing_scope_exception(tmp_path):
    result, _ = run_summary(tmp_path, {**DOC_RESULTS, 'review-first': 'skipped'}, scope=DOC_SCOPE, pilot=True)
    assert result.returncode == 0, result.stderr
    result, _ = run_summary(tmp_path, dict.fromkeys(LANES, 'success'), enabled=False, pilot=True)
    assert result.returncode != 0
