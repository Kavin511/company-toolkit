"""Watchdog: checks every room once a day, keeps one health issue in the toolkit repo, reports reliability weekly,
and promotes the toolkit's `stable` tag once the canary room has run the newest code cleanly.

env: WATCHDOG_TOKEN (read Actions/Contents of the rooms), GITHUB_TOKEN + GITHUB_REPOSITORY (this repo), REPO_OWNER
"""
import base64, collections, csv, datetime as dt, io, json, os, sys, urllib.request

from . import core

KNOWN = {'source:installs', 'source:revenue'}


def gh(path, token=None, method='GET', body=None):
    req = urllib.request.Request('https://api.github.com' + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={'Authorization': 'Bearer ' + (token or os.environ['GITHUB_TOKEN']),
                                          'Accept': 'application/vnd.github+json'})
    raw = core.fetch(req, timeout=30)
    return json.loads(raw) if raw else {}


def state_file(repo, name, branch='company-state'):
    try:
        f = gh(f'/repos/{repo}/contents/{name}?ref={branch}', os.environ['WATCHDOG_TOKEN'])
        return base64.b64decode(f['content']).decode()
    except Exception:
        return None


def check_room(room, now):
    repo, problems = room['repo'], []
    tok = os.environ['WATCHDOG_TOKEN']
    try:
        runs = gh(f'/repos/{repo}/actions/workflows/company.yml/runs?per_page=10', tok).get('workflow_runs', [])
    except Exception as e:
        return {'room': room, 'problems': [f'cannot read its runs: {core.short_error(e)}'], 'health': None, 'runs': []}
    sched = [r for r in runs if r['event'] == 'schedule']
    last = runs[0] if runs else None
    if not sched or (now - dt.datetime.fromisoformat(sched[0]['created_at'].replace('Z', '+00:00'))).total_seconds() > 26 * 3600:
        problems.append('missed its daily run (no scheduled run in the last 26 hours)')
    if last and last['status'] == 'completed' and last['conclusion'] not in ('success', 'skipped'):
        problems.append(f'its last run {last["conclusion"]}: {last["html_url"]}')
    h = state_file(repo, 'health.json')
    health = json.loads(h) if h else None
    if health:
        age = (now.date() - dt.date.fromisoformat(health['date'])).days
        if age > 1:
            problems.append(f'its last completed shift is {age} days old')
        for agent, status in health.get('agents', {}).items():
            if status.startswith('failed'):
                problems.append(f'agent **{agent}** {status}')
        for src, err in health.get('sources_failed', {}).items():
            if f'source:{src}' not in KNOWN:
                problems.append(f'data source {src} failed: {err}')
    elif last:
        problems.append('no health record yet (it has not completed a shift with this toolkit version)')
    return {'room': room, 'problems': problems, 'health': health, 'runs': runs}


def upsert_health_issue(results, promoted):
    bad = [r for r in results if r['problems']]
    title = 'Company health'
    lines = [f'Checked {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC. '
             f'{len(results) - len(bad)} of {len(results)} apps healthy.\n']
    for r in results:
        name = r['room']['name']
        if r['problems']:
            lines.append(f'### ❌ {name}\n' + '\n'.join(f'- {p}' for p in r['problems']))
        else:
            did = '; '.join((r['health'] or {}).get('did', [])) or 'nothing due'
            lines.append(f'### ✅ {name}\nLast shift: {did}')
    if promoted:
        lines.append(f'\nToolkit: `stable` moved to {promoted[:7]} after the canary ran it cleanly.')
    lines.append('\nThis issue updates itself every morning; it is open while something is wrong and closes when all apps are healthy.')
    body = '\n\n'.join(lines)
    repo = os.environ['GITHUB_REPOSITORY']
    found = [i for i in gh(f'/repos/{repo}/issues?state=all&labels=health&per_page=10') if i['title'] == title]
    state = 'open' if bad else 'closed'
    if found:
        i = found[0]
        if i['body'] != body or i['state'] != state:
            gh(f'/repos/{repo}/issues/{i["number"]}', method='PATCH', body={'body': body, 'state': state})
            if state == 'open' and i['state'] == 'closed':
                gh(f'/repos/{repo}/issues/{i["number"]}/comments', method='POST',
                   body={'body': 'Reopened: ' + '; '.join(f'{r["room"]["name"]}: {r["problems"][0]}' for r in bad)})
    elif bad:
        owner = os.environ.get('REPO_OWNER') or repo.split('/')[0]
        gh(f'/repos/{repo}/issues', method='POST', body={'title': title, 'body': body, 'labels': ['health', 'needs-you'],
                                                          'assignees': [owner]})
    return body


def promote_canary(rooms, results):
    """Moves `stable` to main's head once the canary's latest run started after that commit and was fully healthy."""
    repo = os.environ['GITHUB_REPOSITORY']
    canary = next((r for r in results if r['room'].get('canary')), None)
    if not canary or canary['problems'] or not canary['runs']:
        return None
    head = gh(f'/repos/{repo}/commits/main')
    head_time = dt.datetime.fromisoformat(head['commit']['committer']['date'].replace('Z', '+00:00'))
    run = canary['runs'][0]
    if run['conclusion'] != 'success' or dt.datetime.fromisoformat(run['created_at'].replace('Z', '+00:00')) < head_time:
        return None
    if (canary['health'] or {}).get('date') != run['created_at'][:10]:
        return None
    try:
        cur = gh(f'/repos/{repo}/git/ref/tags/stable')['object']['sha']
    except Exception:
        cur = None
    if cur == head['sha']:
        return None
    if cur:
        gh(f'/repos/{repo}/git/refs/tags/stable', method='PATCH', body={'sha': head['sha'], 'force': True})
    else:
        gh(f'/repos/{repo}/git/refs', method='POST', body={'ref': 'refs/tags/stable', 'sha': head['sha']})
    return head['sha']


def weekly_report(results):
    tally = collections.defaultdict(lambda: [0, 0])
    since = str(dt.date.today() - dt.timedelta(days=7))
    incidents = []
    for r in results:
        text = state_file(r['room']['repo'], 'health.csv') or ''
        for row in csv.DictReader(io.StringIO(text)):
            if row['date'] < since or row['status'] in ('off', 'already done today') or row['agent'] in KNOWN:
                continue
            t = tally[row['agent']]
            t[1] += 1
            if row['status'].startswith('failed'):
                t[0] += 1
                incidents.append(f'{row["date"]} {r["room"]["name"]} · {row["agent"]}: {row["status"][8:][:160]}')
    table = '\n'.join(f'| {a} | {n - f}/{n} | {100 * (n - f) / n:.0f}% |' for a, (f, n) in sorted(tally.items()))
    days = {r['room']['name']: sum(1 for x in r['runs'] if x['created_at'][:10] >= since and x['conclusion'] == 'success')
            for r in results}
    body = (f'## Agent success, last 7 days (all apps)\n| Agent | OK / runs | Rate |\n|---|---|---|\n{table or "| none | | |"}\n\n'
            '## Successful shifts per app\n' + '\n'.join(f'- {k}: {v}' for k, v in days.items()) +
            '\n\n## Incidents\n' + ('\n'.join(f'- {i}' for i in incidents[-40:]) or '- none'))
    repo = os.environ['GITHUB_REPOSITORY']
    owner = os.environ.get('REPO_OWNER') or repo.split('/')[0]
    made = gh(f'/repos/{repo}/issues', method='POST', body={'title': f'Reliability: week to {dt.date.today()}', 'body': body,
                                                           'labels': ['report', 'reliability'], 'assignees': [owner]})
    gh(f'/repos/{repo}/issues/{made["number"]}', method='PATCH', body={'state': 'closed', 'state_reason': 'completed'})


def main():
    rooms = json.load(open(os.path.join(os.path.dirname(__file__), '..', 'rooms.json')))
    if not os.environ.get('WATCHDOG_TOKEN'):
        print('WATCHDOG_TOKEN missing: add a fine-grained token with Actions: read and Contents: read on the room repos.')
        sys.exit(1)
    now = dt.datetime.now(dt.timezone.utc)
    results = [check_room(r, now) for r in rooms]
    promoted = None
    try:
        promoted = promote_canary(rooms, results)
    except Exception as e:
        results.append({'room': {'name': 'Toolkit canary'}, 'problems': [f'promotion failed: {core.short_error(e)}'],
                        'health': None, 'runs': []})
    print(upsert_health_issue(results, promoted))
    if now.weekday() == 0 or 'weekly' in sys.argv:
        weekly_report(results)


if __name__ == '__main__':
    main()
