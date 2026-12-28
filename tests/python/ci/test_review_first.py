"""Verify review-first admission, stable check identity and trusted dispatch."""
import copy
import importlib.util
import json
import sys
from pathlib import Path
from urllib.parse import quote

import pytest
import yaml


pytestmark = [pytest.mark.cpu, pytest.mark.ready]
ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('review_first', ROOT / 'scripts/ci/review_first.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
HEAD, MERGE = 'a' * 40, 'b' * 40
REPO = 'example/project'
ROOT_API = f'repos/{REPO}'
SOURCE = {'id': 123, 'owner': {'login': 'author'}}
UPSTREAM = {'id': 789, 'owner': {'login': 'example'}}
PR = {
    'number': 17, 'base': {'ref': 'main'},
    'head': {'ref': 'ci-review-first/example', 'sha': HEAD, 'repo': SOURCE},
    'user': {'login': 'author'}, 'state': 'open', 'draft': False,
    'merge_commit_sha': MERGE,
}
REVIEW = {
    'id': 42, 'body': f'PRECHECK PASS {HEAD}\nReviewed implementation.',
    'commit_id': HEAD, 'state': 'COMMENTED', 'submitted_at': '2026-12-22T11:00:00Z',
    'user': {'login': 'reviewer'}, 'author_association': 'COLLABORATOR',
}
STATIC_NAME = f'review-first-static-17-{MERGE}'
STARTED_NAME = f'review-first-started-17-{MERGE}'
STATIC_PATH = f'{ROOT_API}/actions/artifacts?name={STATIC_NAME}&per_page=100&page=1'
STARTED_PATH = f'{ROOT_API}/actions/artifacts?name={STARTED_NAME}&per_page=100&page=1'
JOBS_PATH = f'{ROOT_API}/actions/runs/100/attempts/1/jobs?per_page=100&page=1'
REVIEWS_PATH = f'{ROOT_API}/pulls/17/reviews?per_page=100&page=1'
PULLS_PATH = f'{ROOT_API}/pulls?state=open&base=main&head={quote("author:ci-review-first/example", safe="")}&per_page=100&page=1'
RUN_PATH = f'{ROOT_API}/actions/runs/100'


@pytest.fixture
def case():
    pr, review = copy.deepcopy(PR), copy.deepcopy(REVIEW)
    event = {'action': 'synchronize', 'pull_request': copy.deepcopy(pr)}
    signal = {'repository': UPSTREAM, 'workflow_run': {
        'path': gate.SIGNAL, 'event': 'pull_request_review', 'head_sha': HEAD,
        'head_branch': PR['head']['ref'], 'head_repository': SOURCE,
    }}
    jobs = [{'name': 'checks / static', 'conclusion': 'success'},
            {'name': 'checks / checks', 'conclusion': 'failure'},
            {'name': gate.ADMISSION_JOB, 'conclusion': 'failure',
             'id': 200, 'run_id': 100, 'run_attempt': 1}]
    jobs += [{'name': f'checks / {lane}', 'conclusion': 'skipped'}
             for lane in ['python', 'python-native', 'windows-cli', 'frontend', 'browser', 'desktop']]
    routes = {
        f'{ROOT_API}/pulls/17': pr,
        f'{ROOT_API}/collaborators/reviewer/permission': {'permission': 'write'},
        REVIEWS_PATH: [review],
        STATIC_PATH: {'artifacts': [{'name': STATIC_NAME, 'expired': False, 'workflow_run': {'id': 100}}]},
        RUN_PATH: {'id': 100, 'path': gate.WORKFLOW, 'event': 'pull_request',
                   'head_sha': HEAD, 'head_branch': PR['head']['ref'], 'head_repository': SOURCE,
                   'status': 'completed', 'conclusion': 'failure', 'run_attempt': 1},
        JOBS_PATH: {'jobs': jobs},
        PULLS_PATH: [pr],
        STARTED_PATH: {'artifacts': []},
    }
    return event, signal, routes, pr, review


def admit(case, attempt=2):
    event, _, routes, _, _ = case
    current = {**routes, RUN_PATH: {**routes[RUN_PATH], 'run_attempt': attempt}}
    return gate.admit(event, REPO, MERGE, 100, attempt, read=current.__getitem__)[0]


def dispatch(case):
    _, signal, routes, _, _ = case
    return gate.dispatch_target(signal, REPO, read=routes.__getitem__)[0]


def test_only_retry_of_current_precheck_and_static_success_admitted(case):
    assert not admit(case, attempt=1)
    assert admit(case)
    assert dispatch(case) == (100, 200)


@pytest.mark.parametrize('body,state', [
    ('PASS ' + HEAD, 'COMMENTED'),
    ('PRECHECK PASS ' + 'f' * 40, 'COMMENTED'),
    ('PRECHECK PASS ' + HEAD[:7], 'COMMENTED'),
    ('WITHHOLD\nPRECHECK PASS ' + HEAD, 'COMMENTED'),
    ('PRECHECK PASS ' + HEAD, 'DISMISSED'),
    ('PRECHECK PASS ' + HEAD, 'CHANGES_REQUESTED'),
    ('Looks good', 'APPROVED'),
])
def test_reject_other_verdicts(case, body, state):
    _, _, _, _, review = case
    review.update(body=body, state=state)
    assert not admit(case)
    assert dispatch(case) is None


@pytest.mark.parametrize('change', [
    {'state': 'closed'}, {'draft': True}, {'merge_commit_sha': 'c' * 40},
    {'head': {'ref': PR['head']['ref'], 'sha': 'd' * 40, 'repo': SOURCE}},
    {'head': {'ref': 'normal', 'sha': HEAD, 'repo': SOURCE}},
])
def test_live_candidate_must_still_match(case, change):
    _, _, _, pr, _ = case
    pr.update(change)
    assert not admit(case)
    if 'merge_commit_sha' not in change:
        assert dispatch(case) is None


def test_other_merge_candidate_cannot_reuse_artifact(case):
    _, _, routes, pr, _ = case
    pr['merge_commit_sha'] = 'c' * 40
    routes[STATIC_PATH.replace(MERGE, 'c' * 40)] = {'artifacts': []}
    routes[STARTED_PATH.replace(MERGE, 'c' * 40)] = {'artifacts': []}
    assert not admit(case)
    assert dispatch(case) is None


def test_author_and_unqualified_reviewer_cannot_admit(case):
    _, _, routes, pr, _ = case
    pr['user']['login'] = 'reviewer'
    assert not admit(case)
    pr['user']['login'] = 'author'
    routes[f'{ROOT_API}/collaborators/reviewer/permission']['permission'] = 'read'
    assert not admit(case)


def test_missing_or_failed_static_does_not_admit(case):
    _, _, routes, _, _ = case
    routes[JOBS_PATH]['jobs'][0]['conclusion'] = 'failure'
    assert not admit(case)
    assert dispatch(case) is None


def test_wrong_workflow_does_not_admit_and_expired_artifact_prevents_dispatch(case):
    _, _, routes, _, _ = case
    routes[RUN_PATH]['path'] = '.github/workflows/other.yml'
    assert not admit(case)
    routes[RUN_PATH]['path'] = gate.WORKFLOW
    routes[STATIC_PATH]['artifacts'][0]['expired'] = True
    assert admit(case)
    assert dispatch(case) is None


def test_duplicate_trigger_does_not_retry_same_candidate(case):
    _, _, routes, _, _ = case
    routes[STARTED_PATH]['artifacts'] = [
        {'name': STARTED_NAME, 'expired': False, 'workflow_run': {'id': 100}}]
    assert dispatch(case) is None
    assert admit(case)
    routes[STARTED_PATH]['artifacts'] = []
    routes[RUN_PATH]['run_attempt'] = 2
    assert dispatch(case) is None


def test_waiting_static_then_release_completion_can_retry(case):
    _, signal, routes, _, _ = case
    routes[RUN_PATH]['status'] = 'in_progress'
    assert dispatch(case) is None
    routes[RUN_PATH]['status'] = 'completed'
    signal['workflow_run'].update(path=gate.WORKFLOW, event='pull_request')
    assert dispatch(case) == (100, 200)


def test_cannot_rerun_completed_full_or_unexpected_original_result(case):
    _, _, routes, _, _ = case
    routes[JOBS_PATH]['jobs'][3]['conclusion'] = 'success'
    assert dispatch(case) is None
    routes[JOBS_PATH]['jobs'][3]['conclusion'] = 'skipped'
    routes[JOBS_PATH]['jobs'][1]['conclusion'] = 'success'
    assert dispatch(case) is None


def test_unrelated_source_repository_cannot_dispatch(case):
    _, signal, _, _, _ = case
    signal['workflow_run']['head_repository'] = {'id': 999, 'owner': {'login': 'author'}}
    assert dispatch(case) is None


def test_later_withhold_and_foreign_block(case):
    _, _, routes, _, _ = case
    later = {**REVIEW, 'id': 43, 'body': f'PRECHECK WITHHOLD {HEAD}',
             'submitted_at': '2026-12-22T11:01:00Z'}
    routes[REVIEWS_PATH].append(later)
    assert not admit(case)
    later.update(user={'login': 'stranger'}, author_association='NONE')
    assert admit(case)
    later.update(user={'login': 'other'}, author_association='COLLABORATOR')
    routes[f'{ROOT_API}/collaborators/other/permission'] = {'permission': 'write'}
    assert not admit(case)
    later.update(state='APPROVED', body='Issue addressed')
    assert admit(case)
    assert dispatch(case) == (100, 200)



def test_ordinary_approval_does_not_revoke_prior_explicit_precheck(case):
    _, _, routes, _, _ = case
    routes[REVIEWS_PATH].append({**REVIEW, 'id': 43, 'state': 'APPROVED', 'body': 'Approved',
                                'submitted_at': '2026-12-22T11:01:00Z'})
    assert admit(case)
    assert dispatch(case) == (100, 200)

def test_submission_time_not_review_creation_id_determines_latest(case):
    _, _, routes, _, _ = case
    later = {**REVIEW, 'id': 40, 'body': f'PRECHECK WITHHOLD {HEAD}',
             'submitted_at': '2026-12-22T11:01:00Z'}
    routes[REVIEWS_PATH].append(later)
    assert not admit(case)
    later['state'] = 'DISMISSED'
    assert admit(case)
    later['state'] = 'PENDING'
    assert admit(case)


def workflow(name):
    return yaml.safe_load((ROOT / f'.github/workflows/{name}.yml').read_text(encoding='utf-8'))


def test_release_keeps_required_suite_and_never_runs_on_review():
    ci = workflow('ci')
    assert 'pull_request_review' not in ci[True]
    assert 'pull_request_target' not in ci[True]
    assert ci[True]['push'] == {'branches': ['main']}
    assert ci[True]['merge_group'] == {'types': ['checks_requested'], 'branches': ['main']}
    jobs = ci['jobs']
    assert set(jobs) == {'checks'}
    assert jobs['checks']['permissions'] == {'contents': 'read', 'actions': 'read', 'pull-requests': 'read'}
    assert 'ci-review-first/' in jobs['checks']['with']['review-first-pilot']
    assert jobs['checks']['uses'] == './.github/workflows/release-checks.yml'
    release = workflow('release-checks')
    admission = release['jobs']['review-first']
    assert admission['needs'] == 'static'
    assert "needs.static.result == 'success'" in admission['if']
    assert 'inputs.review-first-pilot' in admission['if']
    assert admission['permissions'] == {'contents': 'read', 'actions': 'read', 'pull-requests': 'read'}
    assert admission['steps'][1]['run'] == 'python scripts/ci/review_first.py admit'
    assert admission['steps'][0]['with']['persist-credentials'] is False
    assert release['permissions'] == {'contents': 'read'}
    assert workflow('nightly')['jobs']['gate-parity']['permissions'] == jobs['checks']['permissions']

def test_only_trusted_dispatcher_can_request_retry():
    signal = workflow('review-first-signal')
    assert signal[True] == {'pull_request_review': {'types': ['submitted']}}
    assert signal['permissions'] == {}
    assert all('uses' not in step for step in signal['jobs']['signal']['steps'])
    dispatcher = workflow('review-first-dispatch')
    assert dispatcher[True] == {'workflow_run': {
        'workflows': ['Review-first signal', 'Release checks'], 'types': ['completed']}}
    assert dispatcher['permissions'] == {}
    assert 'concurrency' not in dispatcher
    identity = dispatcher['jobs']['identity']
    assert 'ci-review-first/' in identity['if']
    assert identity['permissions'] == {'contents': 'read', 'pull-requests': 'read'}
    assert identity['steps'][0]['with'] == {'ref': '${{ github.sha }}', 'persist-credentials': False}
    assert identity['steps'][1]['run'] == 'python scripts/ci/review_first.py identify'
    assert identity['outputs'] == {
        'ready': '${{ steps.key.outputs.ready }}', 'matrix': '${{ steps.key.outputs.matrix }}'}
    job = dispatcher['jobs']['dispatch']
    assert job['permissions'] == {'contents': 'read', 'actions': 'write', 'pull-requests': 'read'}
    assert job['needs'] == 'identity'
    assert job['if'] == "needs.identity.outputs.ready == 'true'"
    assert job['strategy'] == {'fail-fast': False, 'matrix': '${{ fromJSON(needs.identity.outputs.matrix) }}'}
    assert job['concurrency'] == {
        'group': 'review-first-dispatch-${{ matrix.key }}',
        'cancel-in-progress': False,
    }
    assert job['steps'][0]['with'] == {'ref': '${{ github.sha }}', 'persist-credentials': False}
    assert job['steps'][1]['run'] == 'python scripts/ci/review_first.py dispatch'
    assert job['steps'][1]['env']['REVIEW_FIRST_PR'] == '${{ matrix.number }}'
    assert job['steps'][1]['env']['REVIEW_FIRST_KEY'] == '${{ matrix.key }}'


def test_coalesced_ordinary_review_wake_reconciles_pass_and_dispatches_once(case):
    _, _, routes, _, review = case
    review.update(body='Ordinary comment', id=41)
    assert dispatch(case) is None
    routes[REVIEWS_PATH].append({**REVIEW, 'submitted_at': '2026-12-22T11:01:00Z'})
    routes[REVIEWS_PATH].append({**REVIEW, 'id': 43, 'body': 'Another ordinary comment',
                                 'submitted_at': '2026-12-22T11:02:00Z'})
    assert dispatch(case) == (100, 200)
    routes[RUN_PATH]['run_attempt'] = 2
    routes[RUN_PATH]['status'] = 'in_progress'
    assert dispatch(case) is None


def test_dispatcher_exact_keys_distinguish_same_sha_forks_and_case_sensitive_branches(case):
    _, signal, routes, pr, _ = case
    original = gate.identity_matrix(signal, REPO, read=routes.__getitem__)[0][0]['key']
    assert len(original) == 64
    variants = [
        {'repo': {'id': 456, 'owner': {'login': 'another-author'}}},
        {'ref': 'ci-review-first/another'},
        {'ref': 'ci-review-first/Example'},
    ]
    keys = [original]
    for change in variants:
        other = copy.deepcopy(pr)
        other['head'].update(change)
        keys.append(gate.source_key(other))
    assert len({key.casefold() for key in keys}) == len(keys)
    release = copy.deepcopy(signal)
    release['workflow_run'].update(path=gate.WORKFLOW, event='pull_request')
    assert gate.identity_matrix(release, REPO, read=routes.__getitem__)[0][0]['key'] == original


def test_dispatcher_refuses_missing_source_identity(case):
    _, signal, routes, _, _ = case
    signal['workflow_run']['head_repository'] = None
    assert gate.identity_matrix(signal, REPO, read=routes.__getitem__)[0] == []


def test_dispatcher_recognizes_ref_qualified_workflow_paths(case):
    _, signal, routes, _, _ = case
    signal['workflow_run']['path'] = gate.SIGNAL + '@refs/pull/17/merge'
    routes[RUN_PATH]['path'] = gate.WORKFLOW + '@refs/pull/17/merge'
    assert dispatch(case) == (100, 200)
    assert admit(case)
    signal['workflow_run']['path'] = '.github/workflows/other.yml@refs/pull/17/merge'
    assert dispatch(case) is None


@pytest.mark.parametrize('source,branch', [
    ({'id': 456, 'owner': {'login': 'another-author'}}, PR['head']['ref']),
    (SOURCE, 'ci-review-first/another'),
])
def test_same_sha_candidates_dispatch_their_own_original_runs(case, source, branch):
    _, signal, routes, _, _ = case
    second = copy.deepcopy(PR)
    second.update(number=18, merge_commit_sha='c' * 40)
    second['head'].update(ref=branch, repo=source)
    second_signal = copy.deepcopy(signal)
    second_signal['workflow_run'].update(head_branch=branch, head_repository=source)
    query = quote(f'{source["owner"]["login"]}:{branch}', safe='')
    static_name = f'review-first-static-18-{second["merge_commit_sha"]}'
    started_name = f'review-first-started-18-{second["merge_commit_sha"]}'
    routes.update({
        f'{ROOT_API}/pulls?state=open&base=main&head={query}&per_page=100&page=1': [second],
        f'{ROOT_API}/pulls/18': second,
        f'{ROOT_API}/pulls/18/reviews?per_page=100&page=1': [copy.deepcopy(REVIEW)],
        f'{ROOT_API}/actions/artifacts?name={static_name}&per_page=100&page=1': {
            'artifacts': [{'name': static_name, 'expired': False, 'workflow_run': {'id': 101}}]},
        f'{ROOT_API}/actions/artifacts?name={started_name}&per_page=100&page=1': {'artifacts': []},
        f'{ROOT_API}/actions/runs/101': {**routes[RUN_PATH], 'id': 101,
                                             'head_branch': branch, 'head_repository': source},
        f'{ROOT_API}/actions/runs/101/attempts/1/jobs?per_page=100&page=1': {'jobs': [{**job, 'id': 201, 'run_id': 101} if job['name'] == gate.ADMISSION_JOB
                   else copy.deepcopy(job) for job in routes[JOBS_PATH]['jobs']]},
    })
    first_identity = gate.identity_matrix(signal, REPO, read=routes.__getitem__)[0][0]
    second_identity = gate.identity_matrix(second_signal, REPO, read=routes.__getitem__)[0][0]
    assert first_identity['key'] != second_identity['key']
    assert dispatch(case) == (100, 200)
    routes[RUN_PATH]['run_attempt'] = 2
    assert gate.dispatch_target(second_signal, REPO, read=routes.__getitem__)[0] == (101, 201)
    assert dispatch(case) is None
    routes[f'{ROOT_API}/actions/runs/101']['run_attempt'] = 2
    assert gate.dispatch_target(second_signal, REPO, read=routes.__getitem__)[0] is None


def test_review_signal_reports_upstream_repository_for_fork(case):
    _, signal, routes, _, _ = case
    upstream = {'id': 789, 'owner': {'login': 'example'}}
    signal['repository'] = upstream
    signal['workflow_run']['head_repository'] = upstream
    wrong = quote('example:ci-review-first/example', safe='')
    routes[f'{ROOT_API}/pulls?state=open&base=main&head={wrong}&per_page=100&page=1'] = []
    routes[f'{ROOT_API}/pulls?state=open&base=main&per_page=100&page=1'] = [routes[f'{ROOT_API}/pulls/17']]
    assert dispatch(case) == (100, 200)
    identity = gate.identity_matrix(signal, REPO, read=routes.__getitem__)[0]
    release = copy.deepcopy(signal)
    release['workflow_run'].update(path=gate.WORKFLOW, event='pull_request', head_repository=SOURCE)
    assert gate.identity_matrix(release, REPO, read=routes.__getitem__)[0] == identity
    assert identity == [{'number': 17, 'key': gate.source_key(PR)}]


def test_upstream_signal_paginates_and_only_matches_exact_open_candidate(case):
    _, signal, routes, pr, _ = case
    signal['workflow_run']['head_repository'] = UPSTREAM
    other = copy.deepcopy(pr)
    other['head']['ref'] = 'ci-review-first/Example'
    drafts = [dict(pr, number=n, draft=True) for n in range(100, 198)]
    wrong_head = copy.deepcopy(pr)
    wrong_head['head']['sha'] = 'f' * 40
    path = f'{ROOT_API}/pulls?state=open&base=main&per_page=100'
    routes[path + '&page=1'] = [other, wrong_head, *drafts]
    routes[path + '&page=2'] = [pr]
    assert gate.identity_matrix(signal, REPO, read=routes.__getitem__)[0] == [
        {'number': 17, 'key': gate.source_key(pr)}]


def test_upstream_signal_with_same_sha_same_branch_forks_dispatches_each_under_own_key(case):
    _, signal, routes, pr, _ = case
    signal['workflow_run']['head_repository'] = UPSTREAM
    second = copy.deepcopy(pr)
    second.update(number=18, merge_commit_sha='c' * 40)
    second['head']['repo'] = {'id': 456, 'owner': {'login': 'other'}}
    routes[f'{ROOT_API}/pulls?state=open&base=main&per_page=100&page=1'] = [pr, second]
    static_name = f'review-first-static-18-{"c" * 40}'
    started_name = f'review-first-started-18-{"c" * 40}'
    routes.update({
        f'{ROOT_API}/pulls/18': second,
        f'{ROOT_API}/pulls/18/reviews?per_page=100&page=1': [],
        f'{ROOT_API}/actions/artifacts?name={static_name}&per_page=100&page=1': {
            'artifacts': [{'name': static_name, 'expired': False, 'workflow_run': {'id': 101}}]},
        f'{ROOT_API}/actions/artifacts?name={started_name}&per_page=100&page=1': {'artifacts': []},
        f'{ROOT_API}/actions/runs/101': {**routes[RUN_PATH], 'id': 101,
                                         'head_repository': second['head']['repo']},
        f'{ROOT_API}/actions/runs/101/attempts/1/jobs?per_page=100&page=1': {'jobs': [{**job, 'id': 201, 'run_id': 101} if job['name'] == gate.ADMISSION_JOB
                   else copy.deepcopy(job) for job in routes[JOBS_PATH]['jobs']]},
    })
    identities, _ = gate.identity_matrix(signal, REPO, read=routes.__getitem__)
    assert identities == [{'number': 17, 'key': gate.source_key(pr)},
                          {'number': 18, 'key': gate.source_key(second)}]
    assert gate.dispatch_target(signal, REPO, **identities[0], read=routes.__getitem__)[0] == (100, 200)
    assert gate.dispatch_target(signal, REPO, **identities[1], read=routes.__getitem__)[0] is None
    routes[f'{ROOT_API}/pulls/18/reviews?per_page=100&page=1'] = [copy.deepcopy(REVIEW)]
    assert gate.dispatch_target(signal, REPO, **identities[1], read=routes.__getitem__)[0] == (101, 201)
    assert gate.dispatch_target(signal, REPO, number=18, key=identities[0]['key'], read=routes.__getitem__)[0] is None
    routes[RUN_PATH]['run_attempt'] = 2
    assert gate.dispatch_target(signal, REPO, **identities[0], read=routes.__getitem__)[0] is None


def test_other_fork_static_marker_cannot_admit(case):
    _, _, routes, _, _ = case
    routes[RUN_PATH]['head_repository'] = {'id': 456}
    assert not admit(case)
    assert dispatch(case) is None


def test_admission_ignores_missing_artifact_after_retry_but_requires_current_run(case):
    event, _, routes, _, _ = case
    routes[STATIC_PATH]['artifacts'] = []
    assert admit(case)
    assert dispatch(case) is None
    assert not gate.admit(event, REPO, MERGE, 100, 2, read=routes.__getitem__)[0]
    routes[RUN_PATH]['run_attempt'] = 2
    assert gate.admit(event, REPO, MERGE, 100, 2, read=routes.__getitem__)[0]
    routes[RUN_PATH]['id'] = 101
    assert not gate.admit(event, REPO, MERGE, 100, 2, read=routes.__getitem__)[0]


@pytest.mark.parametrize('change', [
    {'conclusion': 'skipped'}, {'run_id': 101}, {'run_attempt': 2}, {'id': None}, {'id': 0},
])
def test_dispatch_only_retries_unique_waiting_admission_job(case, change):
    _, _, routes, _, _ = case
    jobs = routes[JOBS_PATH]['jobs']
    next(job for job in jobs if job['name'] == gate.ADMISSION_JOB).update(change)
    assert dispatch(case) is None


def test_old_workflow_without_admission_job_cannot_be_dispatched(case):
    _, _, routes, _, _ = case
    routes[JOBS_PATH]['jobs'] = [job for job in routes[JOBS_PATH]['jobs']
                                 if job['name'] != gate.ADMISSION_JOB]
    assert dispatch(case) is None


def test_duplicate_waiting_job_or_static_job_fails_closed(case):
    _, _, routes, _, _ = case
    jobs = routes[JOBS_PATH]['jobs']
    job = next(job for job in jobs if job['name'] == gate.ADMISSION_JOB)
    jobs.append(copy.deepcopy(job))
    assert dispatch(case) is None
    jobs.pop()
    jobs.append(copy.deepcopy(jobs[0]))
    assert dispatch(case) is None
    assert not admit(case)


def test_admission_checks_prior_static_when_intermediate_attempt_does_not_run_it(case):
    event, _, routes, _, _ = case
    routes[STATIC_PATH]['artifacts'] = []
    routes[RUN_PATH]['run_attempt'] = 3
    routes[JOBS_PATH.replace('/attempts/1/', '/attempts/2/')] = {'jobs': []}
    assert gate.admit(event, REPO, MERGE, 100, 3, read=routes.__getitem__)[0]


def test_dispatch_cli_posts_only_admission_job_rerun(case, tmp_path, monkeypatch):
    _, signal, routes, pr, _ = case
    path = tmp_path / 'event.json'
    path.write_text(json.dumps(signal), encoding='utf-8')
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(path))
    monkeypatch.setenv('GITHUB_REPOSITORY', REPO)
    monkeypatch.setenv('REVIEW_FIRST_PR', str(pr['number']))
    monkeypatch.setenv('REVIEW_FIRST_KEY', gate.source_key(pr))
    monkeypatch.setattr(sys, 'argv', ['review_first.py', 'dispatch'])
    original = gate.dispatch_target
    monkeypatch.setattr(gate, 'dispatch_target',
                        lambda event, repo, **identity: original(event, repo, **identity, read=routes.__getitem__))
    calls = []
    monkeypatch.setattr(gate.subprocess, 'run', lambda args, **kwargs: calls.append((args, kwargs)))
    gate.main()
    assert calls == [(['gh', 'api', '--method', 'POST', f'{ROOT_API}/actions/jobs/200/rerun'],
                      {'check': True, 'timeout': 30})]
