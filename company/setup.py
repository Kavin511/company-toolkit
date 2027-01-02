"""Which agents can work for this app, and exactly what each one is still missing."""
import json, os

from . import release, social, tokens

PLATFORM_HELP = {
    'bluesky': 'Bluesky account for the app → Settings → Privacy and security → App passwords',
    'pinterest': 'Pinterest business account + board; developers.pinterest.com app with pins:write, boards:read, pins:read',
    'facebook': 'Facebook Page for the app; Meta developer app; long-lived Page token with pages_manage_posts',
    'instagram': 'Instagram business account (public); Meta developer app with the Instagram API (Instagram login), the account '
                 'added as an Instagram tester; a freshly generated long-lived token with instagram_business_content_publish '
                 'as IG_TOKEN and the account id as IG_USER_ID',
    'threads': 'Threads profile; Threads API use case on the Meta app; long-lived token with threads_content_publish',
}


def check(cfg, errors):
    sec = json.loads(os.environ.get('SOCIAL_SECRETS') or '{}')
    pre = cfg.get('secret_prefix', '')
    has = lambda k: bool(sec.get(pre + k) or sec.get(k))
    rows = [('Play data, review replies, crash briefs', [], '')]
    rows.append(('AI agents (posts, strategy, dev queue, notes)', [] if os.environ.get('GEMINI_API_KEY') else ['GEMINI_API_KEY'],
                 'aistudio.google.com → API key'))
    rows.append(('Dead-man switch (mails you if the company stops)', [] if has('HEALTHCHECK_URL') else ['HEALTHCHECK_URL'],
                 'healthchecks.io → new check, period 1 day, grace 2 hours → copy its ping URL'))
    if 'installs' in errors:
        rows.append(('Install numbers (growth analyst)', ['Play permission'],
                     'Play Console → Users and permissions → the service account → "View app information and download bulk reports"'))
    if 'revenue' in errors:
        rows.append(('Purchase and subscription numbers (strategist, dev queue)', ['Play permission'],
                     'Play Console → Users and permissions → the service account → "View financial data", account-wide'))
    profiles = (cfg.get('social') or {}).get('profiles')
    for name, keys, _ in social.PUBLISHERS:
        if profiles is not None and name not in profiles:
            continue
        miss = [k for k in keys if not has(k)]
        rows.append((f'Social: {name}', miss, PLATFORM_HELP[name] if miss else ''))
    if (cfg.get('social') or {}).get('youtube') or (cfg.get('social') or {}).get('scout_queries'):
        rows.append(('Social: youtube (the studio\'s shared channel)', [k for k in social.YT_KEYS if not has(k)],
                     'Google Cloud OAuth client (desktop) with the YouTube Data API v3 enabled, consent screen published to '
                     'production; the same three secrets in every app that posts there'))
    if any(has(k) for k in tokens.REFRESHERS):
        rows.append(('Token renewal (Instagram, Threads)', [] if has('SECRETS_PAT') else ['SECRETS_PAT'],
                     'github.com/settings/personal-access-tokens → fine-grained, only this repository, '
                     'permission Secrets: Read and write, 1-year expiry'))
    if not cfg.get('release'):
        rows.append(('Release train', ['release block in company.json'], 'ask Claude to configure it'))
    else:
        rows.append(('Release train', release.missing_secrets(cfg), 'files: base64 of the file for *_B64, the plain file '
                     'text otherwise (`base64 -i FILE | pbcopy`, or `pbcopy < FILE`)'))
    return rows


def render(cfg, rows):
    ready = [r for r in rows if not r[1]]
    todo = [r for r in rows if r[1]]
    pre = cfg.get('secret_prefix', '')
    body = (f'{len(ready)} of {len(rows)} agents can work. Add each missing item as a repository secret '
            '(Settings → Secrets and variables → Actions)' + (f', names prefixed with `{pre}`' if pre else '') +
            '; this list updates itself every morning and closes when everything is set.\n\n## Missing\n' +
            '\n'.join(f'- [ ] **{a}**: {", ".join(f"`{m}`" for m in miss)}' + (f' — {how}' if how else '') for a, miss, how in todo) +
            '\n\n## Working\n' + '\n'.join(f'- [x] {a}' for a, _, _ in ready))
    return body, not todo
