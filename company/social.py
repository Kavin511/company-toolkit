"""Social desk: one post a day per app, planned from what worked, rendered from real store screenshots,
published to every platform the app has credentials for, and kept in a ledger so nothing repeats. The same post
also goes out as a short video on Bluesky (`social.video: false` in company.json turns that off) and, with
`social.youtube: true` (only once the YouTube API audit has passed), as a public YouTube Short on the studio's
shared channel."""
import base64, csv, datetime as dt, html, json, os, re, shutil, subprocess, tempfile, time, unicodedata, urllib.parse, urllib.request, uuid

from . import agents, collect, core, video

LEDGER_FIELDS = ['date', 'id', 'pillar', 'topic', 'hook', 'platforms', 'links', 'likes', 'reposts', 'comments',
                 'saves', 'clicks', 'impressions', 'measured', 'layout', 'format', 'views', 'reach', 'watch_ms', 'lang']
PILLARS = ['practical tip', 'myth vs fact', 'feature in action', 'problem → solution', 'seasonal or timely', 'question to the audience']
LIMITS = {'short': 280, 'long': 2000, 'headline': 48, 'sub': 90, 'pin_title': 100, 'pin_desc': 450}
LAYOUTS = {'myth vs fact': 'myth_fact', 'practical tip': 'steps', 'question to the audience': 'question',
           'seasonal or timely': 'statement'}


def content_dir(state):
    d = os.path.join(state, 'content')
    os.makedirs(d, exist_ok=True)
    return d


def ledger(state):
    p = os.path.join(content_dir(state), 'ledger.csv')
    return list(csv.DictReader(open(p))) if os.path.exists(p) else []


def save_ledger(state, rows):
    with open(os.path.join(content_dir(state), 'ledger.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, LEDGER_FIELDS, lineterminator='\n', extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)


def screenshots(api, cfg, state):
    """Real store screenshots, downloaded once into the app's memory."""
    d = os.path.join(state, 'assets', 'screens')
    if os.path.isdir(d) and os.listdir(d):
        return sorted(os.path.join(d, f) for f in os.listdir(d))
    os.makedirs(d, exist_ok=True)
    pkg, lang = cfg['package'], cfg['listing_lang']
    edit = api.call(f'{collect.PUBLISHER}{pkg}/edits', {})['id']
    try:
        default = api.call(f'{collect.PUBLISHER}{pkg}/edits/{edit}/details').get('defaultLanguage')
        imgs = []
        for l in dict.fromkeys([lang, default]):
            imgs = api.call(f'{collect.PUBLISHER}{pkg}/edits/{edit}/listings/{l}/phoneScreenshots').get('images', [])
            if imgs:
                break
    finally:
        api.call(f'{collect.PUBLISHER}{pkg}/edits/{edit}', method='DELETE')
    for n, im in enumerate(imgs[:8], 1):
        with urllib.request.urlopen(im['url'] + '=w720', timeout=60) as r, open(os.path.join(d, f'{n:02d}.png'), 'wb') as f:
            f.write(r.read())
    return sorted(os.path.join(d, f) for f in os.listdir(d))


def identity(api, cfg, state):
    """Store title, short description and icon, downloaded once into the app's memory."""
    d = os.path.join(state, 'assets')
    p = os.path.join(d, 'identity.json')
    if os.path.exists(p):
        out = json.load(open(p))
        return {**out, 'icon': out['icon'] and os.path.join(d, out['icon'])}
    os.makedirs(d, exist_ok=True)
    pkg = cfg['package']
    edit = api.call(f'{collect.PUBLISHER}{pkg}/edits', {})['id']
    try:
        lang = api.call(f'{collect.PUBLISHER}{pkg}/edits/{edit}/details').get('defaultLanguage')
        lst = api.call(f'{collect.PUBLISHER}{pkg}/edits/{edit}/listings/{lang}')
        icons = api.call(f'{collect.PUBLISHER}{pkg}/edits/{edit}/listings/{lang}/icon').get('images', [])
    finally:
        api.call(f'{collect.PUBLISHER}{pkg}/edits/{edit}', method='DELETE')
    out = {'title': lst['title'], 'short': lst['shortDescription'], 'icon': None}
    if icons:
        out['icon'] = 'icon.png'
        with urllib.request.urlopen(icons[0]['url'] + '=w512', timeout=60) as r, open(os.path.join(d, 'icon.png'), 'wb') as f:
            f.write(r.read())
    json.dump(out, open(p, 'w'), indent=1, ensure_ascii=False)
    return {**out, 'icon': out['icon'] and os.path.join(d, out['icon'])}


def bluesky_profile(s, cfg, ident):
    """Fills in the Bluesky name, bio and picture from the store listing, once, keeping anything already set."""
    sess = http('POST', 'https://bsky.social/xrpc/com.atproto.server.createSession',
                {'identifier': s['BLUESKY_HANDLE'], 'password': s['BLUESKY_APP_PASSWORD']})
    auth = {'Authorization': 'Bearer ' + sess['accessJwt']}
    q = urllib.parse.urlencode({'repo': sess['did'], 'collection': 'app.bsky.actor.profile', 'rkey': 'self'})
    try:
        cur = http('GET', f'https://bsky.social/xrpc/com.atproto.repo.getRecord?{q}', headers=auth)
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        cur = {}
    rec = dict(cur.get('value') or {'$type': 'app.bsky.actor.profile'})
    bare, link = f'https://play.google.com/store/apps/details?id={cfg["package"]}', tagged(cfg, 'bluesky', 'bio')
    desc = rec.get('description') or ''
    retag = link not in desc and bare in desc and len(desc.replace(bare, link)) <= 256
    marker = ident.get('icon') and os.path.join(os.path.dirname(ident['icon']), 'bluesky-avatar.done')
    new_avatar = bool(marker) and not os.path.exists(marker)
    if rec.get('avatar') and rec.get('displayName') and desc and not retag and not new_avatar:
        return False
    rec['displayName'] = rec.get('displayName') or ident['title'][:64]
    rec['description'] = desc.replace(bare, link) if retag else desc or f'{ident["short"]}\n{link}'[:256]
    if new_avatar:
        rec['avatar'] = http('POST', 'https://bsky.social/xrpc/com.atproto.repo.uploadBlob', raw=open(ident['icon'], 'rb').read(),
                             headers={**auth, 'Content-Type': 'image/png'})['blob']
    body = {'repo': sess['did'], 'collection': 'app.bsky.actor.profile', 'rkey': 'self', 'record': rec}
    if cur.get('cid'):
        body['swapRecord'] = cur['cid']
    http('POST', 'https://bsky.social/xrpc/com.atproto.repo.putRecord', body, headers=auth)
    if new_avatar:
        open(marker, 'w').close()
    return True


def chars(s):
    return sum(not unicodedata.category(c).startswith('M') for c in s)


def words(s):
    return {w for w in re.findall(r'[a-z0-9]+', s.lower()) if len(w) > 3}


def too_similar(topic, rows, days=180):
    cut = str(dt.date.today() - dt.timedelta(days=days))
    t = words(topic)
    for r in rows:
        if r['date'] >= cut:
            o = words(r['topic'] + ' ' + r['hook'])
            if t and o and len(t & o) / len(t | o) >= 0.5:
                return r['topic']
    return None


def same_meaning(p, rows, days=180):
    cut = str(dt.date.today() - dt.timedelta(days=days))
    past = [{'date': r['date'], 'topic': r['topic'], 'hook': r['hook']} for r in rows if r['date'] >= cut]
    if not past:
        return None
    v, err = core.ask_json(f"""New social post idea: topic "{p.get('topic', '')}", hook "{p.get('hook', '')}".
Earlier posts: {json.dumps(past[-120:], ensure_ascii=False)}
Would a follower who saw the earlier posts feel this new one repeats one of them (same subject AND same angle or advice,
even in different words)? A different feature, a different tip, or a clearly new angle on a familiar subject is not a repeat.
Return JSON: {{"repeat": true or false, "of": "topic of the earlier post it repeats, or empty"}}""")
    if err or not isinstance(v, dict) or v.get('repeat') is not True:
        return None
    return v.get('of') or 'an earlier post'


def upcoming(cfg, days=10):
    today = dt.date.today()
    out = []
    for ev in cfg.get('social', {}).get('calendar', []):
        d, name = str(ev.get('date', '')), ev.get('event')
        if not name or len(d) not in (5, 10):
            continue
        try:
            when = dt.date.fromisoformat(d) if len(d) == 10 else dt.date(today.year, int(d[:2]), int(d[3:]))
            if len(d) == 5 and when < today:
                when = when.replace(year=today.year + 1)
        except ValueError:
            continue
        if 0 <= (when - today).days <= days:
            out.append({'date': str(when), 'in_days': (when - today).days, 'event': name, 'angle': ev.get('angle', '')})
    return sorted(out, key=lambda e: e['in_days'])


def layout_for(p):
    lay = LAYOUTS.get(str(p.get('pillar', '')).lower().strip().replace('vs.', 'vs'), 'screenshot')
    if lay == 'myth_fact' and not all(isinstance(p.get(k), str) and 0 < chars(p[k]) <= 110 for k in ('myth', 'fact')):
        return 'screenshot'
    if lay == 'steps':
        st = p.get('steps')
        if not (isinstance(st, list) and len(st) == 3 and all(isinstance(s, str) and 0 < chars(s) <= 70 for s in st)):
            return 'screenshot'
    return lay


def score(r):
    n = lambda k: float(r.get(k) or 0)
    return n('likes') + 2 * n('reposts') + 2 * n('comments') + 3 * n('saves') + 4 * n('clicks')


def language(cfg, rows):
    """Today's post language: of `social.languages` (code: share of users), the one furthest behind its share of the
    last 60 posts; a language whose posts average more views than the rest (three or more measured) gets up to twice
    its share, one with fewer as little as half."""
    langs = cfg.get('social', {}).get('languages')
    if not langs:
        return cfg.get('post_lang', 'English')
    recent = [r for r in rows[-60:] if r.get('lang') in langs]
    views = {l: [float(r['views']) for r in recent if r['lang'] == l and r.get('views')] for l in langs}
    every = [v for vs in views.values() for v in vs]
    avg = sum(every) / len(every) if every else 0
    want = {l: w * (min(2, max(0.5, sum(views[l]) / len(views[l]) / avg)) if avg and len(views[l]) >= 3 else 1)
            for l, w in langs.items()}
    total = sum(want.values())
    return max(langs, key=lambda l: want[l] / total * (len(recent) + 1) - sum(r['lang'] == l for r in recent))


def plan(cfg, state, data):
    rows = ledger(state)
    lang = language(cfg, rows)
    playbook = os.path.join(content_dir(state), 'playbook.md')
    measured = [r for r in rows if r.get('measured')]
    best = sorted(measured, key=score, reverse=True)[:5]
    worst = sorted(measured, key=score)[:3]
    recent = [f'{r["date"]} [{r["pillar"]}] {r["topic"]}' for r in rows[-60:]]
    pillar_counts = {p: sum(r['pillar'] == p for r in rows[-14:]) for p in cfg.get('pillars', PILLARS)}
    ann_path = os.path.join(state, 'announce.json')
    ann = json.load(open(ann_path)) if os.path.exists(ann_path) else None
    announce_line = (f'TODAY IS A RELEASE ANNOUNCEMENT: version {ann["version"]} is now out for everyone. What changed: '
                     f'{ann["summary"]} {json.dumps(ann.get("shipped", []))}. Use the "feature in action" or "problem → solution" '
                     'pillar and make the post about what users get.\n') if ann else ''
    fpath = os.path.join(content_dir(state), 'formats.json')
    formats = json.load(open(fpath)).get('formats', []) if os.path.exists(fpath) else []
    formats_line = (f'Video formats doing far better than usual in this niche on YouTube Shorts right now (other channels\' '
                    f'videos: borrow only the structure, never their words, claims or footage): {json.dumps(formats, ensure_ascii=False)[:2500]}. '
                    'If one fits today\'s topic, shape the hook, headline and panels to it and name it in "format".\n') if formats else ''
    soon = upcoming(cfg)
    if not soon:
        pillar_counts.pop('seasonal or timely', None)
    dates_line = (f'Dates coming up for this audience: {json.dumps(soon, ensure_ascii=False)}. If one fits the app naturally, '
                  'the "seasonal or timely" pillar can use it (soonest first). Never state a date that is not in these entries.\n'
                  if soon else 'No special dates are coming up; do not invent festivals, holidays or events.\n')
    avoid = rule = over = plug = None
    extra = ['best', 'giveaway', 'limited time', 'hurry']
    never = re.compile(agents.banned(cfg, extra[1:]).pattern + r'|\bbest\b', re.I)
    never_words = agents.BANNED_ALWAYS + cfg.get('banned_words', []) + cfg.get('competitors', []) + extra

    def flaws(p):
        panels = [p.get('myth', ''), p.get('fact', '')] + (p['steps'] if p['layout'] == 'steps' else []) + \
                 [str(v) for v in (p['words'].values() if isinstance(p.get('words'), dict) else [])]
        bad = never.search(
            ' '.join(str(p.get(k, '')) for k in ('short', 'long', 'headline', 'sub', 'pin_title', 'pin_desc')) + ' ' +
            ' '.join(str(x) for x in panels))
        return (bad.group(0) if bad else None,
                next((k for k in ('short', 'long', 'headline', 'sub', 'pin_title', 'pin_desc')
                      if not p.get(k) or chars(str(p[k])) > LIMITS[k]), None))

    for attempt in range(5):
        prompt = f"""You run social media for {cfg['name']}, an Android app ({cfg['package']}). Write today's ONE post.
Audience and market: {cfg.get('audience', 'people who would benefit from the app')}. Language: {lang}. Write every field except "topic" in it, as a native speaker would.
Facts about the app (claim nothing else; no numbers you can't be sure of):
{cfg['facts'][:2500]}

Content pillars (rotate; least used recently first): {json.dumps(pillar_counts)}
What we learned works (playbook): {open(playbook).read()[-3000:] if os.path.exists(playbook) else '(nothing yet: experiment across pillars)'}
Best posts so far: {json.dumps([{k: r[k] for k in ('pillar', 'topic', 'hook')} | {'score': score(r)} for r in best])}
Weakest posts: {json.dumps([{k: r[k] for k in ('pillar', 'topic', 'hook')} for r in worst])}
Already posted (never repeat a topic or angle): {json.dumps(recent)}
{f'Your last idea was too close to an earlier post ("{avoid}"); pick a clearly different topic.' if avoid else ''}
{f'Your last draft used the banned phrase "{rule}"; write it again without it.' if rule else ''}
{f'Your last draft had "{over}" missing or over its length limit; keep every field within its limit.' if over else ''}
{f'Your last draft named the app in the {plug}; open with the reader, not the app.' if plug else ''}
{announce_line}{formats_line}{dates_line}Today: {dt.date.today():%A %d %B %Y}. Recent app data: {json.dumps({k: data.get(k) for k in ('ranks',)}, default=str)[:800]}

Rules: genuinely useful or interesting on its own; honest;{'' if ann else f''' teach first: someone who never installs
anything should still get a tip, an answer or a new way to see their problem from this post; do not name {cfg['name']} in the
hook, the headline or the opening of the short and long text, and name it once near the end as the place to try it;'''} no "best", "#1", rankings, fake urgency, giveaways,
other apps' names, or claims beyond the facts; never use any of these words or phrases, in any field:
{json.dumps(never_words, ensure_ascii=False)}, nor their translations; no links in the text (the link is added); at most 4 relevant hashtags.
The image is a card whose design follows the pillar: myth vs fact shows a Myth and a Fact panel, a practical tip shows
three numbered steps, a question shows the headline as a large question, seasonal shows a statement; the others show
the headline, sub-line and one real app screenshot (pick the most relevant, 1-{cfg.get('_screens', 6)}; every design shows it).
Return JSON: {{"pillar": "...", "topic": "short topic label, in English", "hook": "first line that stops the scroll",
"short": "post for X/Bluesky/Threads, ≤240 chars incl. hashtags", "long": "post for Instagram/Facebook, ≤1500 chars, line breaks ok",
"headline": "≤40 chars", "sub": "≤80 chars", "screenshot": 1, "alt": "image description for accessibility",
"myth": "only for myth vs fact: the myth, ≤100 chars", "fact": "only for myth vs fact: the fact, ≤100 chars",
"steps": ["only for a practical tip: exactly 3 steps, each ≤60 chars"],
"pin_title": "≤90 chars", "pin_desc": "≤400 chars", "hashtags": ["..."],
"format": "name of the video format above that you followed, or own",
"words": {{"myth": "the word Myth", "fact": "the word Fact", "play": "On Google Play"}} (these three in the post's language)}}"""
        p, err = core.ask_json(prompt)
        if err:
            return None, f'post planning failed: {err}'
        avoid = too_similar(p.get('topic', '') + (' ' + p.get('hook', '') if lang in ('English', 'en') else ''), rows)
        if not avoid and attempt < 4:
            avoid = same_meaning(p, rows)
        if avoid:
            continue
        p['layout'] = layout_for(p)
        rule, over = flaws(p)
        plug = None if ann else next((k for k in ('hook', 'headline') if cfg['name'].lower() in str(p.get(k, '')).lower()), None)
        if not rule and not over and (not plug or attempt == 4):
            break
    for _ in range(2):
        if avoid or over or not rule:
            break
        fixed, err = core.ask_json(
            f'This social post, as JSON, uses the phrase "{rule}", which is not allowed. Return the same JSON with every key '
            f'kept and no field longer than it is now, rewording only the sentences that use it. None of these words or '
            f'phrases may appear in any field: {json.dumps(never_words, ensure_ascii=False)}\n\n{json.dumps(p, ensure_ascii=False)}')
        if err or not isinstance(fixed, dict):
            break
        p = {**p, **{k: v for k, v in fixed.items() if k in p}}
        rule, over = flaws(p)
    if avoid:
        return None, f'post skipped: five ideas in a row repeated earlier posts ("{avoid}")'
    if rule:
        return None, f'post rejected: content rule "{rule}"'
    if over:
        return None, f'post rejected: {over} missing or over {LIMITS[over]} characters'
    p['lang'] = lang
    return p, None


def chrome():
    for c in [os.environ.get('CHROME', ''), 'google-chrome', 'chromium', 'chromium-browser',
              '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome']:
        if c and (os.path.exists(c) or subprocess.run(['which', c], capture_output=True).returncode == 0):
            return c
    raise RuntimeError('no Chrome found to render the card')


def word(post, key):
    w = post.get('words')
    return w[key] if isinstance(w, dict) and isinstance(w.get(key), str) and 0 < len(w[key]) <= 30 else \
        {'myth': 'Myth', 'fact': 'Fact', 'play': 'On Google Play'}[key]


def render_card(cfg, post, screens, out):
    shot = screens[max(0, min(len(screens), int(post.get('screenshot') or 1)) - 1)] if screens else None
    color = cfg.get('brand_color', '#1763AE')
    e = html.escape
    lay = post.get('layout', 'screenshot')
    phone = lambda cls='': f'<div class="phone {cls}"><img src="file://{os.path.abspath(shot)}"></div>' if shot else ''
    if lay == 'myth_fact':
        body = (f'<h1 style="font-size:64px">{e(post["headline"])}</h1><div class="panel myth"><b>{e(word(post, "myth"))}</b><span>{e(post["myth"])}</span></div>'
                f'<div class="panel fact"><b>{e(word(post, "fact"))}</b>{e(post["fact"])}</div>{phone("small")}')
    elif lay == 'steps':
        body = (f'<h1 style="font-size:66px">{e(post["headline"])}</h1><ol>{"".join(f"<li>{e(s)}</li>" for s in post["steps"])}</ol>'
                f'{phone("small")}')
    elif lay == 'question':
        body = f'<div class="q">?</div><h1>{e(post["headline"])}</h1><p>{e(post["sub"])}</p>{phone("small")}'
    elif lay == 'statement':
        body = f'<h1 style="margin-top:90px">{e(post["headline"])}</h1><p>{e(post["sub"])}</p>{phone("small")}'
    else:
        body = f'<h1>{e(post["headline"])}</h1><p>{e(post["sub"])}</p>{phone()}'
    page = f'''<!doctype html><html><head><meta charset="utf-8"><style>
html,body{{margin:0;width:1080px;height:1350px;overflow:hidden}}
body{{font-family:-apple-system,"Segoe UI",Roboto,"Noto Sans",sans-serif;background:linear-gradient(160deg,{color} 0%,#0b1220 100%);color:#fff}}
.wrap{{padding:84px 80px 0;height:100%;box-sizing:border-box;display:flex;flex-direction:column}}
.app{{font-size:34px;font-weight:600;opacity:.85;letter-spacing:.5px}}
h1{{font-size:78px;line-height:1.05;margin:28px 0 22px;font-weight:800}}
p{{font-size:38px;line-height:1.3;margin:0;opacity:.92}}
.phone{{margin:56px auto 0;width:520px;flex:none;border-radius:48px 48px 0 0;overflow:hidden;border:10px solid #111;border-bottom:0;
background:#111;box-shadow:0 30px 80px rgba(0,0,0,.45)}}
.phone img{{width:100%;display:block}}
.small{{width:400px;margin-top:40px;border-radius:40px;border-bottom:10px solid #111}}
.panel{{border-radius:28px;padding:30px 36px;margin-top:26px;font-size:40px;line-height:1.25}}
.panel b{{display:block;font-size:26px;letter-spacing:3px;text-transform:uppercase;margin-bottom:10px;opacity:.85}}
.myth{{background:rgba(255,255,255,.08);border:2px dashed rgba(255,255,255,.35)}} .myth span{{text-decoration:line-through;opacity:.8}}
.fact{{background:#fff;color:#0b1220}}
ol{{margin:34px 0 0;padding:0;list-style:none;counter-reset:s}}
li{{counter-increment:s;font-size:40px;line-height:1.25;margin-bottom:26px;display:flex;align-items:center}}
li:before{{content:counter(s);flex:none;width:72px;height:72px;border-radius:50%;background:#fff;color:{color};font-weight:800;
display:flex;align-items:center;justify-content:center;margin-right:28px;font-size:38px}}
.q{{width:150px;height:150px;border-radius:50%;background:#fff;color:{color};font-size:110px;font-weight:900;line-height:150px;
margin:40px auto 0}}
.center{{text-align:center}} .center h1{{font-size:84px}}
.light{{background:linear-gradient(160deg,#fff 0%,#f1ede6 100%);color:{color}}} .light p{{color:#1f2937}}
</style></head><body class="{'light' if lay == 'statement' else ''}"><div class="wrap{' center' if lay in ('question', 'statement') else ''}"><div class="app">{e(cfg['name'])}</div>{body}</div></body></html>'''
    src = out[:-4] + '.html'
    open(src, 'w').write(page)
    subprocess.run([chrome(), '--headless=new', '--disable-gpu', '--hide-scrollbars', '--no-sandbox',
                    '--allow-file-access-from-files', '--window-size=1080,1350', f'--screenshot={os.path.abspath(out)}',
                    'file://' + os.path.abspath(src)], check=True, capture_output=True, timeout=120)
    os.remove(src)
    return out


def tagged(cfg, platform, post_id):
    return (f'https://play.google.com/store/apps/details?id={cfg["package"]}&referrer=utm_source%3D{platform}'
            f'%26utm_medium%3Dsocial%26utm_campaign%3D{post_id}')


def http(method, url, body=None, headers=None, form=None, raw=None):
    data = raw if raw is not None else (urllib.parse.urlencode(form).encode() if form is not None else
                                         (json.dumps(body).encode() if body is not None else None))
    h = dict(headers or {})
    if body is not None and raw is None and form is None:
        h.setdefault('Content-Type', 'application/json')
    out = core.fetch(urllib.request.Request(url, data=data, method=method, headers=h), timeout=120)
    return json.loads(out) if out else {}


def multipart(fields, files):
    b = uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for k, (name, data, ctype) in files.items():
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="{name}"\r\nContent-Type: {ctype}\r\n\r\n'.encode()
                     + data + b'\r\n')
    return b''.join(parts) + f'--{b}--\r\n'.encode(), f'multipart/form-data; boundary={b}'


# ---- publishers: each returns (url, platform post id); enabled only when its secrets exist ----

def bluesky(s, cfg, post, png, pid):
    sess = http('POST', 'https://bsky.social/xrpc/com.atproto.server.createSession',
                {'identifier': s['BLUESKY_HANDLE'], 'password': s['BLUESKY_APP_PASSWORD']})
    auth = {'Authorization': 'Bearer ' + sess['accessJwt']}
    blob = http('POST', 'https://bsky.social/xrpc/com.atproto.repo.uploadBlob', raw=open(png, 'rb').read(),
                headers={**auth, 'Content-Type': 'image/png'})['blob']
    link = tagged(cfg, 'bluesky', pid)
    text = post['short']
    rec = {'$type': 'app.bsky.feed.post', 'text': text, 'createdAt': dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z'),
           'embed': {'$type': 'app.bsky.embed.external', 'external': {'uri': link, 'title': cfg['name'], 'description': post['sub'],
                                                                      'thumb': blob}}}
    tags = [(m.start(), m.end()) for m in re.finditer(r'#\w+', text)]
    if tags:
        enc = lambda i: len(text[:i].encode())
        rec['facets'] = [{'index': {'byteStart': enc(a), 'byteEnd': enc(b)},
                          'features': [{'$type': 'app.bsky.richtext.facet#tag', 'tag': text[a + 1:b]}]} for a, b in tags]
    r = http('POST', 'https://bsky.social/xrpc/com.atproto.repo.createRecord',
             {'repo': sess['did'], 'collection': 'app.bsky.feed.post', 'record': rec}, headers=auth)
    s['_public_image'] = f'https://cdn.bsky.app/img/feed_fullsize/plain/{sess["did"]}/{blob["ref"]["$link"]}@jpeg'
    return f'https://bsky.app/profile/{s["BLUESKY_HANDLE"]}/post/{r["uri"].rsplit("/", 1)[-1]}', r['uri']


def bluesky_video(s, cfg, post, mp4, pid):
    """The day's post as a video, as its own Bluesky post; the link sits on the last words because a video leaves no room
    for a link card."""
    sess = http('POST', 'https://bsky.social/xrpc/com.atproto.server.createSession',
                {'identifier': s['BLUESKY_HANDLE'], 'password': s['BLUESKY_APP_PASSWORD']})
    if sess.get('emailConfirmed') is False:
        try:
            http('POST', 'https://bsky.social/xrpc/com.atproto.server.requestEmailConfirmation',
                 headers={'Authorization': 'Bearer ' + sess['accessJwt']})
            sent = 'a verification email with a code was sent to the account\'s address just now; enter the code'
        except Exception as e:
            sent = f'a verification email could not be requested from here ({core.short_error(e)}); verify the email'
        raise RuntimeError('skipped: Bluesky only accepts video from accounts with a verified email; '
                           f'{sent} for {s["BLUESKY_HANDLE"]} in the Bluesky app under Settings, Account, Email')
    auth = {'Authorization': 'Bearer ' + sess['accessJwt']}
    blob = http('POST', 'https://bsky.social/xrpc/com.atproto.repo.uploadBlob', raw=open(mp4, 'rb').read(),
                headers={**auth, 'Content-Type': 'video/mp4'})['blob']
    cta = 'Get the app'
    text = f'{post["headline"]}\n\n{post["sub"]}\n\n{cta}'
    enc = lambda i: len(text[:i].encode())
    facets = [{'index': {'byteStart': enc(len(text) - len(cta)), 'byteEnd': enc(len(text))},
               'features': [{'$type': 'app.bsky.richtext.facet#link', 'uri': tagged(cfg, 'bluesky', pid + '-video')}]}]
    rec = {'$type': 'app.bsky.feed.post', 'text': text, 'facets': facets,
           'createdAt': dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z'),
           'embed': {'$type': 'app.bsky.embed.video', 'video': blob, 'alt': f'{post["headline"]}\n{post["sub"]}',
                     'aspectRatio': {'width': video.W, 'height': video.H}}}
    r = http('POST', 'https://bsky.social/xrpc/com.atproto.repo.createRecord',
             {'repo': sess['did'], 'collection': 'app.bsky.feed.post', 'record': rec}, headers=auth)
    s['_public_video'] = ('https://bsky.social/xrpc/com.atproto.sync.getBlob?'
                          + urllib.parse.urlencode({'did': sess['did'], 'cid': blob['ref']['$link']}))
    return f'https://bsky.app/profile/{s["BLUESKY_HANDLE"]}/post/{r["uri"].rsplit("/", 1)[-1]}', r['uri']


def pinterest(s, cfg, post, png, pid):
    r = http('POST', 'https://api.pinterest.com/v5/pins', {
        'board_id': s['PINTEREST_BOARD_ID'], 'title': post['pin_title'], 'description': post['pin_desc'],
        'link': tagged(cfg, 'pinterest', pid), 'alt_text': post['alt'][:500],
        'media_source': {'source_type': 'image_base64', 'content_type': 'image/png',
                         'data': base64.b64encode(open(png, 'rb').read()).decode()}},
        headers={'Authorization': 'Bearer ' + s['PINTEREST_TOKEN']})
    return f'https://www.pinterest.com/pin/{r["id"]}/', r['id']


GRAPH = 'https://graph.facebook.com/v21.0'


def facebook(s, cfg, post, png, pid):
    body, ctype = multipart({'caption': post['long'] + '\n\n' + tagged(cfg, 'facebook', pid),
                             'access_token': s['META_PAGE_TOKEN']}, {'source': ('card.png', open(png, 'rb').read(), 'image/png')})
    r = http('POST', f'{GRAPH}/{s["META_PAGE_ID"]}/photos', raw=body, headers={'Content-Type': ctype})
    img = http('GET', f'{GRAPH}/{r["id"]}?fields=images&access_token={s["META_PAGE_TOKEN"]}')['images'][0]['source']
    s['_public_image'] = img
    return f'https://www.facebook.com/{r.get("post_id", r["id"])}', r.get('post_id', r['id'])


IG = 'https://graph.instagram.com/v21.0'


def ig_base(tok):
    return IG if tok.startswith('IG') else 'https://graph.facebook.com/v21.0'


def instagram(s, cfg, post, png, pid):
    img = s.get('_public_image')
    if not img:
        raise RuntimeError('skipped: Instagram reuses the public image of the Bluesky post, and Bluesky did not post today')
    for attempt in range(3):
        try:
            core.fetch(urllib.request.Request(img, method='HEAD'), timeout=30)
            break
        except Exception:
            if attempt == 2:
                raise
            time.sleep(10)
    tok, uid = s['IG_TOKEN'], s['IG_USER_ID']
    IG = ig_base(tok)
    c = http('POST', f'{IG}/{uid}/media', form={'image_url': img, 'caption': post['long'] + '\n\nLink in bio.\n\n' + ' '.join(t.rstrip('.,!?') for t in re.findall(r'#[^\s#]+', post['short'])),
                                       'access_token': tok})
    for _ in range(12):
        status = http('GET', f'{IG}/{c["id"]}?fields=status_code&access_token={tok}').get('status_code')
        if status == 'FINISHED':
            break
        if status in ('ERROR', 'EXPIRED'):
            raise RuntimeError(f'Instagram could not process the image ({status})')
        time.sleep(5)
    else:
        raise RuntimeError('Instagram was still processing the image after a minute')
    r = http('POST', f'{IG}/{uid}/media_publish', form={'creation_id': c['id'], 'access_token': tok})
    link = http('GET', f'{IG}/{r["id"]}?fields=permalink&access_token={tok}').get('permalink', '')
    return link, r['id']


def instagram_reel(s, cfg, post, mp4, voiced):
    """The day's video as a Reel, uploaded straight to Instagram; if Instagram refuses that, it fetches the public copy Bluesky serves."""
    tok, uid = s['IG_TOKEN'], s['IG_USER_ID']
    IG = ig_base(tok)
    form = {'media_type': 'REELS', 'share_to_feed': 'true', 'access_token': tok,
            'caption': f'{post["headline"]}\n\n{post["sub"]}\n\nLink in bio.{" Voice: AI." if voiced else ""}\n\n'
                       + ' '.join(t.rstrip('.,!?') for t in re.findall(r'#[^\s#]+', post['short']))}
    try:
        c = http('POST', f'{IG}/{uid}/media', form={**form, 'upload_type': 'resumable'})
        data = open(mp4, 'rb').read()
        http('POST', c['uri'], raw=data, headers={'Authorization': f'OAuth {tok}', 'offset': '0', 'file_size': str(len(data))})
    except Exception as e:
        if not s.get('_public_video'):
            raise RuntimeError(f'direct upload refused and no Bluesky copy to fall back on: {core.short_error(e)}') from e
        c = http('POST', f'{IG}/{uid}/media', form={**form, 'video_url': s['_public_video']})
    for _ in range(36):
        status = http('GET', f'{IG}/{c["id"]}?fields=status_code&access_token={tok}').get('status_code')
        if status == 'FINISHED':
            break
        if status in ('ERROR', 'EXPIRED'):
            raise RuntimeError(f'Instagram could not process the video ({status})')
        time.sleep(10)
    else:
        raise RuntimeError('Instagram was still processing the video after six minutes')
    r = http('POST', f'{IG}/{uid}/media_publish', form={'creation_id': c['id'], 'access_token': tok})
    return http('GET', f'{IG}/{r["id"]}?fields=permalink&access_token={tok}').get('permalink', ''), r['id']


YT = 'https://www.googleapis.com/youtube/v3'
YT_KEYS = ['YT_CLIENT_ID', 'YT_CLIENT_SECRET', 'YT_REFRESH_TOKEN']


def yt_auth(s):
    try:
        tok = http('POST', 'https://oauth2.googleapis.com/token', form={
            'client_id': s['YT_CLIENT_ID'], 'client_secret': s['YT_CLIENT_SECRET'],
            'refresh_token': s['YT_REFRESH_TOKEN'], 'grant_type': 'refresh_token'})['access_token']
    except urllib.error.HTTPError as e:
        try:
            why = json.loads(e.read()).get('error', '')
        except Exception:
            why = ''
        raise RuntimeError(f'YouTube sign-in refused ({e.code} {why}); run tools/youtube_token.py again') from None
    return {'Authorization': 'Bearer ' + tok}


def yt_text(text, limit):
    return re.sub(r'[<>]', '', text).encode()[:limit].decode(errors='ignore')


def youtube_on(cfg, s):
    return bool(cfg.get('social', {}).get('youtube')) and all(s.get(k) for k in YT_KEYS)


def youtube_short(s, cfg, post, mp4, pid):
    """The day's video as a public Short on the studio's shared channel. YouTube locks uploads from an unaudited API
    project as private, so a Short that comes back private is reported as a failure, not as posted."""
    auth = yt_auth(s)
    tags = ' '.join(t.rstrip('.,!?') for t in re.findall(r'#[^\s#]+', post['short']))
    link = f'{cfg["name"]} on Google Play: {tagged(cfg, "youtube", pid + "-video")}'
    meta = {'snippet': {'title': yt_text(f'{post["headline"]} | {cfg["name"]} #Shorts', 100),
                        'description': yt_text(f'{post["sub"]}\n\n{link}\n\n{post["long"]}\n\n{tags}', 4900),
                        'categoryId': '22', **({'defaultLanguage': post['lang'], 'defaultAudioLanguage': post['lang']}
                                               if cfg.get('social', {}).get('languages') else {})},
            'status': {'privacyStatus': 'public', 'selfDeclaredMadeForKids': False, 'containsSyntheticMedia': True}}
    data = open(mp4, 'rb').read()
    req = urllib.request.Request('https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status',
                                 data=json.dumps(meta).encode(), method='POST',
                                 headers={**auth, 'Content-Type': 'application/json; charset=UTF-8',
                                          'X-Upload-Content-Type': 'video/mp4', 'X-Upload-Content-Length': str(len(data))})
    with urllib.request.urlopen(req, timeout=60) as r:
        where = r.headers['Location']
    v = http('PUT', where, raw=data, headers={**auth, 'Content-Type': 'video/mp4'})
    url = f'https://youtube.com/shorts/{v["id"]}'
    privacy = (http('GET', f'{YT}/videos?part=status&id={v["id"]}', headers=auth).get('items') or [{}])[0].get('status', {}).get('privacyStatus', '')
    if privacy != 'public':
        raise RuntimeError(f'YouTube kept the Short {privacy or "unlisted"} ({url}); the API audit for the Cloud project '
                           'has probably not passed yet, so set social.youtube to false until it does')
    return url, v['id'], privacy


def threads(s, cfg, post, png, pid):
    img = s.get('_public_image')
    base = f'https://graph.threads.net/v1.0/{s["THREADS_USER_ID"]}'
    form = {'media_type': 'IMAGE' if img else 'TEXT', 'text': post['short'], 'access_token': s['THREADS_TOKEN']}
    if img:
        form['image_url'] = img
    c = http('POST', f'{base}/threads', form=form)
    r = http('POST', f'{base}/threads_publish', form={'creation_id': c['id'], 'access_token': s['THREADS_TOKEN']})
    return f'https://www.threads.net/post/{r["id"]}', r['id']


PUBLISHERS = [('bluesky', ['BLUESKY_HANDLE', 'BLUESKY_APP_PASSWORD'], bluesky),
              ('pinterest', ['PINTEREST_TOKEN', 'PINTEREST_BOARD_ID'], pinterest),
              ('facebook', ['META_PAGE_ID', 'META_PAGE_TOKEN'], facebook),
              ('instagram', ['IG_USER_ID', 'IG_TOKEN'], instagram),
              ('threads', ['THREADS_USER_ID', 'THREADS_TOKEN'], threads)]


def secrets_for(cfg):
    """Per-app secrets: SOCIAL_SECRETS JSON from the workflow; keys may be prefixed with the app's secret_prefix."""
    allsec = json.loads(os.environ.get('SOCIAL_SECRETS') or '{}')
    pre = cfg.get('secret_prefix', '')
    return {k[len(pre):] if pre and k.startswith(pre) else k: v for k, v in allsec.items()}


def daily_post(api, cfg, state, data, dry):
    sec = secrets_for(cfg)
    live = [(n, f) for n, keys, f in PUBLISHERS if all(sec.get(k) for k in keys)]
    screens = screenshots(api, cfg, state)
    cfg['_screens'] = len(screens)
    post, err = plan(cfg, state, data)
    if err:
        return None, err
    if os.path.exists(os.path.join(state, 'announce.json')):
        os.remove(os.path.join(state, 'announce.json'))
    pid = f'{dt.date.today():%Y%m%d}-{re.sub(r"[^a-z0-9]+", "-", post["topic"].lower()).strip("-")[:40]}'
    day = os.path.join(content_dir(state), pid)
    os.makedirs(day, exist_ok=True)
    png = render_card(cfg, post, screens, os.path.join(day, 'card.png'))
    results, failures = {}, []
    if not dry and any(n == 'bluesky' for n, _ in live):
        try:
            bluesky_profile(sec, cfg, identity(api, cfg, state))
        except Exception as e:
            failures.append(f'bluesky profile: {core.short_error(e)}')
    for name, fn in live:
        if dry:
            results[name] = ('(dry run)', '')
            continue
        try:
            results[name] = fn(sec, cfg, post, png, pid)
        except Exception as e:
            failures.append(f'{name}: {core.short_error(e)}')
    if not dry:
        os.remove(png)
    record = {**post, 'id': pid, 'published': {k: {'url': u, 'id': i} for k, (u, i) in results.items()}, 'failures': failures}
    json.dump(record, open(os.path.join(day, 'post.json'), 'w'), indent=1, ensure_ascii=False)
    rows = ledger(state)
    rows.append({'date': str(dt.date.today()), 'id': pid, 'pillar': post['pillar'], 'topic': post['topic'],
                 'hook': post['hook'], 'platforms': ' '.join(results), 'links': ' '.join(u for u, _ in results.values()),
                 'layout': post['layout'], 'format': str(post.get('format') or 'own')[:60], 'lang': post['lang']})
    save_ledger(state, rows)
    clip = reel = short = None
    to_bsky, to_yt, to_ig = any(n == 'bluesky' for n, _ in live), youtube_on(cfg, sec), any(n == 'instagram' for n, _ in live)
    if cfg.get('social', {}).get('video', True) and (to_bsky or to_yt or to_ig):
        mp4 = os.path.join(day, 'video.mp4')
        made = cut = False
        try:
            icon = None if dry else identity(api, cfg, state)['icon']
            mute = None
            if cfg.get('social', {}).get('reels', True) and os.environ.get('GITHUB_TOKEN') and not dry:
                clips_dir = tempfile.mkdtemp(prefix='footage-')
                try:
                    clips = video.footage(clips_dir)
                    if clips:
                        mute, cut = video.reel(cfg, post, clips, icon, mp4), True
                except Exception as e:
                    failures.append(f'reel from footage (fell back to slides): {core.short_error(e)}')
                finally:
                    shutil.rmtree(clips_dir, ignore_errors=True)
            if not cut:
                mute = video.render(cfg, post, screens, icon, mp4)
            made = True
            if to_bsky:
                clip = (('(dry run)', '') if dry else bluesky_video(sec, cfg, post, mp4, pid)) + (mute,)
        except Exception as e:
            failures.append(f'video: {core.short_error(e)}')
        if made and to_yt:
            try:
                short = ('(dry run)', '', '') if dry else youtube_short(sec, cfg, post, mp4, pid)
            except Exception as e:
                failures.append(f'youtube: {core.short_error(e)}')
        if made and not dry and to_ig:
            try:
                reel = instagram_reel(sec, cfg, post, mp4, not mute)
            except Exception as e:
                reel = ('', '', core.short_error(e))
        if not dry and os.path.exists(mp4):
            os.remove(mp4)
        json.dump({**record, 'video': (clip or reel) and {'footage': made and cut, 'bluesky': clip and {'url': clip[0], 'id': clip[1]}, 'voice': not mute,
                                                          'instagram': reel and {'url': reel[0], 'id': reel[1]}},
                          'youtube': short and {'url': short[0], 'id': short[1], 'privacy': short[2]}},
                  open(os.path.join(day, 'post.json'), 'w'), indent=1, ensure_ascii=False)
    return {'id': pid, 'post': post, 'results': results, 'video': clip, 'reel': reel, 'short': short, 'failures': failures, 'live': [n for n, _ in live]}, None


def measure(cfg, state):
    """Pulls engagement for posts 1-14 days old into the ledger (Bluesky, Pinterest, Instagram posts and Reels, YouTube)
    and returns what could not be read, one line per platform."""
    sec = secrets_for(cfg)
    rows = ledger(state)
    yt, errors = False, {}
    today = dt.date.today()
    for r in rows:
        age = (today - dt.date.fromisoformat(r['date'])).days
        if not 1 <= age <= 14:
            continue
        post = json.load(open(os.path.join(content_dir(state), r['id'], 'post.json')))
        tot = {'likes': 0, 'reposts': 0, 'comments': 0, 'saves': 0, 'clicks': 0, 'impressions': 0, 'views': 0, 'reach': 0, 'watch_ms': 0}
        pub, vid = post.get('published', {}), post.get('video') or {}

        def bsky(uri):
            p = http('GET', 'https://public.api.bsky.app/xrpc/app.bsky.feed.getPosts?uris=' + urllib.parse.quote(uri))['posts'][0]
            tot['likes'] += p.get('likeCount', 0); tot['reposts'] += p.get('repostCount', 0); tot['comments'] += p.get('replyCount', 0)

        def pinterest():
            a = http('GET', f'https://api.pinterest.com/v5/pins/{pub["pinterest"]["id"]}/analytics?start_date={r["date"]}&end_date={today}'
                     '&metric_types=IMPRESSION,SAVE,PIN_CLICK', headers={'Authorization': 'Bearer ' + sec['PINTEREST_TOKEN']})
            lt = (a.get('all') or {}).get('lifetime_metrics') or (a.get('all') or {}).get('summary_metrics') or {}
            tot['impressions'] += lt.get('IMPRESSION', 0); tot['saves'] += lt.get('SAVE', 0); tot['clicks'] += lt.get('PIN_CLICK', 0)

        def instagram():
            m = http('GET', f'{ig_base(sec["IG_TOKEN"])}/{pub["instagram"]["id"]}?fields=like_count,comments_count&access_token={sec["IG_TOKEN"]}')
            tot['likes'] += m.get('like_count', 0); tot['comments'] += m.get('comments_count', 0)

        def reel():
            got = http('GET', f'{ig_base(sec["IG_TOKEN"])}/{vid["instagram"]["id"]}/insights?metric=views,reach,ig_reels_avg_watch_time,'
                       f'likes,comments,shares,saved&access_token={sec["IG_TOKEN"]}')
            v = {d['name']: (d.get('values') or [{}])[0].get('value', 0) for d in got.get('data', [])}
            tot['views'] += v.get('views', 0); tot['reach'] += v.get('reach', 0); tot['watch_ms'] += v.get('ig_reels_avg_watch_time', 0)
            tot['likes'] += v.get('likes', 0); tot['comments'] += v.get('comments', 0)
            tot['reposts'] += v.get('shares', 0); tot['saves'] += v.get('saved', 0)

        def youtube():
            nonlocal yt
            if yt is False:
                yt = None
                yt = yt_auth(sec)
            if yt:
                st = (http('GET', f'{YT}/videos?part=statistics&id={post["youtube"]["id"]}', headers=yt).get('items') or [{}])[0].get('statistics', {})
                tot['views'] += int(st.get('viewCount', 0)); tot['likes'] += int(st.get('likeCount', 0))
                tot['comments'] += int(st.get('commentCount', 0))

        reads = [('bluesky', lambda: bsky(pub['bluesky']['id']), (pub.get('bluesky') or {}).get('id')),
                 ('bluesky video', lambda: bsky(vid['bluesky']['id']), (vid.get('bluesky') or {}).get('id')),
                 ('pinterest', pinterest, (pub.get('pinterest') or {}).get('id') and sec.get('PINTEREST_TOKEN')),
                 ('instagram', instagram, (pub.get('instagram') or {}).get('id') and sec.get('IG_TOKEN')),
                 ('instagram reel', reel, (vid.get('instagram') or {}).get('id') and sec.get('IG_TOKEN')),
                 ('youtube', youtube, (post.get('youtube') or {}).get('id') and all(sec.get(k) for k in YT_KEYS))]
        for name, read, ready in reads:
            if ready:
                try:
                    read()
                except Exception as e:
                    errors.setdefault(name, core.short_error(e))
        r.update({k: str(v) for k, v in tot.items()}, measured=str(today))
    save_ledger(state, rows)
    return [f'{k}: {v}' for k, v in errors.items()]


def update_playbook(cfg, state, installs=None):
    rows = [r for r in ledger(state) if r.get('measured')]
    if len(rows) < 5:
        return None, None
    table = [{'date': r['date'], 'pillar': r['pillar'], 'topic': r['topic'], 'hook': r['hook'], 'score': score(r),
              'platforms': r['platforms']} for r in rows[-90:]]
    groups = {}
    for r in rows[-90:]:
        for key in (f'pillar: {r["pillar"]}', f'layout: {r.get("layout") or "screenshot"}', f'platforms: {r["platforms"]}',
                    f'video format: {r.get("format") or "own"}'):
            groups.setdefault(key, []).append(score(r))
    averages = {k: {'posts': len(v), 'avg_score': round(sum(v) / len(v), 1)} for k, v in sorted(groups.items())}
    listing = {k: v for k, v in (installs or {}).items() if k.startswith(('listing_', 'installs_'))}
    campaigns = (installs or {}).get('utm_this_month') or {}
    by_format = {}
    for r in rows[-90:]:
        got = sum(n for c, n in campaigns.items() if c in (r['id'], r['id'] + '-video'))
        f = by_format.setdefault(r.get('format') or 'own', {'posts': 0, 'installs_this_month': 0, 'youtube_views': 0})
        f['posts'] += 1; f['installs_this_month'] += got; f['youtube_views'] += int(r.get('views') or 0)
    prompt = f"""You review the social posts of {cfg['name']} and keep a short playbook of what works.
Posts with engagement scores (likes + 2*reposts + 2*comments + 3*saves + 4*clicks): {json.dumps(table)}
Averages over the last 90 days by pillar, card layout and platform set (judge by these, not by single posts): {json.dumps(averages)}
Play listing visitors and installs, last 7 days vs the 7 before (the goal is more of these, not likes): {json.dumps(listing)}
By video format: posts, Play installs this month through that post's tagged links, YouTube views (installs decide;
a format needs 3+ posts before you judge it, and one with 3+ posts and no installs should be dropped): {json.dumps(by_format)}
Current playbook: {open(os.path.join(content_dir(state), 'playbook.md')).read()[-3000:] if os.path.exists(os.path.join(content_dir(state), 'playbook.md')) else '(none)'}
Write the updated playbook in Markdown (≤ 300 words): which pillars, topics, hooks and platforms earn engagement,
which video formats to keep and which to drop, what to do more of, what to stop, and one experiment for next week. Only conclude what the numbers support;
with few posts, say the evidence is thin. Return JSON: {{"playbook": "...", "summary": "2-3 bullet lines"}}"""
    p, err = core.ask_json(prompt)
    if err:
        return None, f'playbook update failed: {err}'
    open(os.path.join(content_dir(state), 'playbook.md'), 'w').write(p['playbook'].strip() + '\n')
    return p, None


def scout_formats(cfg, state):
    """Once a week: Shorts in the app's niche from the last 30 days that drew ten times their channel's usual views,
    boiled down to formats the planner can follow. Only titles, descriptions and counts are read; nothing of theirs is
    reused."""
    sec, so = secrets_for(cfg), cfg.get('social', {})
    if not so.get('scout_queries') or not all(sec.get(k) for k in YT_KEYS):
        return None, None
    auth = yt_auth(sec)
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
    ids = []
    for q in so['scout_queries'][:4]:
        r = http('GET', f'{YT}/search?' + urllib.parse.urlencode({
            'part': 'id', 'type': 'video', 'videoDuration': 'short', 'order': 'viewCount', 'publishedAfter': since,
            'regionCode': so.get('scout_region', 'IN'), 'maxResults': 25, 'q': q}), headers=auth)
        ids += [i['id']['videoId'] for i in r.get('items', []) if i['id'].get('videoId')]
    ids = list(dict.fromkeys(ids))
    vids, usual = [], {}
    for i in range(0, len(ids), 50):
        vids += http('GET', f'{YT}/videos?part=snippet,statistics,contentDetails&id={",".join(ids[i:i + 50])}', headers=auth).get('items', [])
    cids = list(dict.fromkeys(v['snippet']['channelId'] for v in vids))
    for i in range(0, len(cids), 50):
        for c in http('GET', f'{YT}/channels?part=statistics&id={",".join(cids[i:i + 50])}', headers=auth).get('items', []):
            n = int(c['statistics'].get('videoCount') or 0)
            usual[c['id']] = int(c['statistics'].get('viewCount') or 0) / n if n else 0
    found = []
    for v in vids:
        views, base = int(v['statistics'].get('viewCount') or 0), usual.get(v['snippet']['channelId']) or 0
        if base and views >= 10 * base:
            found.append({'title': v['snippet']['title'], 'description': v['snippet'].get('description', '')[:300],
                          'duration': v['contentDetails']['duration'], 'views': views, 'times_usual': round(views / base, 1),
                          'url': f'https://youtube.com/shorts/{v["id"]}'})
    found.sort(key=lambda x: -x['times_usual'])
    if not found:
        return None, None
    never = agents.BANNED_ALWAYS + cfg.get('banned_words', []) + cfg.get('competitors', [])
    p, err = core.ask_json(f"""These YouTube Shorts in the niche of {cfg['name']} ({cfg.get('audience', '')}) drew many times their
channel's usual views in the last 30 days: {json.dumps(found[:25], ensure_ascii=False)}
Describe up to 6 reusable FORMATS behind them: the hook pattern, the order of scenes, the length, and why it holds attention.
A format must work as a short video built from text panels and real app screenshots with a voiceover: skip formats
that need a person on camera, a celebrity, trending audio, other people's clips, fear, guarantees or predictions
presented as certain. Describe the structure only; no titles, phrases or claims copied from these videos, and none of
these words: {json.dumps(never, ensure_ascii=False)}.
Return JSON: {{"formats": [{{"name": "≤40 chars", "hook": "the hook pattern", "structure": "scene by scene",
"length_seconds": 20, "why": "one line", "examples": ["url"]}}]}}""")
    if err:
        return None, f'format scout failed: {err}'
    fmts = [f for f in (p.get('formats') or []) if isinstance(f, dict) and f.get('name')][:6]
    json.dump({'date': str(dt.date.today()), 'formats': fmts, 'sources': found[:15]},
              open(os.path.join(content_dir(state), 'formats.json'), 'w'), indent=1, ensure_ascii=False)
    return fmts, None
