"""Shared plumbing: Google service-account auth, API calls, Gemini, GitHub issues, git."""
import base64, datetime as dt, json, os, re, socket, subprocess, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request

SCOPES = ' '.join([
    'https://www.googleapis.com/auth/androidpublisher',
    'https://www.googleapis.com/auth/playdeveloperreporting',
    'https://www.googleapis.com/auth/webmasters.readonly',
    'https://www.googleapis.com/auth/devstorage.read_only',
])


CALLS = None
SECRETS = [re.compile(p, re.S) for p in (
    r'gh[pousr]_[A-Za-z0-9]{30,}', r'github_pat_[A-Za-z0-9_]{30,}', r'AIza[0-9A-Za-z_-]{35}',
    r'sk-ant-[A-Za-z0-9_-]{20,}', r'ya29\.[A-Za-z0-9._-]{20,}', r'xox[abp]-[A-Za-z0-9-]{20,}',
    r'eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}', r'EAA[A-Za-z0-9]{60,}',
    r'-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----',
    r'(?i)(?<=bearer )[A-Za-z0-9._~+/-]{20,}', r'(?i)(?<=authorization: )\S.{8,}',
    r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}')]
PASSWORD = re.compile(r'(?i)((?:store|key|release[_a-z]*)_?pass(?:word)?\b\s*[=:]?\s*)(["\'])([^"\'\n]{1,80})\2?')
KEEP_EMAIL = re.compile(r'noreply@|@users\.noreply|@example\.')


def scrub(text):
    """The text with credentials and email addresses replaced, for anything that is written into a repo."""
    text = PASSWORD.sub(lambda m: f'{m.group(1)}{m.group(2)}[removed]{m.group(2)}', text)
    for p in SECRETS:
        text = p.sub(lambda m: m.group(0) if KEEP_EMAIL.search(m.group(0)) else '[removed]', text)
    return text


def record(model, prompt, reply, error):
    """Appends one model call to the day's file under CALLS; a failure to write never stops the shift."""
    if not CALLS:
        return
    try:
        f = sys._getframe(1)
        while f.f_back and f.f_globals.get('__name__') == __name__:
            f = f.f_back
        now = dt.datetime.now(dt.timezone.utc)
        os.makedirs(CALLS, exist_ok=True)
        with open(os.path.join(CALLS, f'{now:%Y-%m-%d}.jsonl'), 'a') as out:
            out.write(json.dumps({'at': now.isoformat(timespec='seconds'), 'model': model,
                                  'agent': f'{f.f_globals.get("__name__", "")}.{f.f_code.co_name}',
                                  'prompt': scrub(prompt), 'reply': scrub(reply) if reply else None, 'error': error},
                                 ensure_ascii=False) + '\n')
    except Exception as e:
        print(f'model call not recorded: {type(e).__name__}: {e}', flush=True)


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def token(key_path, scopes=SCOPES):
    key = json.loads(open(key_path).read(), strict=False)
    now = int(time.time())
    head = b64(json.dumps({'alg': 'RS256', 'typ': 'JWT'}).encode())
    claim = b64(json.dumps({'iss': key['client_email'], 'scope': scopes, 'aud': key['token_uri'],
                            'iat': now, 'exp': now + 3600}).encode())
    fd, pem = tempfile.mkstemp()
    try:
        der = re.sub(r'-----[A-Z ]+-----|\\n|\s', '', key['private_key'])
        os.write(fd, ('-----BEGIN PRIVATE KEY-----\n' + '\n'.join(der[i:i + 64] for i in range(0, len(der), 64))
                      + '\n-----END PRIVATE KEY-----\n').encode())
        os.close(fd)
        sig = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', pem], input=f'{head}.{claim}'.encode(),
                             capture_output=True, check=True).stdout
    finally:
        os.remove(pem)
    body = urllib.parse.urlencode({'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
                                   'assertion': f'{head}.{claim}.{b64(sig)}'}).encode()
    return json.load(urllib.request.urlopen(key['token_uri'], body, timeout=60))['access_token']


def fetch(req, timeout=60):
    """urlopen with retries for failures that are safe to repeat: rate limits, and server or network errors on reads."""
    method = req.get_method()
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if attempt == 3 or not (e.code == 429 or (e.code >= 500 and method == 'GET')):
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            never_sent = isinstance(getattr(e, 'reason', None), (socket.gaierror, ConnectionRefusedError))
            if attempt == 3 or (method != 'GET' and not never_sent):
                raise
        time.sleep([5, 20, 60][attempt])


class Api:
    def __init__(self, tok):
        self.tok = tok

    def call(self, url, body=None, raw=False, method=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method=method, headers={'Authorization': 'Bearer ' + self.tok,
                                                              'Content-Type': 'application/json'})
        out = fetch(req)
        return out if raw else (json.loads(out) if out else {})


def short_error(e):
    if isinstance(e, urllib.error.HTTPError):
        try:
            return f'HTTP {e.code}: {json.loads(e.read())["error"]["message"][:160]}'
        except Exception:
            return f'HTTP {e.code}'
    return str(e)[:200]


def ask(prompt, as_json=False):
    """One Gemini call; returns (text, error)."""
    key = os.environ.get('GEMINI_API_KEY')
    if not key:
        return None, 'GEMINI_API_KEY not set'
    body = {'contents': [{'parts': [{'text': prompt}]}]}
    if as_json:
        body['generationConfig'] = {'responseMimeType': 'application/json'}
    errors = []
    for model in dict.fromkeys([os.environ.get('GEMINI_MODEL', 'gemini-3.1-flash-lite'),
                                os.environ.get('GEMINI_FALLBACK_MODEL', 'gemini-flash-latest')]):
        url = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={'Content-Type': 'application/json', 'x-goog-api-key': key})
        try:
            res = json.loads(fetch(req, timeout=120))
            text = res['candidates'][0]['content']['parts'][0]['text'].strip()
            record(model, prompt, text, None)
            return text, None
        except Exception as e:
            errors.append(f'{model}: {short_error(e)}')
            record(model, prompt, None, errors[-1])
    return None, '; '.join(errors)


def ask_json(prompt):
    text, err = ask(prompt, as_json=True)
    if err:
        return None, err
    try:
        return json.loads(text), None
    except ValueError:
        return None, 'model returned invalid JSON'


def github(method, path, body=None):
    repo = os.environ['GITHUB_REPOSITORY']
    req = urllib.request.Request(f'https://api.github.com/repos/{repo}{path}', method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'],
                                          'Accept': 'application/vnd.github+json'})
    raw = fetch(req, timeout=30)
    return json.loads(raw) if raw else {}


def git(root, *args):
    subprocess.run(['git', '-C', root, '-c', 'user.name=github-actions[bot]',
                    '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com', *args], check=True)
