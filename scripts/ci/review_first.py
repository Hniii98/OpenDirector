"""Authorize a review-first retry; dispatch only from a trusted workflow."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import quote


PREFIX = 'ci-review-first/'
SHA = re.compile(r'[0-9a-f]{40}')
WORKFLOW = '.github/workflows/ci.yml'
SIGNAL = '.github/workflows/review-first-signal.yml'
ADMISSION_JOB = 'checks / review-first'
STATIC_JOB = 'checks / static'


def workflow_path(run):
    return (run.get('path') or '').partition('@')[0]


def pilot(pr):
    return pr['base']['ref'] == 'main' and pr['head']['ref'].casefold().startswith(PREFIX)


def verdict(review, head):
    if review.get('commit_id') != head:
        return None
    state = review.get('state', '').upper()
    if state not in {'COMMENTED', 'APPROVED', 'CHANGES_REQUESTED'} or not review.get('submitted_at'):
        return None
    if state == 'CHANGES_REQUESTED':
        return 'block'
    first = (review.get('body') or '').strip().splitlines()
    if first and first[0] == f'PRECHECK PASS {head}':
        return 'pass'
    if first and first[0] in {f'PRECHECK WITHHOLD {head}', f'PRECHECK REQUEST CHANGES {head}'}:
        return 'block'
    if state == 'APPROVED':
        return 'clear'
    return None


def api(path):
    return json.loads(subprocess.check_output(
        ['gh', 'api', path], text=True, timeout=30,
    ))


def pages(path, key=None, *, read=api):
    separator = '&' if '?' in path else '?'
    for number in range(1, 11):
        page = read(f'{path}{separator}per_page=100&page={number}')
        items = page[key] if key else page
        yield from items
        if len(items) < 100:
            return
    raise ValueError('API pagination limit exceeded; no admission')


def matching_run(run, pr):
    return (workflow_path(run) == WORKFLOW and run.get('event') == 'pull_request'
            and run.get('head_sha') == pr['head']['sha'] and run.get('head_branch') == pr['head']['ref']
            and (run.get('head_repository') or {}).get('id') == pr['head']['repo']['id'])


def eligible_runs(repo, pr, prefix, *, read=api):
    candidate = pr['merge_commit_sha']
    name = f'review-first-{prefix}-{pr["number"]}-{candidate}'
    path = f'repos/{repo}/actions/artifacts?name={quote(name, safe="")}'
    for artifact in pages(path, 'artifacts', read=read):
        if artifact.get('name') != name or artifact.get('expired'):
            continue
        run_id = artifact['workflow_run']['id']
        run = read(f'repos/{repo}/actions/runs/{run_id}')
        if matching_run(run, pr):
            yield run


def live_candidate(pr, head, merge_sha):
    return (pilot(pr) and pr.get('state') == 'open' and not pr.get('draft')
            and type((pr['head'].get('repo') or {}).get('id')) is int
            and pr['head']['repo']['id'] > 0
            and SHA.fullmatch(head or '') is not None
            and SHA.fullmatch(merge_sha or '') is not None
            and pr['head']['sha'] == head and pr.get('merge_commit_sha') == merge_sha)


def review_authorized(repo, pr, *, read=api):
    head, number = pr['head']['sha'], pr['number']
    latest = {}
    submitted = sorted(pages(f'repos/{repo}/pulls/{number}/reviews', read=read),
                       key=lambda review: (review.get('submitted_at') or '', int(review['id'])))
    for review in submitted:
        login = review['user']['login'].casefold()
        if login == pr['user']['login'].casefold():
            continue
        if review.get('author_association') not in {'OWNER', 'MEMBER', 'COLLABORATOR'}:
            continue
        decision = verdict(review, head)
        if not decision:
            continue
        if decision != 'clear' or latest.get(login) != 'pass':
            latest[login] = decision
    authorized = []
    for login, decision in latest.items():
        if decision == 'clear':
            continue
        permission = read(f'repos/{repo}/collaborators/{quote(login, safe="")}/permission')
        if permission.get('permission') in {'write', 'maintain', 'admin'}:
            authorized.append(decision)
    return 'pass' in authorized and 'block' not in authorized


def attempt_jobs(repo, run_id, attempt, *, read=api):
    return list(pages(f'repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs',
                      'jobs', read=read))


def unique_job(jobs, name):
    matches = [job for job in jobs if job.get('name') == name]
    return matches[0] if len(matches) == 1 else None


def static_success(jobs):
    return (unique_job(jobs, STATIC_JOB) or {}).get('conclusion') == 'success'


def admit(event, repo, merge_sha, run_id, attempt, *, read=api):
    """Read-only admission on an explicit retry of the original PR workflow."""
    if attempt < 2:
        return False, 'initial PR event runs static only'
    pr_event = event['pull_request']
    pr = read(f'repos/{repo}/pulls/{int(pr_event["number"])}')
    if (not live_candidate(pr, pr_event['head']['sha'], merge_sha)
            or source_key(pr) != source_key(pr_event)):
        return False, 'live PR or merge candidate changed, closed, or draft'
    if not review_authorized(repo, pr, read=read):
        return False, 'no current independent PRECHECK PASS, or unresolved block'
    run = read(f'repos/{repo}/actions/runs/{run_id}')
    if (run.get('id') != run_id or run.get('run_attempt') != attempt
            or not matching_run(run, pr)):
        return False, 'retry does not belong to this exact Release run and source'
    for prior in range(attempt - 1, 0, -1):
        if static_success(attempt_jobs(repo, run_id, prior, read=read)):
            return True, 'review and previous static attempt verified'
    return False, 'no successful previous static job'


def source_key(pr):
    source = pr['head']['repo']['id']
    return hashlib.sha256(json.dumps([source, pr['head']['ref'], pr['head']['sha']]).encode('utf-8')).hexdigest()


def dispatch_candidates(event, repo, *, read=api):
    signal = event['workflow_run']
    head = signal.get('head_sha', '')
    kind = (workflow_path(signal), signal.get('event'))
    if (kind not in {(SIGNAL, 'pull_request_review'), (WORKFLOW, 'pull_request')}
            or not SHA.fullmatch(head or '')):
        return [], 'not a pilot wake'
    head_repo = signal.get('head_repository') or {}
    owner = (head_repo.get('owner') or {}).get('login')
    branch = signal.get('head_branch')
    source = head_repo.get('id')
    upstream = (event.get('repository') or {}).get('id')
    if (not owner or not isinstance(branch, str) or not branch.casefold().startswith(PREFIX)
            or type(source) is not int or source <= 0 or type(upstream) is not int or upstream <= 0):
        return [], 'missing source repository or branch identity'

    use_live_sources = kind == (SIGNAL, 'pull_request_review') and source == upstream
    path = f'repos/{repo}/pulls?state=open&base=main'
    if not use_live_sources:
        path += f'&head={quote(f"{owner}:{branch}", safe="")}'
    matches = []
    for pr in pages(path, read=read):
        actual_source = (pr['head'].get('repo') or {}).get('id')
        if (live_candidate(pr, head, pr.get('merge_commit_sha'))
                and pr['head']['ref'] == branch
                and type(actual_source) is int and actual_source > 0
                and (use_live_sources or actual_source == source)):
            matches.append(pr)
    if len(matches) > 256:
        return [], 'too many matching pilot PRs; no admission'
    return matches, 'resolved live pilot candidates' if matches else 'no current pilot PR'


def identity_matrix(event, repo, *, read=api):
    matches, reason = dispatch_candidates(event, repo, read=read)
    return [{'number': pr['number'], 'key': source_key(pr)} for pr in matches], reason


def dispatch_target(event, repo, *, number=None, key=None, read=api):
    """Revalidate one live PR and select only its waiting admission job."""
    matches, reason = dispatch_candidates(event, repo, read=read)
    if not matches:
        return None, reason
    if number is not None or key is not None:
        matches = [pr for pr in matches if pr['number'] == number and source_key(pr) == key]
    if len(matches) != 1:
        return None, 'no unique current pilot PR for this identity'
    pr = matches[0]
    head = pr['head']['sha']
    if not review_authorized(repo, pr, read=read):
        return None, 'waiting for eligible current PRECHECK PASS'
    if any(eligible_runs(repo, pr, 'started', read=read)):
        return None, 'this candidate already admitted; use existing run for retry'
    runs = list(eligible_runs(repo, pr, 'static', read=read))
    if len(runs) != 1:
        return None, 'no unique original static run'
    run = runs[0]
    if run.get('run_attempt') != 1:
        return None, 'automatic retry already attempted; manual retry only'
    if run.get('status') != 'completed' or run.get('conclusion') != 'failure':
        return None, 'original static-only run has not finished waiting'
    jobs = attempt_jobs(repo, int(run['id']), int(run['run_attempt']), read=read)
    if not static_success(jobs):
        return None, 'static did not pass on latest attempt'
    admission = unique_job(jobs, ADMISSION_JOB)
    if (not admission or admission.get('conclusion') != 'failure'
            or admission.get('run_id') != run['id'] or admission.get('run_attempt') != 1
            or type(admission.get('id')) is not int or admission['id'] <= 0):
        return None, 'expected waiting admission job is missing'
    aggregate = unique_job(jobs, 'checks / checks')
    if (aggregate or {}).get('conclusion') != 'failure':
        return None, 'expected blocked aggregate is missing'
    heavy_names = ('checks / python', 'checks / python-native', 'checks / windows-cli',
                   'checks / frontend', 'checks / browser', 'checks / desktop')
    for name in heavy_names:
        matching = [job for job in jobs if job.get('name') == name]
        if len(matching) != 1 or matching[0].get('conclusion') != 'skipped':
            return None, 'original run is not a static-only attempt'
    current = read(f'repos/{repo}/pulls/{pr["number"]}')
    if not live_candidate(current, head, pr['merge_commit_sha']) or source_key(current) != source_key(pr):
        return None, 'candidate changed before retry'
    return (int(run['id']), admission['id']), 'review and static-only original run verified'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['admit', 'identify', 'dispatch'])
    mode = parser.parse_args().mode
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text(encoding='utf-8'))
    repo = os.environ['GITHUB_REPOSITORY']
    if mode == 'identify':
        matrix, reason = identity_matrix(event, repo)
        print(reason)
        with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
            output.write(f"ready={str(bool(matrix)).lower()}\n")
            output.write(f"matrix={json.dumps({'include': matrix}, separators=(',', ':'))}\n")
        return
    if mode == 'dispatch':
        target, reason = dispatch_target(event, repo, number=int(os.environ['REVIEW_FIRST_PR']),
                                         key=os.environ['REVIEW_FIRST_KEY'])
        print(reason)
        if target:
            run_id, job_id = target
            subprocess.run(['gh', 'api', '--method', 'POST',
                            f'repos/{repo}/actions/jobs/{job_id}/rerun'],
                           check=True, timeout=30)
            print(f'requested admission job {job_id} and downstream checks in original Release run {run_id}')
        return
    admitted, reason = admit(event, repo, os.environ['GITHUB_SHA'],
                              int(os.environ['GITHUB_RUN_ID']), int(os.environ['GITHUB_RUN_ATTEMPT']))
    print(reason)
    if not admitted:
        raise SystemExit(reason)
    Path('review-first-started.txt').write_text(os.environ['GITHUB_SHA'] + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
