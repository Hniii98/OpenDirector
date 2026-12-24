"""Authorize a review-first retry; dispatch only from a trusted workflow."""
import argparse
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


def eligible_runs(repo, pr, prefix, *, read=api):
    head, candidate = pr['head']['sha'], pr['merge_commit_sha']
    name = f'review-first-{prefix}-{pr["number"]}-{candidate}'
    path = f'repos/{repo}/actions/artifacts?name={quote(name, safe="")}'
    for artifact in pages(path, 'artifacts', read=read):
        if artifact.get('name') != name or artifact.get('expired'):
            continue
        run_id = artifact['workflow_run']['id']
        run = read(f'repos/{repo}/actions/runs/{run_id}')
        if (workflow_path(run) == WORKFLOW and run.get('event') == 'pull_request'
                and run.get('head_sha') == head):
            yield run


def live_candidate(pr, head, merge_sha):
    return (pilot(pr) and pr.get('state') == 'open' and not pr.get('draft')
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


def static_success(jobs):
    return any(job.get('name') == 'checks / static' and
               job.get('conclusion') == 'success' for job in jobs)


def admit(event, repo, merge_sha, run_id, attempt, *, read=api):
    """Read-only admission on an explicit retry of the original PR workflow."""
    if attempt < 2:
        return False, 'initial PR event runs static only'
    pr_event = event['pull_request']
    pr = read(f'repos/{repo}/pulls/{int(pr_event["number"])}')
    if not live_candidate(pr, pr_event['head']['sha'], merge_sha):
        return False, 'live PR or merge candidate changed, closed, or draft'
    if not review_authorized(repo, pr, read=read):
        return False, 'no current independent PRECHECK PASS, or unresolved block'
    if not any(int(run['id']) == run_id for run in eligible_runs(repo, pr, 'static', read=read)):
        return False, 'static evidence for this original run and candidate is missing'
    for prior in range(attempt - 1, 0, -1):
        if static_success(attempt_jobs(repo, run_id, prior, read=read)):
            return True, 'review and previous static attempt verified'
    return False, 'no successful previous static job'


def dispatch_target(event, repo, *, read=api):
    """Revalidate live PR and select only its untouched static-only Release run."""
    signal = event['workflow_run']
    head = signal.get('head_sha', '')
    if ((workflow_path(signal), signal.get('event')) not in {
            (SIGNAL, 'pull_request_review'), (WORKFLOW, 'pull_request')}
            or not SHA.fullmatch(head)):
        return None, 'not a pilot wake'
    head_repo = signal.get('head_repository') or {}
    owner = (head_repo.get('owner') or {}).get('login')
    branch = signal.get('head_branch')
    if not owner or not branch or not isinstance(head_repo.get('id'), int):
        return None, 'missing source repository or branch identity'
    query = quote(f'{owner}:{branch}', safe='')
    matches = [
        pr for pr in pages(f'repos/{repo}/pulls?state=open&base=main&head={query}', read=read)
        if live_candidate(pr, head, pr.get('merge_commit_sha'))
        and pr['head']['ref'] == signal.get('head_branch')
        and (pr['head'].get('repo') or {}).get('id') == head_repo.get('id')
    ]
    if len(matches) != 1:
        return None, 'no unique current pilot PR'
    pr = matches[0]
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
    aggregate = [job.get('conclusion') for job in jobs if job.get('name') == 'checks / checks']
    if aggregate != ['failure']:
        return None, 'expected blocked aggregate is missing'
    heavy_names = ('checks / python', 'checks / python-native', 'checks / windows-cli',
                   'checks / frontend', 'checks / browser', 'checks / desktop')
    for name in heavy_names:
        matching = [job for job in jobs if job.get('name') == name]
        if len(matching) != 1 or matching[0].get('conclusion') != 'skipped':
            return None, 'original run is not a static-only attempt'
    current = read(f'repos/{repo}/pulls/{pr["number"]}')
    if not live_candidate(current, head, pr['merge_commit_sha']):
        return None, 'candidate changed before retry'
    return int(run['id']), 'review and static-only original run verified'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['admit', 'dispatch'])
    mode = parser.parse_args().mode
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text(encoding='utf-8'))
    repo = os.environ['GITHUB_REPOSITORY']
    if mode == 'dispatch':
        run_id, reason = dispatch_target(event, repo)
        print(reason)
        if run_id:
            subprocess.run(['gh', 'api', '--method', 'POST',
                            f'repos/{repo}/actions/runs/{run_id}/rerun'],
                           check=True, timeout=30)
            print(f'requested retry of original Release checks run {run_id}')
        return
    admitted, reason = admit(event, repo, os.environ['GITHUB_SHA'],
                              int(os.environ['GITHUB_RUN_ID']), int(os.environ['GITHUB_RUN_ATTEMPT']))
    print(reason)
    with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
        output.write(f'admitted={str(admitted).lower()}\n')
    if admitted:
        Path('review-first-started.txt').write_text(os.environ['GITHUB_SHA'] + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
