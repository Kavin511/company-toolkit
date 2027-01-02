"""Release train and staged rollout.

Every day (`release.cadence` "daily", the default) or on Thursday ("weekly"), or with force=release on the default
branch: if app code changed since the last company release, bump the version, write release notes in every listing
language, build and sign the bundle, refuse new permissions, upload it to production at the first step, then commit
the bump and tag it.
Every day: sync with what Play says, then move a live rollout through its steps (daily: 20% -> 100% after a day with
users; weekly: 10% -> 50% -> 100%) while no new crash appears in that version, or halt it when one does. On the daily
cadence, code merged while a rollout is still staged ships the next morning and replaces it.
"""
import base64, csv, datetime as dt, glob, json, os, re, subprocess, urllib.parse, urllib.request

from . import agents, collect, core

P = collect.PUBLISHER
UPLOAD = 'https://androidpublisher.googleapis.com/upload/androidpublisher/v3/applications/'
STEPS = [0.1, 0.5, 1.0]
DAILY_STEPS = [0.2, 1.0]
NON_CODE = ['public', 'docs', 'company.json', '.github', 'play-listing', 'play-store', 'fastlane', 'marketing', 'store',
            'site', 'tools', 'scripts', 'backend', 'README.md', 'CLAUDE.md']
APP_FILES = ['*.kt', '*.java', '*.kts', '*.gradle', '*.toml', '*.xml', '*.pro', '*.properties', '*.json', '*.png',
             '*.webp', '*.jpg', '*.ttf', '*.otf', '*.so', '*.aidl', '*.proto']
CODE_PATTERN = r'(versionCode\s*=?\s*)(\d+)'
NAME_PATTERN = r'(versionName\s*=?\s*")([^"]+)'
MANIFESTS = ['app/build/intermediates/merged_manifest/release/*/AndroidManifest.xml',
             'app/build/intermediates/merged_manifests/release/*/AndroidManifest.xml']


def rel_cfg(cfg):
    return {'build': './gradlew :app:bundleRelease', 'bundle': 'app/build/outputs/bundle/release/*.aab',
            'mapping': 'app/build/outputs/mapping/release/mapping.txt', 'java': '17', 'version_file': 'app/build.gradle.kts',
            'files': {}, 'env': [], 'halt_users': 3, 'allow_permissions': [], 'cadence': 'daily', **(cfg.get('release') or {})}


def pace(r):
    """Rollout steps and the days to wait at each, for the room's cadence."""
    if r['cadence'] == 'daily':
        return {'steps': DAILY_STEPS, 'seen': 1, 'unseen': 1, 'later': 1, 'when': 'the next day',
                'plan': 'The rollout moves to 100% after a day at 20% with no new crash in this version; a new crash '
                        'halts it. Code merged meanwhile '
                        'ships the morning after it reaches 100%, or at once if it is halted.'}
    return {'steps': STEPS, 'seen': 3, 'unseen': 5, 'later': 2, 'when': 'next Thursday',
            'plan': 'The rollout moves to 50% after three days with users and no new crash in this version, and to 100% '
                    'two days later; a new crash halts it.'}


def pct(x):
    return f'{round(x * 100)}%'


def secret(cfg, name):
    sec = json.loads(os.environ.get('SOCIAL_SECRETS') or '{}')
    return sec.get((cfg.get('secret_prefix') or '') + name) or sec.get(name)


def missing_secrets(cfg):
    r = rel_cfg(cfg)
    need = list(r['files'].values()) + list(r['env']) + ([r['repo_token_secret']] if r.get('repo_token_secret') else [])
    return [s for s in need if not secret(cfg, s)]


def git(root, *args, check=True):
    out = subprocess.run(['git', '-C', root, *args], capture_output=True, text=True)
    if check and out.returncode:
        raise RuntimeError(f'git {args[0]} failed: {out.stderr.strip()[:300]}')
    return out.stdout.strip()


def load(state):
    p = os.path.join(state, 'release.json')
    return json.load(open(p)) if os.path.exists(p) else {}


def save(state, st, dry=False):
    if not dry:
        json.dump(st, open(os.path.join(state, 'release.json'), 'w'), indent=1)


def last_release(root, st):
    """The company's last released commit; the first train only records a baseline, because old tags do not
    reliably match what is live on Play."""
    c = st.get('commit')
    return c if c and subprocess.run(['git', '-C', root, 'cat-file', '-e', c + '^{commit}']).returncode == 0 else None


def code_commits(root, since):
    excl = [f':(exclude){p}' for p in NON_CODE]
    log = git(root, 'log', '--no-merges', '--format=%h %s', f'{since}..HEAD', '--', *APP_FILES, *excl)
    return [l for l in log.split('\n') if l and '[skip ci]' not in l]


def added_lines(root, since, *paths):
    diff = git(root, 'diff', f'{since}..HEAD', '--', *paths, check=False)
    return [l[1:].strip() for l in diff.split('\n') if l.startswith('+') and not l.startswith('+++')]


def with_edit(api, pkg, fn):
    e = api.call(f'{P}{pkg}/edits', {})['id']
    try:
        return fn(e)
    finally:
        try:
            api.call(f'{P}{pkg}/edits/{e}', method='DELETE')
        except Exception:
            pass


def play_state(api, pkg):
    def read(e):
        tracks = api.call(f'{P}{pkg}/edits/{e}/tracks').get('tracks', [])
        codes = [int(c) for t in tracks if not t['track'].startswith('wear:') for r in t.get('releases', [])
                 for c in r.get('versionCodes', [])]
        codes += [int(b['versionCode']) for b in api.call(f'{P}{pkg}/edits/{e}/bundles').get('bundles', [])]
        codes = [c for c in codes if c < WEAR_CODES]
        langs = [l['language'] for l in api.call(f'{P}{pkg}/edits/{e}/listings').get('listings', [])]
        prod = next((t.get('releases', []) for t in tracks if t['track'] == 'production'), [])
        return max(codes or [0]), langs, prod
    return with_edit(api, pkg, read)


def bump(root, r):
    path = os.path.join(root, r['version_file'])
    src = open(path).read()
    code_re, name_re = r.get('code_pattern', CODE_PATTERN), r.get('name_pattern', NAME_PATTERN)
    mc, mn = re.search(code_re, src), re.search(name_re, src)
    if not mc or not mn:
        raise RuntimeError(f'version not found in {r["version_file"]}')
    return path, src, int(mc.group(2)), mn.group(2), code_re, name_re


def next_name(name):
    m = re.match(r'(.*?)(\d+)(\D*)$', name)
    return f'{m.group(1)}{int(m.group(2)) + 1}{m.group(3)}' if m else name + '.1'


def utf16(s):
    return len(s.encode('utf-16-le')) // 2


WEAR_CODES = 1_000_000
FALLBACK_NOTES = 'Fixes and improvements to stability.'


def notes(cfg, langs, commits, shipped):
    words = agents.BANNED_ALWAYS + cfg.get('banned_words', []) + cfg.get('competitors', []) + ['best']
    prompt = f"""Write Google Play "What's new" notes for {cfg['name']}. Changes since the last release (developer commit
subjects): {json.dumps(commits[:40])}. Issues closed for users: {json.dumps(shipped[:15])}.
Facts about the app: {cfg['facts'][:1200]}
Write for users: 2-4 short lines on what they will notice; skip internal changes; if nothing is user-visible, say
"Fixes and improvements to stability." Honest, no hype, no "best", no promises. Never write these, in any language,
even inside a longer word or to say the app does not do it: {json.dumps(words, ensure_ascii=False)}. One version per language code:
{json.dumps(langs)}. Each ≤ 400 characters. Return JSON: {{"notes": {{"<language code>": "text"}}, "summary": "one line in English"}}"""
    p, err = core.ask_json(prompt)
    if err:
        english = next((l for l in ('en-US', 'en-GB', 'en-IN') if l in langs), None)
        if not english:
            return None, None, f'release notes failed: {err}'
        return {english: FALLBACK_NOTES}, f'release notes model failed ({err[:80]}); shipped with the fallback note', None
    out, bad = {}, agents.banned(cfg, ['best'])
    for lang in langs:
        t = (p.get('notes') or {}).get(lang, '').strip()
        if not t or utf16(t) > 500 or bad.search(t):
            return None, None, f'release notes for {lang} missing, too long or broke a content rule'
        out[lang] = t
    return out, p.get('summary', ''), None


def write_files(cfg, root, r):
    made = []
    for path, name in r['files'].items():
        full = os.path.join(root, path)
        os.makedirs(os.path.dirname(full) or '.', exist_ok=True)
        data = secret(cfg, name)
        with open(full, 'wb') as f:
            f.write(base64.b64decode(data) if name.endswith('_B64') else data.encode())
        os.chmod(full, 0o600)
        made.append(full)
    return made


def build(cfg, root, r, key_path=None):
    """Runs the release build with only the secrets it needs; the Play key is off disk while third-party build code runs."""
    env = {k: v for k, v in os.environ.items() if k not in ('SOCIAL_SECRETS', 'GITHUB_TOKEN', 'GEMINI_API_KEY')}
    env.update({k: secret(cfg, k) for k in r['env']})
    jh = os.environ.get(f'JAVA_HOME_{r["java"]}_X64')
    if jh:
        env['JAVA_HOME'] = jh
    key = open(key_path).read() if key_path and os.path.exists(key_path) else None
    if key:
        os.remove(key_path)
    try:
        p = subprocess.run(r['build'], shell=True, cwd=root, env=env, capture_output=True, text=True, timeout=3000)
    finally:
        if key:
            old = os.umask(0o077)
            open(key_path, 'w').write(key)
            os.umask(old)
    if p.returncode:
        tail = '\n'.join((p.stdout + p.stderr).strip().split('\n')[-40:])
        raise RuntimeError(f'build failed:\n```\n{tail[-3500:]}\n```')
    aabs = glob.glob(os.path.join(root, r['bundle']))
    if not aabs:
        raise RuntimeError(f'build produced no bundle at {r["bundle"]}')
    return aabs[0]


def merged_permissions(root):
    for pat in MANIFESTS:
        for f in glob.glob(os.path.join(root, pat)):
            return sorted(set(re.findall(r'<uses-permission(?:-sdk-23)?[^>]*?android:name="([^"]+)"', open(f).read(), re.S)))
    return None


def upload(api, pkg, aab, mapping, vc, name, release_notes, fraction):
    step = ['opening a draft']

    def go(e):
        step[0] = 'uploading the bundle'
        req = urllib.request.Request(f'{UPLOAD}{pkg}/edits/{e}/bundles?uploadType=media', data=open(aab, 'rb').read(),
                                     method='POST', headers={'Authorization': 'Bearer ' + api.tok,
                                                             'Content-Type': 'application/octet-stream'})
        with urllib.request.urlopen(req, timeout=900) as resp:
            got = json.loads(resp.read())['versionCode']
        if int(got) != vc:
            raise RuntimeError(f'uploaded bundle has versionCode {got}, expected {vc}')
        if mapping and os.path.exists(mapping):
            step[0] = 'uploading the mapping file'
            req = urllib.request.Request(f'{UPLOAD}{pkg}/edits/{e}/apks/{vc}/deobfuscationFiles/proguard?uploadType=media',
                                         data=open(mapping, 'rb').read(), method='POST',
                                         headers={'Authorization': 'Bearer ' + api.tok, 'Content-Type': 'application/octet-stream'})
            urllib.request.urlopen(req, timeout=600).read()
        step[0] = 'setting the production release'
        api.call(f'{P}{pkg}/edits/{e}/tracks/production', {'track': 'production', 'releases': [{
            'name': name, 'versionCodes': [str(vc)], 'status': 'inProgress', 'userFraction': fraction,
            'releaseNotes': [{'language': k, 'text': v} for k, v in release_notes.items()]}]}, method='PUT')
        step[0] = 'committing the draft'
        api.call(f'{P}{pkg}/edits/{e}:commit', {})
    try:
        with_edit(api, pkg, go)
    except Exception as e:
        raise RuntimeError(f'{core.short_error(e)} (while {step[0]})') from e


def on_production(api, pkg, vc):
    return next((r for r in play_state(api, pkg)[2] if str(vc) in r.get('versionCodes', [])), None)


def set_track(api, pkg, vc, status, fraction=None):
    def go(e):
        rels = api.call(f'{P}{pkg}/edits/{e}/tracks/production').get('releases', [])
        mine = [r for r in rels if str(vc) in r.get('versionCodes', [])]
        if not mine:
            raise RuntimeError(f'version {vc} is not on the production track')
        mine[0]['status'] = status
        mine[0].pop('userFraction', None)
        if fraction is not None and status in ('inProgress', 'halted'):
            mine[0]['userFraction'] = fraction
        api.call(f'{P}{pkg}/edits/{e}/tracks/production', {'track': 'production',
                                                             'releases': mine if status == 'completed' else rels}, method='PUT')
        api.call(f'{P}{pkg}/edits/{e}:commit', {})
    with_edit(api, pkg, go)


def default_branch(root):
    if os.environ.get('GITHUB_TOKEN') and os.environ.get('GITHUB_REPOSITORY') and os.path.samefile(
            root, os.environ.get('GITHUB_WORKSPACE', root)):
        return core.github('GET', '')['default_branch']
    head = git(root, 'symbolic-ref', '--short', 'refs/remotes/origin/HEAD', check=False)
    return head.split('/', 1)[1] if '/' in head else git(root, 'rev-parse', '--abbrev-ref', 'HEAD')


def push(cfg, root, r, branch, tag):
    """Rebases the bump onto anything merged during the build, then pushes branch and tag together."""
    if r.get('repo_token_secret'):
        remote = git(root, 'remote', 'get-url', 'origin')
        repo = re.search(r'github\.com[/:](.+?)(?:\.git)?$', remote).group(1)
        git(root, 'remote', 'set-url', 'origin', f'https://x-access-token:{secret(cfg, r["repo_token_secret"])}@github.com/{repo}.git')
    bot = ['-c', 'user.name=github-actions[bot]', '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com']
    remote_tag = git(root, 'ls-remote', '--tags', 'origin', f'refs/tags/{tag}', check=False)
    for _ in range(3):
        git(root, 'fetch', '-q', 'origin', branch)
        if subprocess.run(['git', '-C', root, *bot, 'rebase', '-q', 'FETCH_HEAD'], capture_output=True).returncode:
            git(root, 'rebase', '--abort', check=False)
            return 'the version bump conflicts with a change merged during the build'
        refs = [f'HEAD:{branch}']
        if not remote_tag:
            git(root, 'tag', '-f', tag)
            refs.append(f'refs/tags/{tag}')
        p = subprocess.run(['git', '-C', root, 'push', '-q', '--atomic', 'origin', *refs], capture_output=True, text=True)
        if p.returncode == 0:
            return None if not remote_tag else f'tag {tag} already existed on the remote and was left as it is'
    return 'push rejected three times'


def regression(state, today, head):
    """(hold reason or None, report line) from the office's device regression run this morning (office/regress.py)."""
    try:
        reg = json.load(open(os.path.join(state, 'regression.json')))
    except (OSError, ValueError):
        reg = {}
    if reg and reg.get('date') != str(today):
        return ('release train held: no device regression ran this morning, and a release is not shipped to people '
                'untested; the next train ships after a run passes'), ''
    if not reg:
        return None, 'Device regression: no run this morning, so this release is not device-tested.'
    if reg.get('result') == 'fail':
        return (f'release train held: this morning\'s device regression did not pass on `{reg["sha"][:8]}`; the office opened '
                'a `dev` issue for it and the next train ships after a run passes'), ''
    if reg.get('result') != 'pass':
        return (f'release train held: this morning\'s device regression could not run ({reg.get("summary", "")[:200]}), '
                'and a release is not shipped to people untested; the next train ships after a run passes'), ''
    later = '' if reg['sha'] == head else ' (commits merged after that run are not device-tested)'
    return None, f'Device regression: {reg["summary"]} on `{reg["sha"][:8]}`{later}.'


def train(api_factory, cfg, state, root, force, desk, dry, key_path=None):
    """Returns (done line or None, list of needs)."""
    r, today = rel_cfg(cfg), dt.date.today()
    p = pace(r)
    if not cfg.get('release') or not (r['cadence'] == 'daily' or today.weekday() == 3 or force):
        return None, []
    st = load(state)
    if st.get('status') == 'inProgress':
        return f'release train waits: v{st["name"]} is still rolling out and the next version ships once it reaches 100%', []
    branch = default_branch(root)
    current = git(root, 'rev-parse', '--abbrev-ref', 'HEAD')
    if current not in (branch, 'HEAD'):
        return None, [f'Release train refused: it only ships the default branch `{branch}`, this run is on `{current}`.']
    miss = missing_secrets(cfg)
    if miss:
        return None, [f'Release train blocked: missing secret(s) {", ".join(miss)} (see the setup checklist).']
    since = last_release(root, st)
    if not since:
        st['commit'] = git(root, 'rev-parse', 'HEAD')
        save(state, st, dry)
        return (f'release train: first run, baseline recorded at {st["commit"][:7]}; from {p["when"]} it ships '
                'app code merged after it'), []
    commits = code_commits(root, since)
    if not commits:
        return f'release train: no app code changed since {since[:7]}, nothing to ship', []
    held, tested = regression(state, today, git(root, 'rev-parse', 'HEAD'))
    if held:
        return held, []
    api = api_factory()
    play_max, langs, prod = play_state(api, cfg['package'])
    if any(x.get('status') == 'inProgress' and (r['cadence'] != 'daily' or str(st.get('vc')) not in x.get('versionCodes', []))
           for x in prod):
        return None, ['Release train skipped: a production rollout started outside the company is still in progress; '
                      'finish or halt it in Play Console.']
    path, src, code, name, code_re, name_re = bump(root, r)
    vc, new_name = max(play_max, code) + 1, next_name(name)
    shipped = []
    if os.environ.get('GITHUB_TOKEN') and not dry:
        when = git(root, 'log', '-1', '--format=%cI', since, check=False)
        shipped = [f'#{i["number"]} {i["title"]}' for i in core.github('GET', f'/issues?state=closed&labels=dev&since={when}&per_page=50')
                   if (i.get('closed_at') or '') >= when]
    rn, summary, err = notes(cfg, langs, commits, shipped)
    if err:
        return None, [f'Release train stopped: {err}']
    deps = [l for l in added_lines(root, since, '*.gradle', '*.gradle.kts', '*.toml')
            if re.search(r'implementation|api\(|^[a-z0-9-]+\s*=\s*\{', l)]
    if dry:
        return f'release train (dry run): would ship v{new_name} ({vc}) with {len(commits)} commit(s)', []
    open(path, 'w').write(re.sub(name_re, lambda m: m.group(1) + new_name, re.sub(code_re, lambda m: m.group(1) + str(vc), src, 1), 1))
    made = write_files(cfg, root, r)
    try:
        aab = build(cfg, root, r, key_path)
    except Exception as e:
        git(root, 'checkout', '--', r['version_file'], check=False)
        return None, [f'Release train failed to build v{new_name}: {e}']
    finally:
        for f in made:
            os.remove(f)
    perms = merged_permissions(root)
    known = st.get('permissions')
    new_perms = [p for p in (perms or []) if known is not None and p not in known and p not in r['allow_permissions']]
    if perms is None or new_perms:
        git(root, 'checkout', '--', r['version_file'], check=False)
        why = ('the merged manifest was not found, so permissions could not be checked' if perms is None else
               'new permission(s) in the merged manifest need your decision and the Play Console declaration:\n' +
               '\n'.join(f'  - `{p}`' for p in new_perms) + '\n  Add each to `release.allow_permissions` in company.json '
               'once declared; the next train ships it.')
        return None, [f'Release train stopped before upload: {why}']
    api = api_factory()
    try:
        upload(api, cfg['package'], aab, os.path.join(root, r['mapping']), vc, new_name, rn, p['steps'][0])
    except Exception as e:
        live = None
        try:
            live = on_production(api_factory(), cfg['package'], vc)
        except Exception:
            pass
        if not live:
            git(root, 'checkout', '--', r['version_file'], check=False)
            who = ''
            if 'HTTP 403' in str(e) and key_path:
                try:
                    who = f', as Play service account {json.load(open(key_path), strict=False)["client_email"]}'
                except Exception:
                    pass
            return None, [f'Release train failed to upload v{new_name}: {core.short_error(e)}{who}']
    st = {'vc': vc, 'name': new_name, 'uploaded': str(today), 'changed': str(today), 'fraction': p['steps'][0],
          'status': 'inProgress', 'commit': since, 'shipped': shipped, 'summary': summary, 'permissions': perms,
          'halted_issues': st.get('halted_issues', [])}
    save(state, st)
    with open(os.path.join(state, 'releases.csv'), 'a', newline='') as f:
        csv.writer(f, lineterminator='\n').writerow([today, new_name, vc, len(commits), f'uploaded at {pct(p["steps"][0])}'])
    needs = []
    git(root, 'add', r['version_file'])
    git(root, '-c', 'user.name=github-actions[bot]', '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com',
        'commit', '-qm', f'Release v{new_name} ({vc}) [skip ci]\n\n{summary}')
    try:
        problem = push(cfg, root, r, branch, f'v{new_name}')
    except Exception as e:
        problem = core.short_error(e)
    if problem and problem.startswith('tag '):
        needs.append(f'v{new_name} shipped and its bump was pushed, but {problem}.')
        problem = None
    if problem:
        needs.append(f'v{new_name} ({vc}) is on Play at {pct(p["steps"][0])}, but its version bump was not pushed ({problem}). Set versionCode '
                     f'{vc} / versionName {new_name} on `{branch}` and tag `v{new_name}`; the company continues the rollout either way.')
    else:
        st['commit'] = git(root, 'rev-parse', 'HEAD')
        save(state, st)
    body = (f'**v{new_name} ({vc})** uploaded to production at **{pct(p["steps"][0])}**. Play reviews it first. {p["plan"]}\n\n'
            f'{summary}\n\n{tested}\n\n## Commits\n' + '\n'.join(f'- {c}' for c in commits[:30]) +
            ('\n\n## Dev issues shipped\n' + '\n'.join(f'- {s}' for s in shipped) if shipped else '') +
            ('\n\n## New dependencies (check them)\n' + '\n'.join(f'- `{d}`' for d in deps[:20]) if deps else '') +
            ('\n\n## Permissions\nFirst company release: these are now the approved set.\n' + '\n'.join(f'- `{p}`' for p in perms)
             if known is None else '') +
            '\n\n## Release notes\n' + '\n'.join(f'- **{k}**: {v}' for k, v in rn.items()))
    desk.report('Release', f'v{new_name} at {pct(p["steps"][0])}', body)
    return f'release v{new_name} ({vc}) uploaded at {pct(p["steps"][0])}', needs


def exposure(api, pkg, vc):
    """Distinct users on this version in the latest days Play reports, or None when Play gives no per-version data."""
    base = collect.REPORTING + pkg
    fresh = api.call(f'{base}/crashRateMetricSet')['freshnessInfo']['freshnesses']
    end = next(f['latestEndTime'] for f in fresh if f['aggregationPeriod'] == 'DAILY')
    end_day = dt.date(end['year'], end['month'], end['day']) - dt.timedelta(days=1)
    start = end_day - dt.timedelta(days=6)
    d = lambda x: {'year': x.year, 'month': x.month, 'day': x.day, 'timeZone': {'id': 'America/Los_Angeles'}}
    rows = api.call(f'{base}/crashRateMetricSet:query', {'timelineSpec': {'aggregationPeriod': 'DAILY', 'startTime': d(start),
                    'endTime': d(end_day)}, 'dimensions': ['versionCode'], 'metrics': ['distinctUsers']}).get('rows', [])
    if not rows:
        return None
    return sum(float(m['decimalValue']['value']) for r in rows
               if any(x.get('stringValue') == str(vc) for x in r.get('dimensions', []))
               for m in r['metrics'] if 'decimalValue' in m)


def version_issues(api, pkg, vc):
    out = []
    for kind in ('CRASH', 'ANR'):
        f = urllib.parse.quote(f'errorIssueType = {kind} AND versionCode = {vc}')
        for i in api.call(f'{collect.REPORTING}{pkg}/errorIssues:search?pageSize=100&filter={f}').get('errorIssues', []):
            out.append({'id': i['name'].rsplit('/', 1)[-1], 'type': kind, 'cause': i.get('cause', ''),
                        'location': i.get('location', ''), 'users': int(i.get('distinctUsers', 0) or 0),
                        'first_version': (i.get('firstAppVersion') or {}).get('versionCode'), 'uri': i.get('issueUri', '')})
    return out


def rollout(api, cfg, state, desk, dry):
    """Daily: sync with Play, then advance or halt. Returns (done line, needs, dev issue or None, announce)."""
    st = load(state)
    if st.get('status') not in ('inProgress', 'halted'):
        return None, [], None, None
    r, today, vc, pkg = rel_cfg(cfg), dt.date.today(), st['vc'], cfg['package']
    p = pace(r)
    live = on_production(api, pkg, vc)
    if not live:
        st['status'] = 'superseded'
        save(state, st, dry)
        return f'v{st["name"]} is no longer on the production track (replaced in Play Console); rollout tracking stopped', [], None, None
    play_status, play_fraction = live.get('status'), live.get('userFraction')
    if play_status == 'completed' and st['status'] != 'completed':
        st.update(status='completed', fraction=1.0, changed=str(today))
        save(state, st, dry)
        return f'v{st["name"]} was completed in Play Console', [], None, None
    if play_status == 'halted' and st['status'] != 'halted':
        st.update(status='halted', changed=str(today))
        save(state, st, dry)
        return f'v{st["name"]} was halted in Play Console', [], None, None
    if play_status == 'inProgress' and st['status'] == 'halted':
        st.update(status='inProgress', fraction=play_fraction or st['fraction'], changed=str(today))
        save(state, st, dry)
    if st['status'] != 'inProgress':
        return None, [], None, None
    if play_fraction and abs(play_fraction - st['fraction']) > 1e-6:
        st['fraction'] = play_fraction
    issues = version_issues(api, pkg, vc)
    serious = [i for i in issues if i['users'] >= r['halt_users'] and
               (str(i['first_version']) == str(vc) or i['id'] in st.get('halted_issues', []))]
    if serious:
        if not dry:
            set_track(api, pkg, vc, 'halted', st['fraction'])
        st.update(status='halted', changed=str(today),
                  halted_issues=sorted(set(st.get('halted_issues', []) + [i['id'] for i in serious])))
        save(state, st, dry)
        lines = '\n'.join(f'- {i["type"]} {i["cause"]} at {i["location"]}: {i["users"]} users. [Play Console]({i["uri"]})' for i in serious)
        dev = (f'Fix the crash that halted v{st["name"]}',
               f'**P1 · fix**\n\nThe rollout of v{st["name"]} ({vc}) was halted at {int(st["fraction"] * 100)}% because of '
               f'crash(es) in this version:\n{lines}\n\n## Done when\n- [ ] The crash no longer reproduces\n'
               f'- [ ] Merged before the next train ({p["when"]}), so it ships the fix\n\nAny later version that still shows these crashes '
               'is halted too.')
        return f'rollout of v{st["name"]} halted (crash in this version)', [], dev, None
    users = None
    try:
        users = exposure(api, pkg, vc)
    except Exception:
        pass
    if users and not st.get('live_since'):
        st['live_since'] = str(today)
    nxt = p['steps'][p['steps'].index(st['fraction']) + 1] if st['fraction'] in p['steps'][:-1] else None
    if st['fraction'] == p['steps'][0]:
        start, wait = (st['live_since'], p['seen']) if st.get('live_since') else (st['uploaded'], p['unseen'])
    else:
        start, wait = st['changed'], p['later']
    if nxt is None or (today - dt.date.fromisoformat(start)).days < wait:
        save(state, st, dry)
        return None, [], None, None
    if not dry:
        try:
            set_track(api, pkg, vc, 'completed' if nxt == 1.0 else 'inProgress', None if nxt == 1.0 else nxt)
        except Exception as e:
            return None, [f'Rollout of v{st["name"]} could not move to {int(nxt * 100)}%: {core.short_error(e)}'], None, None
    st.update(fraction=nxt, changed=str(today), status='completed' if nxt == 1.0 else 'inProgress')
    save(state, st, dry)
    tell = nxt == 1.0 and (r['cadence'] != 'daily' or bool(st.get('shipped')))
    seen = f'{int(users)} users on this version in Play\'s latest data' if users else 'Play has no per-version user data for this app yet'
    note = f'{len(issues)} crash/ANR issue(s) seen in this version, none new above the halt threshold' if issues else 'no crashes in this version'
    desk.report('Release', f'v{st["name"]} at {int(nxt * 100)}%', f'Rollout of v{st["name"]} ({vc}) moved to '
                f'**{int(nxt * 100)}%**: {note}; {seen}.' + ('\n\nThe release is complete; the social desk announces it next.' if tell else ''))
    announce = {'version': st['name'], 'summary': st.get('summary', ''), 'shipped': st.get('shipped', [])} if tell else None
    return f'rollout of v{st["name"]} moved to {int(nxt * 100)}%', [], None, announce


def build_check(cfg, root, desk, key_path=None, state=None):
    """Builds and signs the bundle without uploading or changing anything, to prove the release setup works."""
    r = rel_cfg(cfg)
    miss = [m for m in missing_secrets(cfg) if m != r.get('repo_token_secret')]
    if miss:
        return None, [f'Build check blocked: missing secret(s) {", ".join(miss)}.']
    made = write_files(cfg, root, r)
    try:
        aab = build(cfg, root, r, key_path)
    except Exception as e:
        return None, [f'Build check failed: {e}']
    finally:
        for f in made:
            os.remove(f)
    perms = merged_permissions(root)
    st = load(state) if state else None
    if st is not None and perms and st.get('permissions') is None:
        st['permissions'] = perms
        save(state, st)
    size = os.path.getsize(aab) / 1e6
    desk.report('Release', 'build check passed', f'The release bundle built and signed on GitHub: `{os.path.basename(aab)}`, '
                f'{size:.1f} MB. Nothing was uploaded. The release train can ship this app.\n\n'
                + (f'Permissions in the merged manifest (now the approved set the train compares against): {", ".join(f"`{p}`" for p in perms)}' if perms else
                   'The merged manifest was not found; the train will stop until it is (check the build output paths).'))
    return f'build check passed ({size:.1f} MB)', []
