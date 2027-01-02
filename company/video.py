"""Video desk: turns the day's post into a short vertical video built from the same checked text and real store
screenshots, so nothing is shown or said in the video that the post did not already pass. The voice reads that
text; the music under it is generated here, so no track is licensed or borrowed."""
import base64, hashlib, html, json, os, shutil, subprocess, urllib.error, urllib.request, wave

from . import core, social

W, H, FPS, FADE, CTA = 1080, 1920, 30, 0.4, 1.8
VOICES = ['Sulafat', 'Achird', 'Puck', 'Aoede', 'Charon', 'Leda']


def scenes(cfg, post, shot, icon):
    """(html body, seconds, spoken text) per scene; only fields the post's content checks covered are used."""
    e = html.escape
    img = lambda p, cls: f'<img class="{cls}" src="file://{os.path.abspath(p)}">' if p else ''
    out = [(f'<h1 class="big">{e(post["headline"])}</h1>', 2.6, post['headline'])]
    lay = post.get('layout', 'screenshot')
    if lay == 'myth_fact':
        myth, fact = social.word(post, 'myth'), social.word(post, 'fact')
        out.append((f'<div class="panel myth"><b>{e(myth)}</b><span>{e(post["myth"])}</span></div>', 3.0, f'{myth}: {post["myth"]}'))
        out.append((f'<div class="panel myth"><b>{e(myth)}</b><span>{e(post["myth"])}</span></div>'
                    f'<div class="panel fact"><b>{e(fact)}</b>{e(post["fact"])}</div>', 3.6, f'{fact}: {post["fact"]}'))
    elif lay == 'steps':
        for n in range(1, len(post['steps']) + 1):
            out.append((f'<h2>{e(post["headline"])}</h2><ol>{"".join(f"<li>{e(s)}</li>" for s in post["steps"][:n])}</ol>', 2.4, post['steps'][n - 1]))
    else:
        out.append((f'<h2>{e(post["headline"])}</h2><p>{e(post["sub"])}</p>'
                    + (f'<div class="phone">{img(shot, "")}</div>' if shot else ''), 4.2, post['sub']))
    if lay in ('myth_fact', 'steps') and shot:
        out.append((f'<p style="margin-top:36px">{e(post["sub"])}</p><div class="phone">{img(shot, "")}</div>', 3.0, post['sub']))
    out.append((f'{img(icon, "icon")}<h1>{e(cfg["name"])}</h1><p>{e(social.word(post, "play"))}</p>', CTA - FADE, ''))
    return out


def page(cfg, body, last):
    color = cfg.get('brand_color', '#1763AE')
    return f'''<!doctype html><html><head><meta charset="utf-8"><style>
html,body{{margin:0;width:{W}px;height:{H}px;overflow:hidden}}
body{{font-family:-apple-system,"Segoe UI",Roboto,"Noto Sans",sans-serif;background:linear-gradient(160deg,{color} 0%,#0b1220 100%);color:#fff}}
.wrap{{padding:150px 90px 0;height:100%;box-sizing:border-box;display:flex;flex-direction:column}}
.center{{justify-content:center;align-items:center;text-align:center;padding-top:0}}
.app{{font-size:40px;font-weight:600;opacity:.85;letter-spacing:.5px}}
h1{{font-size:96px;line-height:1.06;margin:36px 0 26px;font-weight:800}}
.big{{font-size:112px;margin-top:420px}}
h2{{font-size:64px;line-height:1.1;margin:36px 0 20px;font-weight:800}}
p{{font-size:48px;line-height:1.3;margin:0;opacity:.92}}
.phone{{margin:70px auto 0;width:800px;flex:none;border-radius:56px 56px 0 0;overflow:hidden;border:12px solid #111;border-bottom:0;
background:#111;box-shadow:0 30px 80px rgba(0,0,0,.45)}}
.phone img{{width:100%;display:block}}
.icon{{width:300px;height:300px;border-radius:66px;box-shadow:0 30px 80px rgba(0,0,0,.45)}}
.panel{{border-radius:36px;padding:44px 50px;margin-top:44px;font-size:56px;line-height:1.25}}
.panel b{{display:block;font-size:34px;letter-spacing:4px;text-transform:uppercase;margin-bottom:14px;opacity:.85}}
.myth{{background:rgba(255,255,255,.08);border:3px dashed rgba(255,255,255,.35)}} .myth span{{text-decoration:line-through;opacity:.8}}
.fact{{background:#fff;color:#0b1220}}
ol{{margin:50px 0 0;padding:0;list-style:none;counter-reset:s}}
li{{counter-increment:s;font-size:54px;line-height:1.25;margin-bottom:44px;display:flex;align-items:center}}
li:before{{content:counter(s);flex:none;width:100px;height:100px;border-radius:50%;background:#fff;color:{color};font-weight:800;
display:flex;align-items:center;justify-content:center;margin-right:36px;font-size:52px}}
</style></head><body><div class="wrap{' center' if last else ''}">{'' if last else f'<div class="app">{html.escape(cfg["name"])}</div>'}{body}</div></body></html>'''


def speak(cfg, text, lang='English'):
    """(WAV bytes, None) of the text read aloud by Gemini, or (None, why)."""
    key = os.environ.get('GEMINI_API_KEY')
    if not key:
        return None, 'GEMINI_API_KEY not set'
    voice = (cfg.get('social') or {}).get('voice') or VOICES[hashlib.sha256(cfg['package'].encode()).digest()[0] % len(VOICES)]
    errors = []
    for model in dict.fromkeys([os.environ.get('GEMINI_TTS_MODEL', 'gemini-3.8-flash-lite-tts'), 'gemini-3.8-flash-tts']):
        body = {'model': model, 'response_format': {'type': 'audio'}, 'generation_config': {'speech_config': [{'voice': voice}]},
                'input': [{'type': 'user_input', 'content': [{'type': 'text', 'text': text, 'annotations': [
                    {'type': 'speech_metadata', 'style': f'warm and clear, a friendly short-video narrator, unhurried, speaking {lang} as a native speaker'}]}]}]}
        req = urllib.request.Request('https://generativelanguage.googleapis.com/v1beta/interactions', data=json.dumps(body).encode(),
                                     headers={'Content-Type': 'application/json', 'x-goog-api-key': key})
        try:
            res = json.loads(core.fetch(req, timeout=120))
            found = [c['data'] for st in res.get('steps', []) if st.get('type') == 'model_output'
                     for c in st.get('content', []) if c.get('type') == 'audio' and c.get('data')]
            raw = base64.b64decode(found[-1]) if found else b''
            if raw[:4] != b'RIFF':
                raise ValueError('the reply held no WAV audio')
            core.record(model, text, f'[{len(raw)} bytes of WAV audio, voice {voice}]', None)
            return raw, None
        except Exception as e:
            errors.append(f'{model}: {core.short_error(e) or type(e).__name__}')
            core.record(model, text, None, errors[-1])
    return None, '; '.join(errors)


def bed(cfg, secs):
    """ffmpeg source for a soft four-chord loop; tempo and key come from the package name so each app keeps its own."""
    h = hashlib.sha256(cfg['package'].encode()).digest()
    beat, root = 60 / (92 + h[1] % 5 * 6), 110 * 2 ** ((h[2] % 6) / 12)
    bar = f'floor(mod(t/{4 * beat:.4f},4))'
    chord = f'(eq({bar},0)*1+eq({bar},1)*0.8409+eq({bar},2)*1.3348+eq({bar},3)*1.4983)'
    step = f'floor(mod(t/{beat / 2:.4f},4))'
    note = f'(eq({step},0)*2+eq({step},1)*2.5198+eq({step},2)*2.9966+eq({step},3)*4)'
    tn, tb = f'mod(t,{beat / 2:.4f})', f'mod(t,{beat:.4f})'
    expr = (f'0.10*(sin(2*PI*{root:.2f}*{chord}*t)+sin(2*PI*{root * 1.4983:.2f}*{chord}*t)+0.7*sin(2*PI*{root * 2:.2f}*{chord}*t))'
            f'*(0.8+0.2*sin(2*PI*0.2*t))'
            f'+0.16*sin(2*PI*{root:.2f}*{chord}*{note}*{tn})*exp(-9*{tn})'
            f'+0.30*sin(2*PI*(45+70*exp(-28*{tb}))*{tb})*exp(-9*{tb})')
    return f"aevalsrc='{expr}':s=44100:d={secs:.2f}"


def render(cfg, post, screens, icon, out):
    """Writes the MP4 at `out` and returns why there is no voice (None when there is one), or raises; frames are drawn
    by Chrome and joined by ffmpeg."""
    if not shutil.which('ffmpeg'):
        raise RuntimeError('ffmpeg is not installed on this runner')
    shot = screens[max(0, min(len(screens), int(post.get('screenshot') or 1)) - 1)] if screens else None
    parts = scenes(cfg, post, shot, icon)
    work = out[:-4] + '-frames'
    os.makedirs(work, exist_ok=True)
    try:
        wav, mute = speak(cfg, ' ... '.join(say for _, _, say in parts if say), post.get('lang', 'English'))
        if wav:
            voice = os.path.join(work, 'voice.wav')
            open(voice, 'wb').write(wav)
            with wave.open(voice) as w:
                spoken = w.getnframes() / w.getframerate() + 0.25
            chars = sum(len(say) for _, _, say in parts)
            parts = [(body, max(1.6, spoken * len(say) / chars) if say else secs, say) for body, secs, say in parts]
        cmd, chain, at = ['ffmpeg', '-y', '-loglevel', 'error'], [], 0.0
        for n, (body, secs, _) in enumerate(parts):
            src, png = os.path.join(work, f'{n}.html'), os.path.join(work, f'{n}.png')
            open(src, 'w').write(page(cfg, body, n == len(parts) - 1))
            subprocess.run([social.chrome(), '--headless=new', '--disable-gpu', '--hide-scrollbars', '--no-sandbox',
                            '--allow-file-access-from-files', f'--window-size={W},{H}', f'--screenshot={os.path.abspath(png)}',
                            'file://' + os.path.abspath(src)], check=True, capture_output=True, timeout=120)
            cmd += ['-loop', '1', '-framerate', str(FPS), '-t', f'{secs + FADE:.2f}', '-i', png]
            chain.append(f'[{n}:v]scale={W}:{H},format=yuv420p,setsar=1[s{n}]')
        prev = 's0'
        for n in range(1, len(parts)):
            at += parts[n - 1][1]
            chain.append(f'[{prev}][s{n}]xfade=transition=fade:duration={FADE}:offset={at:.2f}[x{n}]')
            prev = f'x{n}'
        total = sum(s for _, s, _ in parts) + FADE
        cmd += ['-f', 'lavfi', '-i', bed(cfg, total)]
        fade = f'afade=t=in:d=0.5,afade=t=out:st={total - 1:.2f}:d=1'
        if wav:
            cmd += ['-i', voice]
            chain.append(f'[{len(parts)}:a]volume=0.35,{fade}[m];[{len(parts) + 1}:a]adelay=250:all=1,volume=1.6[v];'
                         f'[m][v]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.89,aformat=channel_layouts=stereo[a]')
        else:
            chain.append(f'[{len(parts)}:a]volume=0.8,{fade},aformat=channel_layouts=stereo[a]')
        cmd += ['-filter_complex', ';'.join(chain), '-map', f'[{prev}]', '-map', '[a]',
                '-t', f'{total:.2f}', '-r', str(FPS), '-c:v', 'libx264', '-preset', 'medium', '-crf', '22', '-pix_fmt', 'yuv420p',
                '-c:a', 'aac', '-b:a', '96k', '-movflags', '+faststart', out]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if done.returncode or not os.path.exists(out):
            raise RuntimeError(f'ffmpeg could not build the video: {done.stderr.strip()[-300:]}')
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return mute


FOOTAGE_TAG = 'footage'
PHONE = (676, 1500, 202, 250)


def footage(dest):
    """Downloads the app repo's `footage` release (screen recordings of passing device cases, replaced each morning by
    the office) into `dest`; returns [(mp4, {'case', 'doc', 'timeline', 'seconds'})], or [] when there is none."""
    try:
        rel = core.github('GET', f'/releases/tags/{FOOTAGE_TAG}')
    except Exception:
        return []

    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(Stay)
    os.makedirs(dest, exist_ok=True)
    for a in rel.get('assets', []):
        req = urllib.request.Request(a['url'], headers={'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'],
                                                        'Accept': 'application/octet-stream'})
        try:
            data = opener.open(req, timeout=120).read()
        except urllib.error.HTTPError as e:
            if e.code not in (301, 302, 307):
                raise
            data = core.fetch(urllib.request.Request(e.headers['Location']), timeout=120)
        open(os.path.join(dest, os.path.basename(a['name'])), 'wb').write(data)
    out = []
    for meta in sorted(f for f in os.listdir(dest) if f.endswith('.json') and f != 'footage.json'):
        mp4 = os.path.join(dest, meta[:-5] + '.mp4')
        if not os.path.exists(mp4):
            continue
        probe = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', mp4],
                               capture_output=True, text=True)
        try:
            secs = float(probe.stdout.strip())
        except ValueError:
            continue
        if secs >= 3:
            out.append((mp4, {**json.load(open(os.path.join(dest, meta))), 'seconds': round(secs, 1)}))
    return out


def setup_steps(clips):
    """Labels every recording passes through (first-run screens), which the video should not dwell on."""
    sets = [{lbl for _, _, lbl in m['timeline']} for _, m in clips]
    return set.intersection(*sets) if len(sets) > 1 else set()


def past_setup(m, setup):
    """The second at which the recording leaves first-run setup and shows the app itself."""
    steps = [t for t, _, lbl in m['timeline'] if lbl not in setup]
    return max(0.0, min((steps[0] if steps else 1.0) - 0.4, m['seconds'] - 2))


def cuts(cfg, lines, clips):
    """Which clip, from which second, plays under each spoken line. A model matches lines to what each clip shows;
    anything it gets wrong falls back to the clips in order, starting just before their first step."""
    info = [{'clip': m['case'], 'seconds': m['seconds'], 'about': m.get('doc', ''), 'steps': m['timeline'][:30]} for _, m in clips]
    p, err = core.ask_json(f"""You cut a short vertical video for {cfg['name']} from screen recordings of the real app.
Recordings (steps are [second, tap|see, on-screen text]): {json.dumps(info, ensure_ascii=False)[:9000]}
Spoken lines, in order, each about 2-4 seconds: {json.dumps(lines, ensure_ascii=False)}
For each line pick the recording and start second whose screen best shows what the line says, starting about half a
second before the matching step; prefer showing several different screens across the lines; skip first-run setup
screens unless a line is about them. Return JSON: {{"cuts": [{{"line": 0, "clip": "name", "start": 1.5}}]}}""")
    names = {m['case']: m for _, m in clips}
    setup = setup_steps(clips)
    chosen = {}
    for c in (p or {}).get('cuts', []) if not err else []:
        m = names.get(c.get('clip'))
        if m and isinstance(c.get('line'), int) and 0 <= c['line'] < len(lines) and isinstance(c.get('start'), (int, float)):
            chosen[c['line']] = (c['clip'], max(past_setup(m, setup), min(float(c['start']), m['seconds'] - 2)))
    order = [m for _, m in clips]
    for n in range(len(lines)):
        if n not in chosen:
            m = order[n % len(order)]
            chosen[n] = (m['case'], past_setup(m, setup))
    return [chosen[n] for n in range(len(lines))]


def overlay_page(cfg, top, caption, tag, hook):
    e = html.escape
    color = cfg.get('brand_color', '#1763AE')
    return f'''<!doctype html><html><head><meta charset="utf-8"><style>
html,body{{margin:0;width:{W}px;height:{H}px;overflow:hidden;background:transparent}}
body{{font-family:-apple-system,"Segoe UI",Roboto,"Noto Sans",sans-serif;color:#fff;position:relative}}
.top{{position:absolute;top:70px;left:70px;right:70px;text-align:center;font-size:58px;line-height:1.12;font-weight:800;
text-shadow:0 4px 18px rgba(0,0,0,.45)}}
.hook{{position:absolute;top:0;bottom:0;left:80px;right:80px;display:flex;align-items:center;justify-content:center;
text-align:center;font-size:112px;line-height:1.05;font-weight:900;text-shadow:0 8px 30px rgba(0,0,0,.6)}}
.cap{{position:absolute;bottom:120px;left:60px;right:60px;text-align:center}}
.cap span{{display:inline;background:#fff;color:#0b1220;font-size:50px;line-height:1.5;font-weight:700;padding:8px 18px;
border-radius:14px;box-decoration-break:clone;-webkit-box-decoration-break:clone}}
.tag{{position:absolute;top:300px;right:70px;background:#FFD54A;color:#0b1220;font-size:40px;font-weight:800;
padding:14px 26px;border-radius:40px;box-shadow:0 10px 30px rgba(0,0,0,.35);max-width:560px}}
.ring{{position:absolute;left:{PHONE[2] - 10}px;top:{PHONE[3] - 10}px;width:{PHONE[0] + 8}px;height:{PHONE[1] + 8}px;
border:6px solid {color};border-radius:40px}}
</style></head><body>{'' if hook else '<div class="ring"></div>'}
{f'<div class="hook">{e(top)}</div>' if hook else f'<div class="top">{e(top)}</div>'}
{f'<div class="tag">{e(tag)}</div>' if tag else ''}
{f'<div class="cap"><span>{e(caption)}</span></div>' if caption else ''}</body></html>'''


def shoot(src, png, transparent):
    subprocess.run([social.chrome(), '--headless=new', '--disable-gpu', '--hide-scrollbars', '--no-sandbox',
                    '--allow-file-access-from-files', f'--window-size={W},{H}', f'--screenshot={os.path.abspath(png)}',
                    *(['--default-background-color=00000000'] if transparent else []), 'file://' + os.path.abspath(src)],
                   check=True, capture_output=True, timeout=120)


def reel(cfg, post, clips, icon, out):
    """The day's video cut from real app footage: the headline over moving footage, then each checked line read aloud
    and captioned over the screen that shows it, then the app card. Text on screen is only the post's checked text and
    the app's own labels from the recording. Returns why there is no voice, like render(); raises on failure."""
    if not shutil.which('ffmpeg'):
        raise RuntimeError('ffmpeg is not installed on this runner')
    parts = scenes(cfg, post, None, icon)
    spoken = [say for _, _, say in parts[:-1]]
    plan = cuts(cfg, spoken[1:], clips)
    by_name = {m['case']: (mp4, m) for mp4, m in clips}
    setup = setup_steps(clips)
    work = out[:-4] + '-reel'
    os.makedirs(work, exist_ok=True)
    try:
        wav, mute = speak(cfg, ' ... '.join(s for s in spoken if s), post.get('lang', 'English'))
        secs = [s for _, s, _ in parts]
        if wav:
            voice = os.path.join(work, 'voice.wav')
            open(voice, 'wb').write(wav)
            with wave.open(voice) as w:
                total_voice = w.getnframes() / w.getframerate() + 0.25
            chars = sum(len(s) for s in spoken)
            secs = [max(1.6, total_voice * len(s) / chars) for s in spoken] + [secs[-1]]
        bg = os.path.join(work, 'bg.png')
        open(bg[:-4] + '.html', 'w').write(page(cfg, '', False).replace('<div class="app">' + html.escape(cfg['name']) + '</div>', ''))
        shoot(bg[:-4] + '.html', bg, False)
        segs = []
        for n, say in enumerate(spoken):
            name, start = plan[n - 1] if n else (plan[0][0], max(past_setup(by_name[plan[0][0]][1], setup), plan[0][1] - secs[0]))
            mp4, meta = by_name[name]
            tag = '' if n == 0 else next((lbl for t, kind, lbl in meta['timeline']
                                          if start <= t <= start + secs[n] and len(lbl) <= 40 and lbl not in setup), '')
            ov = os.path.join(work, f'ov{n}.png')
            open(ov[:-4] + '.html', 'w').write(overlay_page(cfg, post['headline'], '' if n == 0 else say, tag, n == 0))
            shoot(ov[:-4] + '.html', ov, True)
            seg = os.path.join(work, f'seg{n}.mp4')
            dim = ',eq=brightness=-0.28' if n == 0 else ''
            pw, ph, px, py = PHONE
            graph = (f'[1:v]scale={pw}:{ph}:force_original_aspect_ratio=decrease,pad={pw}:{ph}:(ow-iw)/2:(oh-ih)/2:black,'
                     f'setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={secs[n]:.2f}{dim}[clip];'
                     f'[0:v][clip]overlay={px}:{py}[bgc];[2:v]format=rgba,fade=t=in:st=0:d=0.3:alpha=1[ov];'
                     f"[bgc][ov]overlay=0:'max(0,40-t*200)':format=auto,format=yuv420p[v]")
            done = subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-loop', '1', '-framerate', str(FPS), '-i', bg,
                                   '-ss', f'{start:.2f}', '-i', mp4, '-loop', '1', '-framerate', str(FPS), '-i', ov,
                                   '-filter_complex', graph, '-map', '[v]', '-t', f'{secs[n]:.2f}', '-r', str(FPS),
                                   '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', seg], capture_output=True, text=True, timeout=300)
            if done.returncode:
                raise RuntimeError(f'ffmpeg could not cut scene {n}: {done.stderr.strip()[-300:]}')
            segs.append(seg)
        card = os.path.join(work, 'card.png')
        open(card[:-4] + '.html', 'w').write(page(cfg, parts[-1][0], True))
        shoot(card[:-4] + '.html', card, False)
        total = sum(secs)
        cmd = ['ffmpeg', '-y', '-loglevel', 'error']
        for seg in segs:
            cmd += ['-i', seg]
        cmd += ['-loop', '1', '-framerate', str(FPS), '-t', f'{secs[-1]:.2f}', '-i', card, '-f', 'lavfi', '-i', bed(cfg, total)]
        k = len(segs)
        chain = [f'[{k}:v]scale={W}:{H},format=yuv420p,setsar=1,fade=t=in:d=0.3[c]',
                 ''.join(f'[{i}:v]' for i in range(k)) + f'[c]concat=n={k + 1}:v=1:a=0[v]']
        fade = f'afade=t=in:d=0.4,afade=t=out:st={total - 1:.2f}:d=1'
        if wav:
            cmd += ['-i', voice]
            chain.append(f'[{k + 1}:a]volume=0.30,{fade}[m];[{k + 2}:a]adelay=150:all=1,volume=1.6[vo];'
                         f'[m][vo]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.89,aformat=channel_layouts=stereo[a]')
        else:
            chain.append(f'[{k + 1}:a]volume=0.8,{fade},aformat=channel_layouts=stereo[a]')
        cmd += ['-filter_complex', ';'.join(chain), '-map', '[v]', '-map', '[a]', '-t', f'{total:.2f}', '-r', str(FPS),
                '-c:v', 'libx264', '-preset', 'medium', '-crf', '21', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '128k',
                '-movflags', '+faststart', out]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if done.returncode or not os.path.exists(out):
            raise RuntimeError(f'ffmpeg could not join the reel: {done.stderr.strip()[-300:]}')
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return mute
