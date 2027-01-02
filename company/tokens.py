"""Keeps rotating social tokens alive: refreshes each one before it expires and writes the new value back to the
repository secret, so a token only has to be pasted once. The state branch keeps expiry dates, never token values."""
import datetime as dt, json, os, subprocess, urllib.parse

from . import core, social

REFRESH_DAYS, WARN_DAYS, LIFETIME_DAYS = 20, 7, 59
REFRESHERS = {
    'IG_TOKEN': ('Instagram', 'https://graph.instagram.com/refresh_access_token?grant_type=ig_refresh_token&access_token='),
    'THREADS_TOKEN': ('Threads', 'https://graph.threads.net/refresh_access_token?grant_type=th_refresh_token&access_token='),
}


def write_back(name, value, pat):
    repo = os.environ.get('GITHUB_REPOSITORY')
    if not pat or not repo:
        raise RuntimeError('SECRETS_PAT is missing, so the new token cannot be saved')
    print(f'::add-mask::{value}', flush=True)
    subprocess.run(['gh', 'secret', 'set', name, '--repo', repo], input=value, text=True, check=True, capture_output=True,
                   timeout=60, env={**os.environ, 'GH_TOKEN': pat})


def use_now(name, value):
    sec = json.loads(os.environ.get('SOCIAL_SECRETS') or '{}')
    sec[name] = value
    os.environ['SOCIAL_SECRETS'] = json.dumps(sec)


def renew(cfg, state, dry):
    """Returns (done lines, needs-you lines)."""
    sec, pre = social.secrets_for(cfg), cfg.get('secret_prefix', '')
    path = os.path.join(state, 'tokens.json')
    book = json.load(open(path)) if os.path.exists(path) else {}
    today, did, needs = dt.date.today(), [], []
    for key, (label, url) in REFRESHERS.items():
        tok = sec.get(key)
        if key == 'IG_TOKEN' and tok and not tok.startswith('IG'):
            tok = None
        if not tok:
            book.pop(key, None)
            continue
        book.setdefault(key, {'expires_on': str(today + dt.timedelta(days=LIFETIME_DAYS)), 'assumed': True})
        left = (dt.date.fromisoformat(book[key]['expires_on']) - today).days
        if left > REFRESH_DAYS or dry:
            continue
        try:
            r = social.http('GET', url + urllib.parse.quote(tok))
            new = r['access_token']
            if new != tok:
                write_back(pre + key, new, sec.get('SECRETS_PAT'))
                use_now(pre + key, new)
            until = today + dt.timedelta(days=int(r['expires_in']) // 86400)
            book[key] = {'expires_on': str(until)}
            did.append(f'renewed the {label} token (valid until {until})')
        except Exception as e:
            if left <= WARN_DAYS:
                needs.append(f'{label} token renewal failed with {max(left, 0)} day(s) left: {core.short_error(e)}. '
                             f'Generate a new long-lived token in the Meta developer app and replace the {pre + key} secret'
                             f'{"" if sec.get("SECRETS_PAT") else ", and add SECRETS_PAT so renewal is automatic"}.')
    if not dry:
        json.dump(book, open(path, 'w'), indent=1)
    return did, needs
