"""Analyst: reads Play, Reporting, Search Console, bulk reports and Play search for one app."""
import csv, datetime as dt, io, os, re, urllib.error, urllib.parse, urllib.request, zipfile

REPORTING = 'https://playdeveloperreporting.googleapis.com/v1beta1/apps/'
PUBLISHER = 'https://androidpublisher.googleapis.com/androidpublisher/v3/applications/'


def vitals(api, pkg):
    base = REPORTING + pkg
    out = {}
    for ms, base_metric, metric, key in [
            ('crashRateMetricSet', 'crashRate', 'userPerceivedCrashRate28dUserWeighted', 'crash_28d'),
            ('anrRateMetricSet', 'anrRate', 'userPerceivedAnrRate28dUserWeighted', 'anr_28d')]:
        fresh = api.call(f'{base}/{ms}')['freshnessInfo']['freshnesses']
        end = next(f['latestEndTime'] for f in fresh if f['aggregationPeriod'] == 'DAILY')
        end_day = dt.date(end['year'], end['month'], end['day']) - dt.timedelta(days=1)
        start = end_day - dt.timedelta(days=6)
        tz = {'id': 'America/Los_Angeles'}
        body = {'timelineSpec': {'aggregationPeriod': 'DAILY',
                                 'startTime': {'year': start.year, 'month': start.month, 'day': start.day, 'timeZone': tz},
                                 'endTime': {'year': end_day.year, 'month': end_day.month, 'day': end_day.day, 'timeZone': tz}},
                'metrics': [base_metric, metric]}
        rows = api.call(f'{base}/{ms}:query', body).get('rows', [])
        vals = [float(m['decimalValue']['value']) for r in rows for m in r['metrics']
                if m['metric'] == metric and 'decimalValue' in m]
        out[key] = vals[-1] if vals else None
    return out


def reviews(api, pkg):
    url = f'{PUBLISHER}{pkg}/reviews?maxResults=100'
    items = []
    for rv in api.call(url).get('reviews', []):
        user = rv['comments'][0]['userComment']
        answered = any('developerComment' in c for c in rv['comments'])
        when = dt.datetime.fromtimestamp(int(user['lastModified']['seconds']), dt.timezone.utc)
        items.append({'id': rv['reviewId'], 'stars': user['starRating'], 'lang': user.get('reviewerLanguage', ''),
                      'text': user.get('text', '').strip(), 'version': user.get('appVersionName', ''),
                      'device': user.get('deviceMetadata', {}).get('productName', ''),
                      'age_days': (dt.datetime.now(dt.timezone.utc) - when).days, 'answered': answered})
    return items


def search_console(api, site):
    end = dt.date.today() - dt.timedelta(days=3)
    start = end - dt.timedelta(days=6)
    url = ('https://www.googleapis.com/webmasters/v3/sites/' + urllib.parse.quote(site, safe='')
           + '/searchAnalytics/query')
    total = api.call(url, {'startDate': str(start), 'endDate': str(end)}).get('rows', [{}])
    top = api.call(url, {'startDate': str(start), 'endDate': str(end), 'dimensions': ['query'], 'rowLimit': 10}).get('rows', [])
    pages = api.call(url, {'startDate': str(start), 'endDate': str(end), 'dimensions': ['page'], 'rowLimit': 10}).get('rows', [])
    t = total[0] if total else {}
    return {'window': f'{start}..{end}', 'clicks': int(t.get('clicks', 0)), 'impressions': int(t.get('impressions', 0)),
            'top_queries': [(r['keys'][0], int(r['clicks']), int(r['impressions']), round(r['position'], 1)) for r in top],
            'top_pages': [(r['keys'][0], int(r['clicks']), int(r['impressions'])) for r in pages]}


def csv_rows(raw):
    text = raw.decode('utf-16') if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else raw.decode('utf-8-sig')
    return list(csv.DictReader(io.StringIO(text)))


def bucket_raw(api, bucket, name):
    return api.call(f'https://storage.googleapis.com/storage/v1/b/{bucket}/o/{urllib.parse.quote(name, safe="")}?alt=media',
                    raw=True)


def bucket_csv(api, bucket, name):
    return csv_rows(bucket_raw(api, bucket, name))


def months(today):
    return sorted({(today - dt.timedelta(days=d)).strftime('%Y%m') for d in (0, 28)})


def revenue(api, pkg, bucket):
    """Purchase counts and amounts from Play's estimated sales report. Only totals leave this function: the rows
    carry each buyer's city and postcode."""
    today = dt.date.today()
    sales = []
    for ym in months(today):
        try:
            z = zipfile.ZipFile(io.BytesIO(bucket_raw(api, bucket, f'sales/salesreport_{ym}.zip')))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise
        for name in z.namelist():
            for row in csv_rows(z.read(name)):
                if (row.get('Package ID') or row.get('Product ID')) != pkg:
                    continue
                try:
                    amount = float((row.get('Charged Amount') or '0').replace(',', ''))
                    day = dt.date.fromisoformat((row.get('Order Charged Date') or '')[:10])
                except ValueError:
                    continue
                sales.append((day, (row.get('Financial Status') or '').lower(), row.get('Product Type') or '',
                              row.get('SKU ID') or '', row.get('Currency of Sale') or '', amount))
    out = {'window': f'{today - dt.timedelta(days=27)}..{today}', 'charged_28d': 0, 'charged_7d': 0, 'refunds_28d': 0,
           'amount_28d': {}, 'products_28d': {}}
    for day, status, kind, sku, cur, amount in sales:
        if (today - day).days > 27:
            continue
        if 'refund' in status:
            out['refunds_28d'] += 1
        elif status == 'charged':
            out['charged_28d'] += 1
            out['charged_7d'] += (today - day).days < 7
            out['amount_28d'][cur] = round(out['amount_28d'].get(cur, 0) + amount, 2)
            key = f'{sku} ({kind})'
            out['products_28d'][key] = out['products_28d'].get(key, 0) + 1
    out.update(subscriptions(api, pkg, bucket, today))
    return out


def subscriptions(api, pkg, bucket, today):
    prefix = f'financial-stats/subscriptions/subscriptions_{pkg}_'
    names = [o['name'] for o in api.call(f'https://storage.googleapis.com/storage/v1/b/{bucket}/o?prefix='
                                         + urllib.parse.quote(prefix, safe='')).get('items', [])]
    active, new = {}, {}
    for name in names:
        if not any(name.endswith(f'_{ym}_country.csv') for ym in months(today)):
            continue
        for row in bucket_csv(api, bucket, name):
            day, sku = dt.date.fromisoformat(row['Date']), row.get('Product ID') or ''
            active.setdefault(day, {}).setdefault(sku, 0)
            active[day][sku] += int(float(row.get('Active Subscriptions') or 0))
            if (today - day).days < 28:
                new[sku] = new.get(sku, 0) + int(float(row.get('New Subscriptions') or 0))
    if not active:
        return {}
    last = max(active)
    return {'subscriptions_last_day': str(last), 'active_subscriptions': sum(active[last].values()),
            'new_subscriptions_28d': sum(new.values())}


def installs(api, pkg, bucket):
    today = dt.date.today()
    daily = {}
    for ym in sorted({(today - dt.timedelta(days=d)).strftime('%Y%m') for d in (0, 20)}):
        try:
            rows = bucket_csv(api, bucket, f'stats/installs/installs_{pkg}_{ym}_overview.csv')
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise
        for row in rows:
            value = row.get('Daily Device Installs') or row.get('Install events') or '0'
            daily[dt.date.fromisoformat(row['Date'])] = int(value or 0)
    if not daily:
        return {}
    last = max(daily)
    recent = sum(daily.get(last - dt.timedelta(days=i), 0) for i in range(7))
    prior = sum(daily.get(last - dt.timedelta(days=i), 0) for i in range(7, 14))
    out = {'last_day': str(last), 'installs_7d': recent, 'installs_prev_7d': prior}
    out.update(store_performance(api, pkg, bucket))
    return out


def store_performance(api, pkg, bucket):
    today = dt.date.today()
    visits, acqs, campaigns = {}, {}, {}
    for ym in sorted({(today - dt.timedelta(days=d)).strftime('%Y%m') for d in (0, 20)}):
        try:
            rows = bucket_csv(api, bucket, f'stats/store_performance/store_performance_{pkg}_{ym}_traffic_source.csv')
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise
        for row in rows:
            day = dt.date.fromisoformat(row['Date'])
            n = int(float(row.get('Store listing acquisitions') or 0))
            visits[day] = visits.get(day, 0) + int(float(row.get('Store listing visitors') or 0))
            acqs[day] = acqs.get(day, 0) + n
            camp = row.get('UTM campaign') or ''
            if ym == today.strftime('%Y%m') and camp and camp != 'Other':
                campaigns[camp] = campaigns.get(camp, 0) + n
    if not visits:
        return {}
    last = max(visits)
    week = lambda d, start: sum(d.get(last - dt.timedelta(days=i), 0) for i in range(start, start + 7))
    out = {'listing_last_day': str(last), 'listing_visitors_7d': week(visits, 0), 'listing_acquisitions_7d': week(acqs, 0),
           'listing_visitors_prev_7d': week(visits, 7), 'listing_acquisitions_prev_7d': week(acqs, 7)}
    if campaigns:
        out['utm_this_month'] = dict(sorted(campaigns.items(), key=lambda kv: -kv[1]))
    return out


def ranks(pkg, queries, history):
    today = dt.date.today().isoformat()
    rows = []
    for q, gl, hl in queries:
        url = 'https://play.google.com/store/search?' + urllib.parse.urlencode({'q': q, 'c': 'apps', 'gl': gl, 'hl': hl})
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept-Language': hl})
        try:
            page = urllib.request.urlopen(req, timeout=30).read().decode('utf-8', 'replace')
        except Exception:
            continue
        ids = []
        for m in re.finditer(r'details\?id=([A-Za-z0-9_.]+)', page):
            if m.group(1) not in ids:
                ids.append(m.group(1))
        rows.append([today, q, gl, ids.index(pkg) + 1 if pkg in ids else '', len(ids), ids[0] if ids else ''])
    new = not os.path.exists(history)
    with open(history, 'a', newline='') as f:
        w = csv.writer(f, lineterminator='\n')
        if new:
            w.writerow(['date', 'query', 'country', 'our_rank', 'results_seen', 'top_app'])
        w.writerows(rows)
    return {f'{r[1]} [{r[2]}]': r[3] for r in rows}


def error_issues(api, pkg):
    out = []
    for kind in ('CRASH', 'ANR'):
        url = f'{REPORTING}{pkg}/errorIssues:search?pageSize=50&filter=' + urllib.parse.quote(f'errorIssueType = {kind}')
        for i in api.call(url).get('errorIssues', []):
            out.append({'id': i['name'].rsplit('/', 1)[-1], 'type': i.get('type', kind), 'cause': i.get('cause', ''),
                        'location': i.get('location', ''), 'reports': int(i.get('errorReportCount', 0) or 0),
                        'users': int(i.get('distinctUsers', 0) or 0),
                        'first_version': (i.get('firstAppVersion') or {}).get('versionCode'),
                        'last_version': (i.get('lastAppVersion') or {}).get('versionCode'),
                        'uri': i.get('issueUri', '')})
    return out


def error_sample(api, pkg, issue_id):
    url = (f'{REPORTING}{pkg}/errorReports:search?pageSize=1&filter='
           + urllib.parse.quote(f'errorIssueId = {issue_id}'))
    reports = api.call(url).get('errorReports', [])
    return reports[0].get('reportText', '')[:6000] if reports else ''


def set_listing(api, pkg, lang, fields):
    edit = api.call(f'{PUBLISHER}{pkg}/edits', {})['id']
    try:
        cur = api.call(f'{PUBLISHER}{pkg}/edits/{edit}/listings/{lang}')
        api.call(f'{PUBLISHER}{pkg}/edits/{edit}/listings/{lang}', {**cur, **fields, 'language': lang}, method='PUT')
        api.call(f'{PUBLISHER}{pkg}/edits/{edit}:commit', {})
    except Exception:
        try:
            api.call(f'{PUBLISHER}{pkg}/edits/{edit}', method='DELETE')
        except Exception:
            pass
        raise


def listing(api, pkg, lang):
    edit = api.call(f'{PUBLISHER}{pkg}/edits', {})['id']
    try:
        return api.call(f'{PUBLISHER}{pkg}/edits/{edit}/listings/{lang}')
    finally:
        api.call(f'{PUBLISHER}{pkg}/edits/{edit}', method='DELETE')
