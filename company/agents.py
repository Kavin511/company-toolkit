"""Marketer, Engineer (fix briefs) and Strategist tasks for one app. Every text that ships is validated first."""
import csv, datetime as dt, html, json, os, re, urllib.parse

from . import collect, core

REPLY_MAX = 350
BANNED_REPLY = re.compile(r'(https?://|www\.|@|next (update|version|release)|coming soon|promise|guarantee|refund|'
                          r'\b20\d\d\b|january|february|march|april|june|july|august|september|october|'
                          r'november|december)', re.I)
BANNED_ALWAYS = ['boost', 'certified', 'zertifiziert', 'guaranteed', '#1', 'best app', 'beste app', '100%',
                 'https://', 'http://', 'www.']


def banned(cfg, extra=()):
    words = BANNED_ALWAYS + cfg.get('banned_words', []) + cfg.get('competitors', []) + list(extra)
    return re.compile('(' + '|'.join(re.escape(w) for w in words) + ')', re.I)


def reply_reviews(api, cfg, reviews, dry):
    done, escalate = [], []
    rule = banned(cfg)
    for r in [r for r in reviews if not r['answered']]:
        prompt = f"""Write a reply to this Google Play review of {cfg['name']}, posted publicly by the developer.
Facts about the app (use only these):
{cfg['facts']}

Review ({r['stars']} stars, language "{r['lang']}", app version {r['version']}, device {r['device']}):
\"\"\"{r['text'][:1500]}\"\"\"

Rules: reply in the reviewer's language; friendly, specific to what they wrote, honest; at most 300 characters;
no links, emails, dates, or promises of features, fixes or updates; if they report a bug or wrong result, thank
them and ask them to send details via {cfg['feedback']}; sign off "{cfg['signoff']}".
Set needs_human to true if the review reports a crash, data loss, billing/payment problem, safety issue, abuse,
or anything you cannot answer from the facts above.
Return JSON: {{"reply": "...", "needs_human": true/false, "reason": "short reason if needs_human"}}"""
        out, err = core.ask_json(prompt)
        out = out or {}
        reply = (out.get('reply') or '').strip()
        problem = err or ('empty reply' if not reply else None) or \
            (f'reply too long ({len(reply)})' if len(reply) > REPLY_MAX else None) or \
            ('reply broke a content rule' if BANNED_REPLY.search(reply) or rule.search(reply) else None)
        if problem:
            escalate.append(f'{r["stars"]}★ review not answered automatically ({problem}): "{r["text"][:300]}"')
            continue
        if out.get('needs_human') or r['stars'] <= 2:
            escalate.append(f'{r["stars"]}★ review ({out.get("reason") or "low rating"}): "{r["text"][:300]}"\n'
                            f'  Auto-reply posted: "{reply}"')
        if not dry:
            try:
                api.call(f'{collect.PUBLISHER}{cfg["package"]}/reviews/{r["id"]}:reply', {'replyText': reply})
            except Exception as e:
                escalate.append(f'Posting a review reply failed ({core.short_error(e)}): "{r["text"][:200]}"')
                continue
        done.append({'stars': r['stars'], 'lang': r['lang'], 'review': r['text'][:300], 'reply': reply})
    return done, escalate


def source_context(root, stack):
    out = []
    for m in list(re.finditer(r'\(([A-Za-z0-9_]+\.(?:kt|java)):(\d+)\)', stack))[:4]:
        name, line = m.group(1), int(m.group(2))
        for d, _, files in os.walk(root):
            if '/build' in d or '/.git' in d or name not in files:
                continue
            lines = open(os.path.join(d, name), errors='replace').read().split('\n')
            lo = max(0, line - 12)
            out.append(f'--- {os.path.relpath(os.path.join(d, name), root)}:{line}\n' +
                       '\n'.join(f'{i + 1}: {t}' for i, t in enumerate(lines[lo:line + 8], lo)))
            break
    return '\n'.join(out)[:8000]


def fix_briefs(api, cfg, issues, state_dir, root, max_briefs=3):
    """New crash/ANR issues become briefs for the owner. First run only records what already exists."""
    seen_path = os.path.join(state_dir, 'seen-issues.json')
    first = not os.path.exists(seen_path)
    seen = set() if first else set(json.load(open(seen_path)))
    new = [i for i in issues if i['id'] not in seen]
    json.dump(sorted(seen | {i['id'] for i in issues}), open(seen_path, 'w'))
    if first:
        return [], len(issues)
    briefs = []
    latest = max([i['last_version'] or 0 for i in issues] or [0])
    for i in sorted(new, key=lambda x: -x['users'])[:max_briefs]:
        try:
            stack = collect.error_sample(api, cfg['package'], i['id'])
        except Exception as e:
            stack = f'(sample report unavailable: {core.short_error(e)})'
        code = source_context(root, stack)
        prompt = f"""You are the engineer of a small Android app ({cfg['name']}, package {cfg['package']}). A new
{i['type']} appeared in Google Play vitals. Write a fix brief for the developer, who will make the fix himself.
Be concrete and honest; if the cause is unclear, say what to check first. Do not invent code that is not shown.

Issue: {json.dumps(i)}
Latest version code seen in vitals: {latest}
Sample report:
{stack}

Source around the stack frames (from the app repo):
{code or '(no matching source files found)'}

Markdown sections: ## What breaks / ## Who is affected / ## Likely cause / ## Suggested fix / ## How to verify"""
        text, err = core.ask(prompt)
        body = text or f'_AI brief unavailable ({err})._\n\n```\n{stack[:3000]}\n```'
        head = (f'**{i["type"]}** in `{i["location"] or "?"}`: {i["cause"] or "?"}\n\n'
                f'{i["users"]} users, {i["reports"]} reports; versions {i["first_version"]}–{i["last_version"]}'
                f'{" (new in the latest version)" if i["first_version"] == latest else ""}. [Play Console]({i["uri"]})\n\n')
        briefs.append((f'Fix brief: {(i["cause"] or i["type"])[:60]} in {(i["location"] or "?")[:50]}', head + body))
    return briefs, None


def site_queries(api, site, days=28):
    end = dt.date.today() - dt.timedelta(days=3)
    start = end - dt.timedelta(days=days - 1)
    url = f'https://www.googleapis.com/webmasters/v3/sites/{urllib.parse.quote(site, safe="")}/searchAnalytics/query'
    rows = api.call(url, {'startDate': str(start), 'endDate': str(end), 'dimensions': ['query', 'page'],
                          'rowLimit': 200}).get('rows', [])
    return [{'query': r['keys'][0], 'page': r['keys'][1], 'impressions': int(r['impressions']),
             'clicks': int(r['clicks']), 'position': round(r['position'], 1)} for r in rows]


def autopage_mark(cfg):
    return f'<meta name="generator" content="{cfg["package"]}-autopage">'


def existing_pages(cfg, root):
    s = cfg['site']
    pages = []
    for lang, L in s['langs'].items():
        d = os.path.join(root, s['public_dir'], L['dir'])
        for f in sorted(os.listdir(d)):
            if f.endswith('.html') and f not in ('privacy.html', '404.html'):
                t = open(os.path.join(d, f)).read()
                m = re.search(r'<title>(.*?)</title>', t)
                pages.append({'path': f'{L["dir"]}/{f[:-5]}'.lstrip('/'), 'title': m.group(1) if m else f,
                              'auto': autopage_mark(cfg) in t or s.get('legacy_mark', '\0') in t})
    return pages


def validate_page(cfg, p):
    if p.get('lang') not in cfg['site']['langs']:
        return f'lang must be one of {list(cfg["site"]["langs"])}'
    if not re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+){1,6}', p.get('slug', '')):
        return 'bad slug'
    texts = [p.get('title', ''), p.get('description', ''), p.get('h1', ''), p.get('intro', '')]
    for s in p.get('sections', []):
        texts += [s.get('heading', '')] + s.get('paragraphs', []) + s.get('bullets', [])
    for f in p.get('faq', []):
        texts += [f.get('q', ''), f.get('a', '')]
    words = len(' '.join(texts).split())
    if not 300 <= words <= 1200:
        return f'{words} words (need 300-1200)'
    if not 2 <= len(p.get('sections', [])) <= 6:
        return 'need 2-6 sections'
    if len(p.get('title', '')) > 70 or len(p.get('description', '')) > 170:
        return 'title or description too long'
    bad = banned(cfg).search(' '.join(texts))
    return f'content rule: "{bad.group(0)}"' if bad else None


def render_page(cfg, p, root):
    s, L = cfg['site'], cfg['site']['langs'][p['lang']]
    tpl = open(os.path.join(root, L['template'])).read()
    ga = re.search(r'  <!-- Google Analytics.*?</script>\n  <script>.*?</script>\n', tpl, re.S)
    style = re.search(r'<style>.*?</style>', tpl, re.S).group(0)
    path = f'{L["dir"]}/{p["slug"]}'.lstrip('/')
    url = f'{s["url"].rstrip("/")}/{path}'
    camp = 'auto_' + p['slug'].replace('-', '_')
    play = (f'https://play.google.com/store/apps/details?id={cfg["package"]}{L.get("hl_param", "")}'
            f'&referrer=utm_source%3D{s["referrer_source"]}%26utm_medium%3Dwebsite%26utm_campaign%3D{camp}')
    e = html.escape
    body = [f'    <p>{e(p["intro"])}</p>'] if p.get('intro') else []
    for sec in p['sections']:
        body.append(f'\n    <h2>{e(sec["heading"])}</h2>')
        body += [f'    <p>{e(x)}</p>' for x in sec.get('paragraphs', [])]
        if sec.get('bullets'):
            body.append('    <ul class="body">\n' + '\n'.join(f'      <li>{e(b)}</li>' for b in sec['bullets']) + '\n    </ul>')
    if p.get('faq'):
        body.append(f'\n    <h2>{L["faq"]}</h2>\n    <div class="faq">')
        body += [f'      <details><summary>{e(f["q"])}</summary><p>{e(f["a"])}</p></details>' for f in p['faq']]
        body.append('    </div>')
    ld = json.dumps({'@context': 'https://schema.org', '@type': 'Article', 'headline': p['title'], 'description': p['description'],
                     'inLanguage': p['lang'], 'mainEntityOfPage': url, 'dateModified': str(dt.date.today()),
                     'publisher': {'@type': 'Organization', 'name': cfg['name']}}, ensure_ascii=False)
    doc = f'''<!doctype html>
<html lang="{p['lang']}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{e(p['title'])} — {e(cfg['name'])}</title>
  <meta name="description" content="{e(p['description'])}">
  {autopage_mark(cfg)}
  <link rel="canonical" href="{url}">

{ga.group(0) if ga else ''}
  <link rel="icon" type="image/png" sizes="64x64" href="/favicon.png">
  <link rel="icon" type="image/png" sizes="512x512" href="/icon.png">
  <meta property="og:type" content="article">
  <meta property="og:title" content="{e(p['title'])}">
  <meta property="og:description" content="{e(p['description'])}">
  <meta property="og:url" content="{url}">
  <script type="application/ld+json">{ld}</script>

  {style}
</head>
<body>
  <div class="wrap">
    <nav class="crumbs"><a href="{L['home']}">{e(cfg['name'])}</a> › {e(p['h1'])}</nav>
    <header class="brand">
      <a class="logo" href="{L['home']}"><img src="/icon.png" alt="{e(cfg['name'])}"></a>
      <h1>{e(cfg['name'])}</h1>
    </header>
    <h1 class="title">{e(p['h1'])}</h1>
    <p class="updated">{L['updated']}: {dt.date.today():%Y-%m}</p>

{chr(10).join(body)}

    <h2>{e(L['cta_head'])}</h2>
    <p>{e(L['cta_text'])}</p>
    <a class="cta" href="{play}">▶ {e(L['play_label'])}</a>

    <footer>
      <a href="{L['home']}">{L['home_label']}</a> · <a href="/privacy">{L['privacy']}</a>
    </footer>
  </div>
{'  <script src="/consent.js" defer></script>' if os.path.exists(os.path.join(root, s['public_dir'], 'consent.js')) else ''}
</body>
</html>
'''
    out = os.path.join(root, s['public_dir'], path + '.html')
    if os.path.exists(out):
        return None, 'page already exists'
    with open(out, 'w') as f:
        f.write(doc)
    sm = os.path.join(root, s['public_dir'], 'sitemap.xml')
    if os.path.exists(sm):
        t = open(sm).read().replace('</urlset>', f'  <url>\n    <loc>{url}</loc>\n    <lastmod>{dt.date.today()}</lastmod>\n  </url>\n</urlset>')
        open(sm, 'w').write(t)
    return path, None


def weekly_page(api, cfg, root):
    s = cfg['site']
    pages = existing_pages(cfg, root)
    if sum(p['auto'] for p in pages) >= s.get('autopage_cap', 20):
        return None, f'auto-page cap of {s.get("autopage_cap", 20)} reached; review those pages before raising it'
    queries = site_queries(api, s['url'])
    if sum(q['impressions'] for q in queries) < 20:
        return None, None
    prompt = f"""You plan and write one new help page for {s['url']}, the website of the Android app {cfg['name']}.
Existing pages (don't duplicate): {json.dumps([{'path': p['path'], 'title': p['title']} for p in pages])}
Google searches that showed our site in the last 28 days: {json.dumps(queries[:150])}

Pick ONE search topic with real demand (several related queries, 20+ impressions together) that no existing page
answers well. If there is none, return {{"skip": true}}. Write in the language of those searches, one of {list(s['langs'])}.

Content rules: genuinely helpful on its own; plain language; general, well-established facts only; menu paths only
if you are sure, and then say they vary by device and version; no statistics you can't be sure of; never name other
apps; no exaggerated claims; no links. Don't advertise the app in the text: a fixed paragraph about it is added.
Facts about the app: {cfg['facts']}

Return JSON: {{"skip": false, "lang": "...", "slug": "lowercase-words-with-hyphens", "target_queries": [...],
"title": "≤60 chars", "description": "≤160 chars", "h1": "...", "intro": "...",
"sections": [{{"heading": "...", "paragraphs": ["..."], "bullets": ["..."]}}], "faq": [{{"q": "...", "a": "..."}}]}}"""
    p, err = core.ask_json(prompt)
    if err:
        return None, f'page generation failed: {err}'
    if p.get('skip'):
        return None, None
    problem = validate_page(cfg, p)
    if problem:
        return None, f'generated page rejected ({problem}); topic: {p.get("target_queries")}'
    path, err = render_page(cfg, p, root)
    if err:
        return None, err
    core.git(root, 'add', s['public_dir'])
    core.git(root, 'commit', '-qm', f'Auto page /{path} for "{", ".join(p.get("target_queries", [])[:3])}" [skip ci]')
    return {'path': path, 'queries': p.get('target_queries', []), 'title': p['title']}, None


LISTING_LIMITS = {'title': 30, 'shortDescription': 80, 'fullDescription': 4000}


def listing_proposal(api, cfg, data):
    lang = cfg['listing_lang']
    cur = collect.listing(api, cfg['package'], lang)
    prompt = f"""You improve the Google Play store listing ({lang}) of {cfg['name']} to convert more store visitors
into installs, honestly. Current listing: {json.dumps({k: cur.get(k) for k in LISTING_LIMITS}, ensure_ascii=False)}
Play search ranks we track: {json.dumps(data.get('ranks') or {})}
Store listing visitors and installs from the listing, last 7 days and the 7 before: {json.dumps({k: v for k, v in (data.get('installs') or {}).items() if k.startswith('listing_')})}
Recent reviews: {json.dumps([r['text'][:200] for r in (data.get('reviews') or [])][:15], ensure_ascii=False)}
Approved facts (claim nothing else): {cfg['facts']}

Rules: Google Play metadata policy (no ranking claims, no "best", no emoji spam, no keyword stuffing, no other
apps' names, no promotional pricing claims); limits title 30, short 80, full 4000 characters; keep what works;
change only what you can justify from the data above.
Return JSON: {{"title": "...", "shortDescription": "...", "fullDescription": "...",
"rationale": ["why each change, citing the data"], "expected_effect": "..."}}"""
    p, err = core.ask_json(prompt)
    if err:
        return None, f'listing proposal failed: {err}'
    for k, n in LISTING_LIMITS.items():
        if not p.get(k) or len(p[k].encode('utf-16-le')) // 2 > n:
            return None, f'listing proposal rejected ({k} missing or over {n} characters)'
    bad = banned(cfg, ['best', 'top rated', 'free forever']).search(' '.join(p[k] for k in LISTING_LIMITS))
    if bad:
        return None, f'listing proposal rejected (content rule: "{bad.group(0)}")'
    return {'current': {k: cur.get(k, '') for k in LISTING_LIMITS}, 'proposed': {k: p[k] for k in LISTING_LIMITS},
            'rationale': p.get('rationale', []), 'expected_effect': p.get('expected_effect', '')}, None


def weekly_strategy(cfg, state_dir, data):
    def read(name, default=''):
        f = os.path.join(state_dir, name)
        return open(f).read() if os.path.exists(f) else default
    hist = read('history.csv').strip().split('\n')
    hist = '\n'.join(hist[:1] + hist[-29:])
    ranks = read('rank-history.csv').strip().split('\n')
    prompt = f"""You are the growth strategist for {cfg['name']} ({cfg['package']}), a small Android app run by an
automated team with no marketing budget. Channels the team can execute on its own: review replies,
{'website help pages, ' if cfg.get('site') else ''}a weekly store listing change (text only), one social post a day on the
platforms connected{f" (profiles: {json.dumps((cfg.get('social') or {}).get('profiles'))})" if (cfg.get('social') or {}).get('profiles') else ''}, and a development queue the owner builds from.
Never: paid ads, fake reviews, forum posting, price changes, misleading claims.

Goals: {cfg.get('goals', 'grow installs and paying users honestly')}
Facts: {cfg['facts'][:1500]}
Current strategy: {read('strategy.md', '(none yet)')[:4000]}
What we learned so far: {read('learnings.md', '(nothing yet)')[-4000:]}
Experiments: {read('experiments.csv', '(none)')[-3000:]}
Daily history (last 30 days): {hist[-6000:]}
Play search ranks (latest rows): {chr(10).join(ranks[-25:])}
This week's data: {json.dumps({k: data.get(k) for k in ('vitals', 'installs', 'revenue', 'search_console', 'ranks')}, default=str)[:5000]}

Write honestly from the data; with little data, say so and pick cheap, learn-fast moves.
Judge results by what users do (installs vs uninstalls, new ratings, store conversion, purchases), not by how much was
posted. A learning that repeats an earlier one is not new: replace it with the concrete change that answers it (a
listing keyword, a first-run fix for the dev queue, a dropped channel), or say why nothing can be done.
Return JSON: {{"summary": "3-5 bullet lines of what happened and what it means",
"strategy_md": "the full updated strategy in Markdown: audience, positioning, channel bets with expected results",
"learnings": ["new dated learnings, only if the data supports them"],
"experiments": [{{"channel": "...", "hypothesis": "...", "change": "...", "metric": "...", "review_after_days": 14}}]}}"""
    p, err = core.ask_json(prompt)
    if err:
        return None, f'weekly strategy failed: {err}'
    with open(os.path.join(state_dir, 'strategy.md'), 'w') as f:
        f.write(p.get('strategy_md', '').strip() + '\n')
    if p.get('learnings'):
        with open(os.path.join(state_dir, 'learnings.md'), 'a') as f:
            f.write(''.join(f'- {dt.date.today()}: {x}\n' for x in p['learnings']))
    exp = os.path.join(state_dir, 'experiments.csv')
    new = not os.path.exists(exp)
    with open(exp, 'a', newline='') as f:
        w = csv.writer(f, lineterminator='\n')
        if new:
            w.writerow(['proposed', 'channel', 'hypothesis', 'change', 'metric', 'review_on', 'status'])
        for x in p.get('experiments', [])[:3]:
            review = dt.date.today() + dt.timedelta(days=int(x.get('review_after_days') or 14))
            w.writerow([dt.date.today(), x.get('channel'), x.get('hypothesis'), x.get('change'), x.get('metric'), review, 'proposed'])
    return p, None


def log_reviews(state_dir, revs):
    """Keeps every review ever seen, since the Play API only returns the last week."""
    p = os.path.join(state_dir, 'reviews-log.csv')
    old = list(csv.DictReader(open(p))) if os.path.exists(p) else []
    seen = {r['id'] for r in old}
    new = [{'date': str(dt.date.today()), 'id': r['id'], 'stars': r['stars'], 'version': r['version'],
            'device': r['device'], 'text': r['text'][:600]} for r in revs if r['id'] not in seen and r['text']]
    with open(p, 'w', newline='') as f:
        w = csv.DictWriter(f, ['date', 'id', 'stars', 'version', 'device', 'text'], lineterminator='\n')
        w.writeheader()
        w.writerows(old + new)
    return old + new


def similar(a, b):
    wa, wb = ({w for w in re.findall(r'[a-z0-9]+', s.lower()) if len(w) > 3} for s in (a, b))
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.5


def code_map(root):
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in ('build', 'node_modules') and not x.startswith('.'))
        names = [f.rsplit('.', 1)[0] for f in sorted(files) if f.endswith(('.kt', '.java'))]
        if names and re.search(r'/src/\w*[mM]ain/', d + '/'):
            out.append(re.sub(r'src/(\w+)/(java|kotlin)/?', r'\1:', os.path.relpath(d, root)) + ': ' + ', '.join(names))
    return '\n'.join(out)[:14000]


APP_STRINGS = re.compile(r'(^|/)src/\w*[mM]ain/(res|composeResources)/values/strings\.xml$')


UI_TEXT = re.compile(r'(?:\b(?:Text|title|label|text|contentDescription)\s*[(=]|:\s*String\s*=)\s*"([^"$\\]{3,80})"')


def app_strings(files, limit=6000, code=()):
    """The app's default-language user-facing strings, which say what the app already does. `code` adds text written
    straight into Kotlin UI calls, for Compose apps that keep few strings in XML."""
    out = [m for text in code for m in UI_TEXT.findall(text)
           if sum(c.isascii() and c.isalpha() for c in m) * 2 > len(m) and ' ' in m.strip()]
    for text in files:
        for v in re.findall(r'<string\b[^>]*>(.*?)</string>', text, re.S):
            v = re.sub(r'<[^>]+>|\\[nt]|\s+', ' ', v).replace("\\'", "'").strip()
            if len(v) > 2 and not v.startswith('@'):
                out.append(v[:120])
    return ' | '.join(dict.fromkeys(out))[:limit]


FIXES_ONLY = ('The owner put this app on fixes only: every item must be kind "fix" for a crash, a first-run problem or '
              'a false claim that hurts its current users; no features or improvements.\n')


def dev_queue(cfg, state_dir, data, known, root, max_items=3):
    """Turns evidence into ranked development issues for the owner, the only part of the company done by hand."""
    def read(name, default=''):
        f = os.path.join(state_dir, name)
        return open(f).read() if os.path.exists(f) else default
    cut = str(dt.date.today() - dt.timedelta(days=90))
    revs = [r for r in csv.DictReader(open(os.path.join(state_dir, 'reviews-log.csv')))] \
        if os.path.exists(os.path.join(state_dir, 'reviews-log.csv')) else []
    revs = [f'{r["stars"]}★ v{r["version"]} {r["device"]}: {r["text"]}' for r in revs if r['date'] >= cut][-80:]
    issues = [{k: i.get(k) for k in ('type', 'cause', 'location', 'version', 'users')} for i in (data.get('issues') or [])][:10]
    walk = [(d, f) for d, _, fs in os.walk(root) if '/build/' not in d for f in fs]
    shown = app_strings((open(os.path.join(d, f), errors='replace').read() for d, f in walk
                         if APP_STRINGS.search(os.path.relpath(os.path.join(d, f), root))),
                        code=(open(os.path.join(d, f), errors='replace').read() for d, f in walk
                              if f.endswith('.kt') and '/src/main/' in d + '/'))
    prompt = f"""You are the product manager of {cfg['name']} ({cfg['package']}). The owner is the only developer; everything
else (marketing, releases, support, and now writing the code) is automated. Decide what to build next.
Facts: {cfg['facts'][:2000]}
Goals: {cfg.get('goals', 'grow installs and paying users honestly')}
Strategy: {read('strategy.md', '(none yet)')[:3000]}
Learnings: {read('learnings.md', '(none)')[-2000:]}
Reviews from the last 90 days: {json.dumps(revs, ensure_ascii=False)[:6000]}
Open crash/ANR issues: {json.dumps(issues, default=str)[:2500]}
Search ranks: {json.dumps(data.get('ranks'), default=str)[:800]}
Purchases and subscriptions from Play (empty when not available): {json.dumps(data.get('revenue') or {}, default=str)[:1200]}
Source files of the app as it is today (folder: file names): {code_map(root)}
What the app already shows its users (its default-language strings, so what it already does): {shown}
Already in the queue or done (never propose these again): {json.dumps(known[:80])}

Propose at most {max_items} NEW items, ranked by expected effect on installs, ratings or revenue per day of work.
{FIXES_ONLY if cfg.get('fixes_only') else ''}Keeping users comes first: when uninstalls are high or ratings low, prefer fixes to what a new user sees in the first
minutes (screens with blank or placeholder values, unclear empty states, crashes) over new features.
Build for people, not for a feature list. Every item names a real person and moment: who they are (from the
reviews, devices, countries and languages above), what they were trying to do, and what got in their way or what
they lack. Each item needs evidence of that need (a review, a crash, an uninstall or conversion number, a hands-on
finding, a search rank); an idea with no evidence that people need it is not proposed. Never propose growth tricks
for their own sake (review prompts, share cards, teasers, banners) while people are uninstalling. Prefer work that fits in about 15 files. A feature the source files
or the strings above already cover is built: never propose building it, only a change to it that the evidence asks for. Never: ads, new permissions
or SDKs without a strong reason, dark patterns, misleading claims, price changes.
Return JSON: {{"items": [{{"title": "imperative, ≤70 chars", "priority": "P1|P2|P3", "kind": "fix|feature|improvement",
"why": "1-2 sentences", "evidence": ["quotes or numbers"], "acceptance": ["testable criteria"],
"size": "S (≤1 day)|M (2-3 days)|L (a week)", "where": "likely screens or files, if you can tell"}}]}}"""
    p, err = core.ask_json(prompt)
    if err:
        return [], f'dev queue failed: {err}'
    out = []
    for it in (p.get('items') or [])[:max_items]:
        t = (it.get('title') or '').strip()
        if not t or len(t) > 90 or any(similar(t, k) for k in known + [o['title'] for o in out]):
            continue
        if cfg.get('fixes_only') and it.get('kind') != 'fix':
            continue
        if it.get('priority') not in ('P1', 'P2', 'P3'):
            it['priority'] = 'P3'
        out.append({**it, 'title': t})
    return out, None
