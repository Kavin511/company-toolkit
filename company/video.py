"""Video desk: turns the day's post into a short vertical video built from the same checked text and real store
screenshots, so nothing is shown or said in the video that the post did not already pass. The voice reads that
text; the music under it is generated here, so no track is licensed or borrowed."""
import base64, hashlib, html, json, os, shutil, subprocess, urllib.request, wave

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
