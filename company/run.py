"""One shift of the company for one app: collect, act, report.

usage: python3 -m company.run --config company.json --key sa.json --state <dir> --repo-root <dir> [--dry-run] [--force X]
env:   GEMINI_API_KEY, GITHUB_TOKEN, GITHUB_REPOSITORY, REPO_OWNER (all optional in --dry-run)
"""
import argparse, csv, datetime as dt, json, os, re

from . import agents, collect, core, release, setup, social, tokens

HISTORY_FIELDS = ['date', 'crash_28d', 'anr_28d', 'reviews_7d', 'unanswered', 'installs_7d', 'installs_prev_7d',
                  'sc_clicks_7d', 'sc_impressions_7d', 'brand_rank', 'open_issues', 'listing_visitors_7d',
                  'listing_acquisitions_7d', 'purchases_28d', 'active_subscriptions']
LIMITS = {'crash': 0.005, 'anr': 0.0024, 'install_drop': 0.30, 'review_reply_days': 3}
FORCE = ['page', 'listing', 'strategy', 'nopost', 'devqueue', 'release', 'buildcheck']


class Desk:
    """Files work reports and escalations as GitHub issues assigned to the owner (so they are emailed)."""

    def __init__(self, cfg, state_dir, dry):
        self.cfg, self.dir, self.dry = cfg, os.path.join(state_dir, 'reports'), dry
        os.makedirs(self.dir, exist_ok=True)

    @staticmethod
    def scrub(text):
        for v in json.loads(os.environ.get('SOCIAL_SECRETS') or '{}').values():
            if isinstance(v, str) and len(v) >= 8:
                text = text.replace(v, '***')
        return text

    def _issue(self, title, body, labels, close):
        body = self.scrub(body)
        if self.dry or not os.environ.get('GITHUB_TOKEN'):
            print(f'[{"report" if close else "issue"}] {title} {labels}\n{body}\n')
            return
        for issue in core.github('GET', f'/issues?state=open&labels={labels[0]}&per_page=50'):
            if issue['title'] == title:
                core.github('POST', f'/issues/{issue["number"]}/comments', {'body': body})
                return
        owner = os.environ.get('REPO_OWNER') or os.environ['GITHUB_REPOSITORY'].split('/')[0]
        made = core.github('POST', '/issues', {'title': title, 'body': body, 'labels': labels, 'assignees': [owner]})
        if close:
            core.github('PATCH', f'/issues/{made["number"]}', {'state': 'closed', 'state_reason': 'completed'})

    def report(self, role, title, body):
        full = f'{self.cfg["name"]} · {role}: {title}'
        slug = re.sub(r'[^a-z0-9]+', '-', f'{role}-{title}'.lower()).strip('-')[:60]
        with open(os.path.join(self.dir, f'{dt.date.today()}-{slug}.md'), 'w') as f:
            f.write(f'# {full}\n\n{self.scrub(body)}\n')
        self._issue(full, body, ['report', role.lower()], close=True)

    def checklist(self, body, done):
        """One self-updating setup issue: edited in place, closed when nothing is missing."""
        title = f'{self.cfg["name"]}: setup checklist'
        if self.dry or not os.environ.get('GITHUB_TOKEN'):
            print(f'[setup] {title}\n{body}\n')
            return
        found = [i for i in core.github('GET', '/issues?state=all&labels=setup&per_page=20') if i['title'] == title]
        if found:
            i = found[0]
            if i['body'] != body or (i['state'] == 'open') == done:
                core.github('PATCH', f'/issues/{i["number"]}', {'body': body, 'state': 'closed' if done else 'open'})
        elif not done:
            owner = os.environ.get('REPO_OWNER') or os.environ['GITHUB_REPOSITORY'].split('/')[0]
            core.github('POST', '/issues', {'title': title, 'body': body, 'labels': ['setup', 'needs-you'], 'assignees': [owner]})

    def needs_you(self, title, body, extra=()):
        self._issue(f'{self.cfg["name"]}: {title}', body, ['needs-you', *extra], close=False)

    def close_old_reports(self, today):
        """Earlier daily needs-you reports close once a newer day's run has reported."""
        if self.dry or not os.environ.get('GITHUB_TOKEN'):
            return
        prefix = f'{self.cfg["name"]}: needs you '
        for issue in core.github('GET', '/issues?state=open&labels=needs-you&per_page=100'):
            day = issue['title'][len(prefix):]
            if issue['title'].startswith(prefix) and day < str(today):
                core.github('POST', f'/issues/{issue["number"]}/comments', {'body': f'Replaced by the {today} run.'})
                core.github('PATCH', f'/issues/{issue["number"]}', {'state': 'closed', 'state_reason': 'completed'})

    def goal(self, what, problem):
        """One open issue per missed daily goal, named for the goal: a comment each day it stays missed, closed when met."""
        title = f'{self.cfg["name"]}: goal missed, {what}'
        if problem:
            owner = os.environ.get('REPO_OWNER') or os.environ.get('GITHUB_REPOSITORY', '/').split('/')[0]
            self._issue(title, f'@{owner} {dt.date.today()}: {problem}', ['needs-you', 'critical'], close=False)
        elif not self.dry and os.environ.get('GITHUB_TOKEN'):
            for issue in core.github('GET', '/issues?state=open&labels=needs-you,critical&per_page=50'):
                if issue['title'] == title:
                    core.github('POST', f'/issues/{issue["number"]}/comments', {'body': f'{dt.date.today()}: met again.'})
                    core.github('PATCH', f'/issues/{issue["number"]}', {'state': 'closed', 'state_reason': 'completed'})


def append_history(path, row):
    new = not os.path.exists(path)
    if not new:
        with open(path, newline='') as f:
            old = list(csv.DictReader(f))
        if old and list(old[0]) != HISTORY_FIELDS:
            with open(path, 'w', newline='') as f:
                w = csv.DictWriter(f, HISTORY_FIELDS, lineterminator='\n', extrasaction='ignore')
                w.writeheader()
                w.writerows(old)
    with open(path, 'a', newline='') as f:
        w = csv.DictWriter(f, HISTORY_FIELDS, lineterminator='\n', extrasaction='ignore')
        if new:
            w.writeheader()
        w.writerow(row)


def alerts(cfg, m):
    lim = {**LIMITS, **cfg.get('limits', {})}
    out = []
    v = m.get('vitals') or {}
    if v.get('crash_28d') is not None and v['crash_28d'] >= lim['crash']:
        out.append(f'Crash rate {v["crash_28d"]:.2%} is over the {lim["crash"]:.1%} limit (Play bad-behaviour line 1.09%).')
    if v.get('anr_28d') is not None and v['anr_28d'] >= lim['anr']:
        out.append(f'ANR rate {v["anr_28d"]:.2%} is over the {lim["anr"]:.2%} limit (Play bad-behaviour line 0.47%).')
    i = m.get('installs') or {}
    if i.get('installs_prev_7d', 0) >= 10:
        change = (i['installs_7d'] - i['installs_prev_7d']) / i['installs_prev_7d']
        if change <= -lim['install_drop']:
            out.append(f'Installs fell {-change:.0%} week over week ({i["installs_prev_7d"]} → {i["installs_7d"]}).')
    return out


def pct(x):
    return '—' if x is None else f'{x:.2%}'


def numbers(m):
    v, i, s = m.get('vitals') or {}, m.get('installs') or {}, m.get('search_console') or {}
    revs = m.get('reviews') or []
    rows = [f'| Crash rate, 28d | {pct(v.get("crash_28d"))} |', f'| ANR rate, 28d | {pct(v.get("anr_28d"))} |',
            f'| Reviews, last 7 days | {len(revs)} ({sum(not r["answered"] for r in revs)} unanswered) |']
    if i:
        rows.append(f'| Installs, 7 days to {i["last_day"]} | {i["installs_7d"]} (previous 7: {i["installs_prev_7d"]}) |')
    if i.get('listing_last_day'):
        conv = lambda a, v: f'{a / v:.1%}' if v else '—'
        rows.append(f'| Play listing visitors → installs, 7 days to {i["listing_last_day"]} | {i["listing_visitors_7d"]} → '
                    f'{i["listing_acquisitions_7d"]} ({conv(i["listing_acquisitions_7d"], i["listing_visitors_7d"])}); previous 7: '
                    f'{i["listing_visitors_prev_7d"]} → {i["listing_acquisitions_prev_7d"]} '
                    f'({conv(i["listing_acquisitions_prev_7d"], i["listing_visitors_prev_7d"])}) |')
    r = m.get('revenue')
    if r:
        money = ', '.join(f'{c} {a:.2f}' for c, a in r['amount_28d'].items()) or 'nothing charged'
        subs = f'; {r["active_subscriptions"]} active subscriptions on {r["subscriptions_last_day"]}' \
            if 'active_subscriptions' in r else ''
        rows.append(f'| Purchases, 28 days ({r["window"]}) | {r["charged_28d"]} charged ({r["charged_7d"]} in the last 7), '
                    f'{r["refunds_28d"]} refunded; {money}{subs} |')
    if s:
        rows.append(f'| Website search clicks / impressions ({s["window"]}) | {s["clicks"]} / {s["impressions"]} |')
    ranked = {k: v for k, v in (m.get('ranks') or {}).items() if v}
    if m.get('ranks') is not None:
        rows.append(f'| Play search ranks (top 30) | {", ".join(f"{k} #{v}" for k, v in ranked.items()) or "none in top 30"} |')
    return '| Metric | Value |\n|---|---|\n' + '\n'.join(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--config', required=True)
    ap.add_argument('--key', required=True)
    ap.add_argument('--state', required=True)
    ap.add_argument('--repo-root', required=True)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--force', choices=FORCE, action='append', default=[])
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    pkg, today = cfg['package'], dt.date.today()
    os.makedirs(a.state, exist_ok=True)
    core.CALLS = os.path.join(a.state, 'ai-calls')
    api = core.Api(core.token(a.key))
    desk = Desk(cfg, a.state, a.dry_run)

    m, errors = {}, {}
    sources = [('vitals', lambda: collect.vitals(api, pkg)), ('reviews', lambda: collect.reviews(api, pkg)),
               ('installs', lambda: collect.installs(api, pkg, cfg['bucket'])),
               ('issues', lambda: collect.error_issues(api, pkg)),
               ('revenue', lambda: collect.revenue(api, pkg, cfg['bucket']))]
    if cfg.get('rank_queries'):
        sources.append(('ranks', lambda: collect.ranks(pkg, cfg['rank_queries'], os.path.join(a.state, 'rank-history.csv'))))
    if cfg.get('site'):
        sources.append(('search_console', lambda: collect.search_console(api, cfg['site']['url'])))
    for name, fn in sources:
        try:
            m[name] = fn()
        except Exception as e:
            errors[name] = core.short_error(e)
    v, i, s, revs = m.get('vitals') or {}, m.get('installs') or {}, m.get('search_console') or {}, m.get('reviews') or []
    append_history(os.path.join(a.state, 'history.csv'), {
        'date': str(today), 'crash_28d': v.get('crash_28d'), 'anr_28d': v.get('anr_28d'),
        'reviews_7d': len(revs) if 'reviews' in m else None,
        'unanswered': sum(not r['answered'] for r in revs) if 'reviews' in m else None,
        'installs_7d': i.get('installs_7d'), 'installs_prev_7d': i.get('installs_prev_7d'),
        'sc_clicks_7d': s.get('clicks'), 'sc_impressions_7d': s.get('impressions'),
        'brand_rank': (m.get('ranks') or {}).get(cfg.get('brand_query', '')),
        'open_issues': len(m['issues']) if 'issues' in m else None,
        'listing_visitors_7d': i.get('listing_visitors_7d'), 'listing_acquisitions_7d': i.get('listing_acquisitions_7d'),
        'purchases_28d': (m.get('revenue') or {}).get('charged_28d'),
        'active_subscriptions': (m.get('revenue') or {}).get('active_subscriptions')})

    needs, did = alerts(cfg, m), []
    gemini = bool(os.environ.get('GEMINI_API_KEY'))
    health, off = {}, set(cfg.get('disabled_agents', []))
    done_path = os.path.join(a.state, 'done-today.json')
    done = json.load(open(done_path)) if os.path.exists(done_path) else {}

    def agent(name, fn, daily=False, forced=False):
        """Runs one agent in its own error boundary; daily jobs run at most once a day unless forced."""
        if name in off:
            health[name] = 'off'
            return
        if daily and not forced and done.get(name) == str(today):
            health[name] = 'already done today'
            return
        before = len(needs)
        try:
            fn()
            failed = [n for n in needs[before:] if re.search(r'fail|error|HTTP \d{3}', n, re.I)]
            health[name] = f'failed: {failed[0][:200]}' if failed else 'ok'
            if daily and not failed and not a.dry_run:
                done[name] = str(today)
        except Exception as e:
            health[name] = f'failed: {core.short_error(e)}'
            needs.append(f'The {name} agent failed and was skipped this run: {core.short_error(e)}')

    def _reviews():
        nonlocal needs
        if 'reviews' in m:
            agents.log_reviews(a.state, revs)

        if revs and any(not r['answered'] for r in revs):
            if gemini:
                done, esc = agents.reply_reviews(api, cfg, revs, a.dry_run)
                needs += esc
                if done:
                    did.append(f'replied to {len(done)} review(s)')
                    desk.report('Marketer', f'{len(done)} review repl{"y" if len(done) == 1 else "ies"} posted', '\n\n'.join(
                        f'**{d["stars"]}★ ({d["lang"]})** "{d["review"]}"\n> {d["reply"]}' for d in done) +
                        '\n\nEach reply passed the length and content checks before posting.')
            else:
                needs.append('Reviews are waiting, and auto-reply is off because GEMINI_API_KEY is missing.')

    agent('reviews', _reviews, daily=False, forced=False)

    def _rollout():
        nonlocal needs
        if cfg.get('release'):
            try:
                line, more, dev, announce = release.rollout(api, cfg, a.state, desk, a.dry_run)
            except Exception as e:
                line, more, dev, announce = None, [f'rollout step failed (the release is neither advanced nor halted today): '
                                                   f'{core.short_error(e)}'], None, None
            if line:
                did.append(line)
            needs += more
            if dev:
                desk.needs_you(dev[0], dev[1], ['dev', 'P1'])
            if announce and not a.dry_run:
                json.dump(announce, open(os.path.join(a.state, 'announce.json'), 'w'))

    agent('rollout', _rollout, daily=False, forced=False)

    def _tokens():
        nonlocal needs
        got, more = tokens.renew(cfg, a.state, a.dry_run)
        did.extend(got)
        needs += more

    agent('tokens', _tokens, daily=True, forced=False)

    skipped = []

    def _social():
        nonlocal needs
        if gemini and 'nopost' not in a.force:
            try:
                res, err = social.daily_post(api, cfg, a.state, m, a.dry_run)
            except Exception as e:
                res, err = None, f'social post failed: {core.short_error(e)}'
            if res:
                pub = res['results']
                did.append(f'post "{res["post"]["topic"]}" on {", ".join(pub) or "no platform yet"}'
                           + (' and as a video on bluesky' if res.get('video') else '')
                           + (' and a reel on instagram' if res.get('reel') and res['reel'][0] else '')
                           + (' and a short on youtube' if res.get('short') else ''))
                links = '\n'.join(f'- {k}: {u}' for k, (u, _) in pub.items()) or '- not published: no platform credentials yet'
                desk.report('Social', res['post']['topic'], f'**{res["post"]["hook"]}**\n\n{res["post"]["long"]}\n\n'
                            f'Pillar: {res["post"]["pillar"]}\n\n## Published\n{links}' +
                            (f'\n- video on bluesky: {res["video"][0]}' + (f' (music only, the voiceover was not made: {res["video"][2]})'
                                                                       if res['video'][2] else '') if res.get('video') else '') +
                            (f'\n- reel on instagram: {res["reel"][0] or "not posted: " + res["reel"][2]}' if res.get('reel') else '') +
                            (f'\n- short on youtube ({res["short"][2] or "dry run"}): {res["short"][0]}' if res.get('short') else '') +
                            ('\n\n## Failed\n' + '\n'.join(f'- {f}' for f in res['failures']) if res['failures'] else '') +
                            f'\n\nCard and text: `content/{res["id"]}/` on the state branch.')
                needs += [f'Social posting failed on {f}' for f in res['failures'] if ': skipped' not in f]
                skipped.extend(f'Not posted, {f}' for f in res['failures'] if ': skipped' in f)
                if pub and not a.dry_run:
                    done['social'] = str(today)
                if not a.dry_run:
                    video = next((f for f in res['failures'] if f.startswith(('video', 'youtube'))), None)
                    desk.goal('the daily post was not published', None if pub else 'no platform published it. ' + '; '.join(res['failures']))
                    desk.goal('the daily video was not posted', None if res.get('video') or res.get('short') or (res.get('reel') and res['reel'][0]) else video or 'no video was made')
            elif err:
                needs.append(err)
                desk.goal('the daily post was not published', err)

    agent('social', _social, daily=True, forced=False)
    needs += skipped

    def _crash_briefs():
        nonlocal needs
        if 'issues' in m:
            briefs, seeded = agents.fix_briefs(api, cfg, m['issues'], a.state, a.repo_root)
            if seeded is not None:
                did.append(f'started watching crashes ({seeded} existing issue(s) recorded)')
            for title, body in briefs:
                desk.needs_you(title, body, ['fix-brief'])
                did.append(f'fix brief: {title}')

    agent('crash briefs', _crash_briefs, daily=False, forced=False)

    def _website():
        nonlocal needs
        if cfg.get('site') and (today.weekday() == 2 or 'page' in a.force):
            try:
                page, err = (None, 'dry run') if a.dry_run else agents.weekly_page(api, cfg, a.repo_root)
            except Exception as e:
                page, err = None, f'page step failed: {core.short_error(e)}'
            if page:
                did.append(f'published /{page["path"]}')
                desk.report('Marketer', f'new page /{page["path"]}',
                            f'**{page["title"]}**\n\n{cfg["site"]["url"].rstrip("/")}/{page["path"]}\n\n'
                            f'Written for these searches: {", ".join(page["queries"])}.\n'
                            'It passed the length, structure and content checks; it goes live with the deploy step of this run.\n'
                            'Next: Search Console impressions for it are checked in the weekly strategy review; '
                            'pages with no impressions after 90 days are removed.')
            elif err and err != 'dry run':
                needs.append(err)

    agent('website', _website, daily=True, forced='page' in a.force)

    def _listing():
        nonlocal needs
        if today.weekday() == 3 or 'listing' in a.force:
            try:
                prop, err = agents.listing_proposal(api, cfg, m)
            except Exception as e:
                prop, err = None, f'listing step failed: {core.short_error(e)}'
            changed = [k for k in agents.LISTING_LIMITS if prop and prop['current'][k] != prop['proposed'][k]]
            auto = cfg.get('listing_auto', True) and str(cfg.get('listing_auto_from', '')) <= str(today)
            if prop and changed and auto and not a.dry_run:
                try:
                    collect.set_listing(api, cfg['package'], cfg['listing_lang'], {k: prop['proposed'][k] for k in changed})
                except Exception as e:
                    needs.append(f'listing change could not be saved on Play: {core.short_error(e)}')
                else:
                    did.append(f'listing updated ({", ".join(changed)})')
                    desk.report('Marketer', f'store listing updated ({cfg["listing_lang"]})',
                                '\n'.join(f'### {k}\nBefore:\n```\n{prop["current"][k]}\n```\nAfter:\n```\n{prop["proposed"][k]}\n```'
                                          for k in changed) +
                                '\n\n### Why\n' + '\n'.join(f'- {r}' for r in prop['rationale']) +
                                f'\n\nExpected: {prop["expected_effect"]}\n\nIt passed the length and content checks. '
                                'Play reviews listing changes before they go live. The next change is a week away, so the '
                                'store conversion in the lab scoreboard can be compared week on week.')
            elif prop and changed:
                did.append('listing proposal')
                body = (f'Mode: **proposal only** until {cfg.get("listing_auto_from", "you switch it on")}. Apply it in Play Console '
                        f'(Grow → Store presence → Main store listing, {cfg["listing_lang"]}) if you agree, then close this issue.\n\n'
                        + '\n'.join(f'### {k}\nNow:\n```\n{prop["current"][k]}\n```\nProposed:\n```\n{prop["proposed"][k]}\n```'
                                    for k in agents.LISTING_LIMITS if prop['current'][k] != prop['proposed'][k]) +
                        '\n\n### Why\n' + '\n'.join(f'- {r}' for r in prop['rationale']) +
                        f'\n\nExpected: {prop["expected_effect"]}\n\nIt passed the length and content checks.')
                desk.needs_you(f'listing proposal {today:%Y-%m}', body, ['proposal'])
            elif err:
                needs.append(err)

    agent('listing', _listing, daily=True, forced='listing' in a.force)

    def _strategy():
        nonlocal needs
        weekly = today.weekday() == 0 or 'strategy' in a.force
        try:
            unread = social.measure(cfg, a.state)
            if weekly:
                needs += [f'Social numbers could not be read from {u}' for u in unread]
        except Exception as e:
            needs.append(f'social measurement failed: {core.short_error(e)}')
        if weekly:
            try:
                book, berr = social.update_playbook(cfg, a.state, m.get('installs')) if gemini else (None, None)
                if book:
                    did.append('social playbook updated')
                elif berr:
                    needs.append(berr)
            except Exception as e:
                needs.append(f'social playbook update failed: {core.short_error(e)}')
            try:
                fmts, ferr = social.scout_formats(cfg, a.state) if gemini else (None, None)
                if fmts:
                    did.append(f'scouted {len(fmts)} video format(s) from YouTube Shorts')
                elif ferr:
                    needs.append(ferr)
            except Exception as e:
                needs.append(f'format scout failed: {core.short_error(e)}')
            strat, err = agents.weekly_strategy(cfg, a.state, m) if gemini else (None, 'weekly strategy skipped: GEMINI_API_KEY missing')
            if strat:
                did.append('weekly strategy review')
                summary = strat.get('summary', '')
                if isinstance(summary, list):
                    summary = '\n'.join(f'- {x}' for x in summary)
                exps = '\n'.join(f'- **{x.get("channel")}**: {x.get("change")} (metric: {x.get("metric")})'
                                 for x in strat.get('experiments', [])[:3]) or '- none'
                desk.report('Strategist', f'week of {today}', f'{summary}\n\n## Numbers\n{numbers(m)}\n\n'
                            f'## Next experiments\n{exps}\n\n## Done this run\n' + '\n'.join(f'- {d}' for d in did) +
                            ('\n\n## Sources not available\n' + '\n'.join(f'- {k}: {e}' for k, e in errors.items()) if errors else '') +
                            '\n\nFull strategy and learnings: `strategy.md` and `learnings.md` on the state branch.')
            elif err:
                needs.append(err)

    agent('strategy', _strategy, daily=True, forced='strategy' in a.force)

    def _dev_queue():
        nonlocal needs
        if gemini:
            try:
                known = [] if a.dry_run or not os.environ.get('GITHUB_TOKEN') else \
                    [i['title'].split(': ', 1)[-1] for i in core.github('GET', '/issues?state=all&labels=dev&per_page=100')]
                items, err = agents.dev_queue(cfg, a.state, m, known, a.repo_root)
            except Exception as e:
                items, err = [], f'dev queue failed: {core.short_error(e)}'
            if err:
                needs.append(err)
            for it in items:
                body = (f'**{it["priority"]} · {it.get("kind", "")} · size {it.get("size", "?")}**\n\n{it.get("why", "")}\n\n'
                        '## Evidence\n' + '\n'.join(f'- {e}' for e in it.get('evidence', [])) +
                        '\n\n## Done when\n' + '\n'.join(f'- [ ] {c}' for c in it.get('acceptance', [])) +
                        (f'\n\n## Where\n{it["where"]}' if it.get('where') else '') +
                        '\n\nClose this issue from the commit or PR that ships it (`Fixes #n`); '
                        'the company then announces it after the release.')
                desk.needs_you(it['title'], body, ['dev', it['priority']])
                did.append(f'dev queue: {it["priority"]} {it["title"]}')

    agent('dev queue', _dev_queue, daily=True, forced='devqueue' in a.force)

    def _build_check():
        nonlocal needs
        if 'buildcheck' in a.force and cfg.get('release'):
            line, more = release.build_check(cfg, a.repo_root, desk, a.key, a.state)
            if line:
                did.append(line)
            needs += more

    agent('build check', _build_check, daily=False, forced=False)

    def _release_train():
        nonlocal needs
        try:
            line, more = release.train(lambda: core.Api(core.token(a.key)), cfg, a.state, a.repo_root, 'release' in a.force,
                                       desk, a.dry_run, a.key)
        except Exception as e:
            line, more = None, [f'release train failed: {core.short_error(e)}']
        if line:
            did.append(line)
        needs += more

    agent('release train', _release_train, daily=True, forced='release' in a.force)

    def _setup_check():
        nonlocal needs
        try:
            desk.checklist(*setup.render(cfg, setup.check(cfg, errors)))
        except Exception as e:
            needs.append(f'setup checklist failed: {core.short_error(e)}')

    agent('setup check', _setup_check, daily=False, forced=False)

    if needs:
        desk.needs_you(f'needs you {today}', '\n'.join(f'- {n}' for n in needs) + f'\n\n## Numbers\n{numbers(m)}\n\n'
                       f'Done automatically this run: {"; ".join(did) or "nothing"}.')
    try:
        desk.close_old_reports(today)
    except Exception as e:
        print(f'closing old needs-you reports failed: {core.short_error(e)}')

    if not a.dry_run:
        json.dump(done, open(done_path, 'w'))
        json.dump({'date': str(today), 'time': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
                   'toolkit': os.environ.get('TOOLKIT_SHA', ''), 'agents': health, 'sources_failed': errors,
                   'escalations': len(needs), 'did': did}, open(os.path.join(a.state, 'health.json'), 'w'), indent=1)
        hp = os.path.join(a.state, 'health.csv')
        new = not os.path.exists(hp)
        with open(hp, 'a', newline='') as f:
            w = csv.writer(f, lineterminator='\n')
            if new:
                w.writerow(['date', 'agent', 'status'])
            for k, v in health.items():
                w.writerow([today, k, v])
            for k, v in errors.items():
                w.writerow([today, f'source:{k}', f'failed: {v}'])

    os.makedirs(os.path.join(a.state, 'digests'), exist_ok=True)
    with open(os.path.join(a.state, 'digests', f'{today}.md'), 'w') as f:
        f.write(f'# {cfg["name"]}, {today}\n\n{numbers(m)}\n\nDone: {"; ".join(did) or "nothing"}\n\n'
                f'Escalated: {len(needs)}\n\nSources failed: {json.dumps(errors)}\n')
    print(f'{cfg["name"]}: done [{"; ".join(did) or "nothing"}] | escalations {len(needs)} | '
          f'sources failed: {", ".join(errors) or "none"}')


if __name__ == '__main__':
    main()
