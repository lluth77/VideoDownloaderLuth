"""VideoDownloader: нарезка видео под TikTok (9:16) + скачивание по ссылке.
Нужно: pip install pywebview   и ffmpeg в PATH
Для субтитров: pip install faster-whisper   Для ссылок: pip install yt-dlp
Запуск: python app.py
"""
import os, sys, json, subprocess, threading, datetime, shutil, zipfile, importlib, base64, time, urllib.request, urllib.error, urllib.parse, hashlib, re, math
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

FROZEN = getattr(sys, 'frozen', False)
if FROZEN:  # в --windowed сборке stdout/stderr нет, а tqdm/huggingface в них пишут
    for _n in ('stdout', 'stderr'):
        if getattr(sys, _n) is None: setattr(sys, _n, open(os.devnull, 'w'))
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent

VERSION = '1.1.0'                          # увеличивай при каждом релизе
UPDATE_REPO = 'lluth77/VideoDownloaderLuth'    # публичный GitHub-репозиторий, где лежат релизы

import webview

NOWIN = 0x08000000 if os.name == 'nt' else 0
class Cancelled(Exception):
    pass


TMP = APP_DIR / '_tmp_clips'
VF = "crop=w='min(iw,ih*9/16)':h='min(ih,iw*16/9)',scale=1080:1920"


BIN = APP_DIR / 'ffmpeg_bin'
os.environ['PATH'] = str(BIN) + os.pathsep + os.environ['PATH']
FF_URLS = ['https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip',
           'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip',
           'https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-full_build.zip',
           'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip']


def fmt_t(x):
    x = int(x)
    return f'{x // 60}:{x % 60:02}' if x < 3600 else f'{x // 3600}:{x % 3600 // 60:02}:{x % 60:02}'


def fmt_sz(b):
    return f'{b / 1048576:.1f} МБ'


def have_ff():
    return bool(shutil.which('ffmpeg') and shutil.which('ffprobe'))


def find_local():
    """Ищет ffmpeg, который уже скачал winget."""
    try:
        for root in (Path(os.environ.get('TEMP', '')) / 'WinGet', Path(os.environ.get('LOCALAPPDATA', '')) / 'Microsoft' / 'WinGet'):
            if root.exists():
                ff, fp = next(root.rglob('ffmpeg.exe'), None), next(root.rglob('ffprobe.exe'), None)
                if ff and fp:
                    BIN.mkdir(exist_ok=True); shutil.copy(ff, BIN); shutil.copy(fp, BIN)
                    return True
    except Exception:
        pass
    return False


def fetch(url, dest, cb=None):
    """Качает с докачкой. cb(скачано, всего, байт/с, попытка); скачано=-1 значит обрыв."""
    err = None
    for n in range(30):
        try:
            have = dest.stat().st_size if dest.exists() else 0
            h = {'User-Agent': 'Mozilla/5.0'}
            if have: h['Range'] = f'bytes={have}-'
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=20) as r:
                if have and r.status != 206: have = 0
                total = have + int(r.headers.get('Content-Length') or 0)
                t0, b0 = time.time(), have
                with open(dest, 'ab' if have else 'wb') as o:
                    while True:
                        b = r.read(256 * 1024)
                        if not b: break
                        o.write(b); have += len(b)
                        dt = time.time() - t0
                        if cb and total and dt > 0.5: cb(have, total, (have - b0) / dt, n)
            if total and have < total: raise IOError('соединение закрыто раньше времени')
            return
        except Cancelled:
            raise
        except urllib.error.HTTPError as e:
            if e.code == 416: return
            if e.code < 500 and e.code not in (408, 429): raise
            err = e
        except Exception as e:
            err = e
        if cb: cb(-1, 0, 0, n + 1)
        time.sleep(2)
    raise err


def ensure_ffmpeg(cb=None):
    """Если ffmpeg нет, находит или скачивает его один раз в папку ffmpeg_bin рядом с app.py."""
    if have_ff() or (os.name == 'nt' and find_local() and have_ff()): return
    if os.name != 'nt': raise FileNotFoundError('ffmpeg')
    BIN.mkdir(exist_ok=True); err = None
    for i, url in enumerate(FF_URLS):
        zp = BIN / f'ff{i}.zip'
        try:
            fetch(url, zp, cb)
            with zipfile.ZipFile(zp) as z:
                for n in z.namelist():
                    base = n.rsplit('/', 1)[-1]
                    if base in ('ffmpeg.exe', 'ffprobe.exe'):
                        (BIN / base).write_bytes(z.read(n))
            zp.unlink(missing_ok=True)
            if have_ff(): return
        except Cancelled:
            raise
        except zipfile.BadZipFile as e:
            zp.unlink(missing_ok=True); err = e
        except Exception as e:
            err = e
    raise RuntimeError(f'Не удалось скачать ffmpeg: {err}. Можно положить ffmpeg.exe и ffprobe.exe в папку ffmpeg_bin вручную')


YTDLP_EXE = APP_DIR / 'yt-dlp.exe'
YTDLP_URL = 'https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe'


def ytdlp_cmd():
    """Из исходников: python -m yt_dlp. Из exe: отдельный yt-dlp.exe рядом (качается один раз, обновляется сам)."""
    if not FROZEN: return [sys.executable, '-m', 'yt_dlp']
    if not YTDLP_EXE.exists():
        part = YTDLP_EXE.with_suffix('.part')
        part.unlink(missing_ok=True)
        fetch(YTDLP_URL, part)
        part.replace(YTDLP_EXE)
    return [str(YTDLP_EXE)]


def _ver(v):
    return tuple(int(x) for x in re.findall(r'\d+', v)[:4])


def check_update():
    """Словарь {tag, url, notes, size, sha256}, если на GitHub есть версия новее, иначе None. Ошибки сети пробрасываются."""
    if '/' not in UPDATE_REPO or UPDATE_REPO.startswith('ВАШ'): return None
    req = urllib.request.Request(f'https://api.github.com/repos/{UPDATE_REPO}/releases/latest', headers={'User-Agent': 'VideoDownloader'})
    with urllib.request.urlopen(req, timeout=10) as r: d = json.load(r)
    tag = d.get('tag_name', '')
    if not tag or _ver(tag) <= _ver(VERSION): return None
    for a in d.get('assets', []):
        if a['name'].lower().endswith('.exe'):
            dg = str(a.get('digest') or '')
            return {'tag': tag, 'url': a['browser_download_url'], 'notes': (d.get('body') or '').strip()[:1500],
                    'size': int(a.get('size') or 0), 'sha256': dg[7:].lower() if dg.startswith('sha256:') else ''}
    return None


def apply_update(info, cb=None):
    """Качает новый exe рядом, проверяет размер и SHA-256, затем маленький bat ждёт выхода программы, подменяет exe и запускает его."""
    exe = Path(sys.executable).resolve()
    new = exe.with_suffix('.new')
    new.unlink(missing_ok=True)
    fetch(info['url'], new, cb)
    size = new.stat().st_size

    def bad(msg):
        new.unlink(missing_ok=True)
        raise RuntimeError(msg + ', обновление отменено, текущая версия не тронута')
    if info.get('size') and size != info['size']: bad('размер скачанного файла не совпал с ожидаемым')
    if info.get('sha256'):
        h = hashlib.sha256()
        with open(new, 'rb') as fh:
            for ch in iter(lambda: fh.read(1 << 20), b''): h.update(ch)
        if h.hexdigest() != info['sha256']: bad('контрольная сумма не совпала (файл повреждён)')
    else:
        with open(new, 'rb') as fh: head = fh.read(2)
        if size < 5_000_000 or head != b'MZ': bad('скачанный файл не похож на программу')
    bat = APP_DIR / '_update.bat'
    bat.write_text(f'''@echo off
chcp 65001 >nul
set n=0
:w
set /a n+=1
if %n% gtr 60 exit
ping -n 2 127.0.0.1 >nul
move /y "{new}" "{exe}" >nul 2>&1
if errorlevel 1 goto w
start "" "{exe}"
del "%~f0"
''', encoding='utf-8')
    env = {**os.environ, 'PYINSTALLER_RESET_ENVIRONMENT': '1'}  # новый exe не должен реюзать старую распаковку
    subprocess.Popen(['cmd', '/c', str(bat)], creationflags=NOWIN, close_fds=True, env=env)


def thumb(p, t=1):
    try:
        r = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(t), '-i', p, '-frames:v', '1', '-vf', 'scale=-2:240',
                            '-f', 'image2pipe', '-vcodec', 'mjpeg', '-'], capture_output=True, creationflags=NOWIN, timeout=30)
        return 'data:image/jpeg;base64,' + base64.b64encode(r.stdout).decode() if r.stdout else ''
    except Exception:
        return ''


def sh(cmd, cwd=None, env=None):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding='utf-8', errors='replace', creationflags=NOWIN)


def openp(p):
    if os.name == 'nt': os.startfile(p)
    elif sys.platform == 'darwin': subprocess.Popen(['open', p])
    else: subprocess.Popen(['xdg-open', p])


def duration(f):
    return float(sh(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', f]).stdout.strip())


def silences(f):
    r = sh(['ffmpeg', '-i', f, '-af', 'silencedetect=n=-30dB:d=0.4', '-f', 'null', '-'])
    out = []
    for line in r.stderr.splitlines():
        if 'silence_start:' in line:
            out.append(float(line.split('silence_start:')[1].split()[0]))
    return out


def auto_segments(sil, d, L):
    cuts, t = [0.0], 0.0
    while d - t > L * 1.3:
        near = [x for x in sil if abs(x - (t + L)) <= 4 and x > t + L * 0.5]
        t = min(near, key=lambda x: abs(x - (t + L))) if near else t + L
        cuts.append(t)
    cuts.append(d)
    return list(zip(cuts, cuts[1:]))


def ts(x):
    parts = x.strip().split(':')
    if not 1 <= len(parts) <= 3 or any(not re.fullmatch(r'\d+(?:\.\d+)?', v.strip()) for v in parts):
        raise ValueError(f'Некорректный тайминг: {x.strip()}')
    values = [float(v) for v in parts]
    if any(v >= 60 for v in values[1:]):
        raise ValueError(f'Минуты и секунды должны быть меньше 60: {x.strip()}')
    return sum(v * (60 ** (len(values) - i - 1)) for i, v in enumerate(values))


def manual_segments(text):
    segs = []
    parts = [x.strip() for x in text.replace('\n', ',').split(',') if x.strip()]
    if not parts:
        raise ValueError('Укажи хотя бы один отрезок, например 0:30-1:10')
    for part in parts:
        if '-' not in part:
            raise ValueError(f'Нет разделителя «-» в отрезке: {part}')
        a, b = part.split('-', 1)
        start, end = ts(a), ts(b)
        if end <= start:
            raise ValueError(f'Конец отрезка должен быть позже начала: {part}')
        segs.append((start, end))
    return segs


TR_LANGS = {'ru', 'en', 'es', 'de', 'fr', 'uk', 'pt', 'it', 'pl', 'tr', 'zh-CN', 'ja', 'ko', 'ar', 'hi'}


def translate_one(text, lang):
    """Перевод одной строки через бесплатный веб-переводчик (нужен интернет). Язык оригинала определяется сам."""
    url = 'https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&dt=t&tl=' + urllib.parse.quote(lang) + '&q=' + urllib.parse.quote(text)
    err = None
    for k in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'}), timeout=15) as r:
                d = json.loads(r.read().decode('utf-8'))
            return ''.join(x[0] for x in d[0] if x and x[0]).strip() or text
        except Exception as e:
            err = e; time.sleep(1 + k)
    raise err


def translate_subs(items, words, lang, cb=None):
    """Переводит реплики. Для субтитров по словам распределяет переведённые слова по времени исходной реплики."""
    texts = [t for _, _, t in items]
    out, done = [''] * len(texts), [0]

    def job(i):
        if texts[i].strip(): out[i] = translate_one(texts[i], lang)
        done[0] += 1
        if cb: cb(done[0] / max(1, len(texts)))
    try:
        with ThreadPoolExecutor(6) as ex: list(ex.map(job, range(len(texts))))
    except Cancelled:
        raise
    except Exception as e:
        raise RuntimeError(f'Не удалось перевести субтитры: {e}. Проверь интернет или отключи перевод')
    new_items = [(a, b, t) for (a, b, _), t in zip(items, out)]
    new_words, wi = [], 0
    if words:
        for (a, b, _), t in zip(items, out):
            ws = []
            while wi < len(words) and words[wi][0] < b + 0.05:
                ws.append(words[wi]); wi += 1
            toks = t.split()
            if not toks: continue
            t0, t1 = (ws[0][0], ws[-1][1]) if ws else (a, b)
            tot, cur = sum(len(x) + 1 for x in toks), t0
            for x in toks:
                d = (t1 - t0) * (len(x) + 1) / tot
                new_words.append((cur, cur + d, x)); cur += d
    return new_items, new_words


def transcribe(f, cb=None, words=False):
    from faster_whisper import WhisperModel
    m = WhisperModel('small', compute_type='int8')
    segs, info = m.transcribe(f, vad_filter=True, word_timestamps=words)
    out, ws = [], []
    for x in segs:
        out.append((x.start, x.end, x.text.strip()))
        ws.extend((w.start, w.end, w.word.strip()) for w in (x.words or []))
        if cb and info.duration: cb(min(x.end / info.duration, 1))
    return out, ws


def fmt(x):
    return f"{int(x // 3600):02}:{int(x % 3600 // 60):02}:{int(x % 60):02},{int(x % 1 * 1000):03}"


def keep_ranges(iv, a, b, pad=0.12, min_keep=0.35):
    """Участки клипа [a,b] без пауз (секунды от начала клипа). По краям речи остаётся pad секунд тишины."""
    t, out = a, []
    for x, y in iv:
        if y <= a or x >= b or y - x < 2 * pad + 0.25: continue
        cx, cy = max(x + pad, a), min(y - pad, b)
        if cx > t: out.append((t - a, cx - a))
        t = max(t, cy)
    if t < b: out.append((t - a, b - a))
    out = [(p, q) for p, q in out if q - p >= min_keep]
    return out if 0 < len(out) <= 150 else None


def remap(t, ranges):
    """Время внутри клипа -> время после вырезания пауз."""
    if not ranges: return t
    off = 0.0
    for p, q in ranges:
        if t < p: return off
        if t <= q: return off + t - p
        off += q - p
    return off


def sel_expr(ranges):
    return '+'.join(f'between(t,{p:.3f},{q:.3f})' for p, q in ranges)


def write_srt(items, a, b, path, ranges=None):
    rows = []
    for s_, e_, t in items:
        if e_ > a and s_ < b:
            rs, re_ = remap(max(s_, a) - a, ranges), remap(min(e_, b) - a, ranges)
            if re_ - rs > 0.05: rows.append((rs, re_, t))
    Path(path).write_text('\n'.join(f"{i}\n{fmt(s_)} --> {fmt(e_)}\n{t}\n" for i, (s_, e_, t) in enumerate(rows, 1)), encoding='utf-8')
    return bool(rows)


FONTS = ('Impact', 'Arial Black', 'Segoe UI Black', 'Bahnschrift')
COLORS = {'Жёлтый': (255, 214, 0), 'Зелёный': (60, 235, 110), 'Красный': (255, 70, 70), 'Голубой': (70, 200, 255), 'Белый': (255, 255, 255)}
POS = {'Снизу': (2, 330), 'По центру': (5, 0), 'Сверху': (8, 260)}


def ass_t(x):
    x = max(0.0, x)
    return f'{int(x // 3600)}:{int(x % 3600 // 60):02}:{x % 60:05.2f}'


def write_ass(words, a, b, path, st, ranges=None):
    """Субтитры по 1-3 слова, текущее слово подсвечено цветом (как в TikTok)."""
    font = st.get('font') if st.get('font') in FONTS else 'Impact'
    r, g, bl = COLORS.get(st.get('color'), COLORS['Жёлтый'])
    al, mv = POS.get(st.get('pos'), POS['Снизу'])
    hi = f'&H{bl:02X}{g:02X}{r:02X}&'
    ws = [(remap(max(s_, a) - a, ranges), remap(min(e_, b) - a, ranges), t.strip().upper())
          for s_, e_, t in words if e_ > a and s_ < b and t.strip()]
    chunks, cur = [], []
    for w in ws:
        if cur and (len(cur) >= 3 or sum(len(x[2]) for x in cur) + len(w[2]) > 16 or w[0] - cur[-1][1] > 0.6):
            chunks.append(cur); cur = []
        cur.append(w)
    if cur: chunks.append(cur)
    head = ('[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n\n[V4+ Styles]\n'
            'Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,'
            'ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n'
            f'Style: D,{font},96,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,7,2,{al},60,60,{mv},1\n\n'
            '[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n')
    ev = []
    for ch in chunks:
        for k, w in enumerate(ch):
            end = ch[k + 1][0] if k + 1 < len(ch) else w[1]
            if end - w[0] < 0.05: continue
            txt = ' '.join((f'{{\\c{hi}}}{x[2]}{{\\c&HFFFFFF&}}' if j == k else x[2]) for j, x in enumerate(ch))
            ev.append(f'Dialogue: 0,{ass_t(w[0])},{ass_t(end)},D,,0,0,0,,{txt}')
    Path(path).write_text(head + '\n'.join(ev) + '\n', encoding='utf-8')
    return bool(ev)


RECENT = APP_DIR / 'recent.json'
ENC = []
CPU_ENC = ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20']


def encoder():
    """Пробует видеокарту (NVENC / QSV / AMF), иначе процессор. Результат запоминается."""
    if not ENC:
        ENC[:] = CPU_ENC
        for name, args in (('h264_nvenc', ['-preset', 'p4', '-cq', '22', '-b:v', '0']), ('h264_qsv', ['-global_quality', '22']),
                           ('h264_amf', ['-quality', 'balanced', '-rc', 'cqp', '-qp_i', '22', '-qp_p', '22'])):
            if sh(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=black:s=256x256:d=0.2', '-c:v', name, *args, '-f', 'null', '-']).returncode == 0:
                ENC[:] = ['-c:v', name, *args]
                break
    return list(ENC)


def build_filter(blur, srt=None, ranges=None):
    """Кроп по центру или «размытый фон»: целый кадр по центру поверх размытой копии."""
    pre = f"select='{sel_expr(ranges)}',setpts=N/FRAME_RATE/TB," if ranges else ''
    if blur:
        g = pre + ("split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=25:5[bg];"
             "[b]scale=1080:1920:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2")
    else:
        g = pre + VF
    if srt: g += f",subtitles={srt}" + ('' if srt.endswith('.ass') else ":force_style='Alignment=2,FontSize=16,Bold=1,Outline=2,MarginV=110'")
    return g


def best_segments(loud, d, L, n):
    """Берёт n непересекающихся окон по L секунд с самым громким и насыщенным звуком (громкость по секундам в dB)."""
    L = max(1, min(L, int(d)))
    if len(loud) < L: return [(0.0, float(d))]
    pre = [0.0]
    for x in loud: pre.append(pre[-1] + 10 ** (max(x, -60) / 10))
    chosen = []
    for _, i in sorted(((pre[i + L] - pre[i], i) for i in range(len(loud) - L + 1)), reverse=True):
        if all(i + L <= j or j + L <= i for j in chosen): chosen.append(i)
        if len(chosen) >= n: break
    return [(float(i), float(min(i + L, d))) for i in sorted(chosen)]


SETTINGS = APP_DIR / 'settings.json'


class Api:
    def __init__(s):
        s._w = None; s._f = None; s._mx = False; s._last = 0
        s._cancel_event = threading.Event(); s._proc = None; s._proc_lock = threading.RLock()
        s._task_lock = threading.Lock(); s._clips = []; s._stem = ''; s._active_task = None
        defaults = {'out': str(Path.home() / 'Downloads'), 'beep': False, 'openf': True, 'quality': '1080p', 'format': 'MP4', 'presets': {}, 'autoupd': True}
        try:
            saved = json.loads(SETTINGS.read_text(encoding='utf-8'))
            if isinstance(saved, dict): defaults.update(saved)
        except Exception: pass
        s._out = defaults['out'] if Path(defaults['out']).exists() else str(Path.home() / 'Downloads')
        s._beep = bool(defaults['beep']); s._openf = bool(defaults['openf'])
        s._quality = defaults['quality'] if defaults['quality'] in ('480p','720p','1080p','2160p') else '1080p'
        s._autoupd = bool(defaults.get('autoupd', True))
        s._presets = defaults['presets'] if isinstance(defaults.get('presets'), dict) else {}
        s._format = defaults['format'] if defaults['format'] in ('MP4','MKV','WEBM','MP3') else 'MP4'
        try:
            data = json.loads(RECENT.read_text(encoding='utf-8'))
            s._recent = data if isinstance(data, list) else []
        except Exception: s._recent = []

    def _save_settings(s):
        data = {'out': s._out, 'beep': s._beep, 'openf': s._openf, 'quality': s._quality, 'format': s._format, 'presets': s._presets, 'autoupd': s._autoupd}
        try: SETTINGS.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        except OSError: pass

    def _begin_task(s, name):
        if not s._task_lock.acquire(blocking=False):
            s.js('ui.busy()')
            return False
        s._cancel_event.clear(); s._active_task = name
        return True

    def _end_task(s):
        with s._proc_lock: s._proc = None
        s._active_task = None
        if s._task_lock.locked(): s._task_lock.release()

    def js(s, code):
        try: s._w.evaluate_js(code)
        except Exception: pass

    def _pg(s, p, text, force=False, fn='progress'):
        if not force and time.time() - s._last < 0.25: return
        s._last = time.time()
        s.js(f'ui.{fn}({p:.1f},{json.dumps(text)})')

    def _ffcb(s, fn):
        def cb(got, total, sp, n):
            s._chk()
            if got < 0: return s._pg(0, f'Соединение прервалось, докачиваю… (попытка {n})', True, fn)
            left = (total - got) / sp if sp else 0
            s._pg(got * 100 / total, f'Скачиваю ffmpeg (один раз): {fmt_sz(got)} из {fmt_sz(total)} • {fmt_sz(sp)}/с • осталось {fmt_t(left)}', False, fn)
        return cb

    def _item(s, name, meta, d, first):
        it = {'name': name, 'meta': meta, 'dir': d, 'first': first, 'ts': time.time(), 'thumb': thumb(first)}
        s._recent.insert(0, it); del s._recent[30:]
        try: RECENT.write_text(json.dumps(s._recent, ensure_ascii=False), encoding='utf-8')
        except Exception: pass
        return it

    def state(s):
        if not getattr(s, '_upd_started', False):
            s._upd_started = True
            threading.Thread(target=s._upd_check, daemon=True).start()
        return {'out': s._out, 'recent': s._recent, 'beep': s._beep, 'openf': s._openf, 'quality': s._quality, 'format': s._format, 'presets': s._presets, 'ver': VERSION, 'autoupd': s._autoupd}

    def _upd_check(s):
        time.sleep(6)  # пусть доиграет заставка
        if FROZEN and s._autoupd: s._upd_query(False)

    def _upd_query(s, manual):
        try: u = check_update()
        except Exception as e:
            if manual: s.js('ui.updst(%s)' % json.dumps(f'Не удалось проверить: {e}'))
            return
        if u:
            s._upd = u
            s.js('ui.updask(%s,%s,%s)' % (json.dumps(u['tag']), json.dumps(VERSION), json.dumps(u['notes'])))
        elif manual:
            s.js('ui.updst(%s)' % json.dumps(f'У вас последняя версия ({VERSION})'))

    def check_updates_now(s):
        threading.Thread(target=s._upd_query, args=(True,), daemon=True).start()

    def set_autoupd(s, v):
        s._autoupd = bool(v); s._save_settings()

    def do_update(s):
        u = getattr(s, '_upd', None)
        if not u: return
        if not FROZEN: return s.js('ui.updfail("Обновление работает только в собранном exe")')
        if s._active_task: return s.js('ui.updfail("Сейчас идёт загрузка или нарезка. Дождитесь завершения или отмените её, потом обновитесь.")')
        threading.Thread(target=s._upd_run, args=(u,), daemon=True).start()

    def _upd_run(s, u):
        last = [0.0]

        def st(t, force=False):
            if force or time.time() - last[0] > 0.3:
                last[0] = time.time(); s.js('ui.updprog(%s)' % json.dumps(t))
        try:
            st('Скачиваю обновление…', True)
            apply_update(u, lambda h, t, sp, n: st(f'Скачиваю обновление: {h * 100 // t}% ({fmt_sz(h)} из {fmt_sz(t)})' if h >= 0 else 'Обрыв связи, продолжаю…'))
            st('Перезапускаю…', True); time.sleep(0.5)
            os._exit(0)
        except Exception as e:
            s.js('ui.updfail(%s)' % json.dumps(f'Не удалось обновить: {e}'))

    def save_preset(s, name, opts):
        name = str(name or '').strip()[:30]
        keys = ('mode', 'len', 'count', 'subs', 'blur', 'norm', 'jump', 'sub_style', 'color', 'pos', 'font', 'tr')
        if not name or not isinstance(opts, dict): return
        s._presets[name] = {k: opts[k] for k in keys if isinstance(opts.get(k), (str, int, float, bool))}
        s._save_settings()

    def delete_preset(s, name):
        if s._presets.pop(name, None) is not None: s._save_settings()

    def clipboard(s):
        """Текст из буфера обмена (только Windows)."""
        try:
            import ctypes
            u, k = ctypes.windll.user32, ctypes.windll.kernel32
            u.GetClipboardData.restype = ctypes.c_void_p; k.GlobalLock.restype = ctypes.c_void_p; k.GlobalLock.argtypes = [ctypes.c_void_p]; k.GlobalUnlock.argtypes = [ctypes.c_void_p]
            if not u.OpenClipboard(0): return ''
            try:
                h = u.GetClipboardData(13)
                if not h: return ''
                ptr = k.GlobalLock(h)
                try: return (ctypes.wstring_at(ptr) or '').strip()[:5000]
                finally: k.GlobalUnlock(h)
            finally: u.CloseClipboard()
        except Exception: return ''

    def remove(s, i):
        if 0 <= i < len(s._recent):
            del s._recent[i]
            try: RECENT.write_text(json.dumps(s._recent, ensure_ascii=False), encoding='utf-8')
            except Exception: pass

    def win(s, a):
        if a == 'min': s._w.minimize()
        elif a == 'max':
            s._w.restore() if s._mx else s._w.maximize(); s._mx = not s._mx
        else: s._w.destroy()

    def pick_file(s):
        dlg = webview.FileDialog.OPEN if hasattr(webview, 'FileDialog') else webview.OPEN_DIALOG
        r = s._w.create_file_dialog(dlg, file_types=('Видео (*.mp4;*.mov;*.avi;*.mkv;*.webm)',))
        if r: s._f = r[0]; return os.path.basename(r[0])

    def pick_dir(s):
        dlg = webview.FileDialog.FOLDER if hasattr(webview, 'FileDialog') else webview.FOLDER_DIALOG
        r = s._w.create_file_dialog(dlg)
        if r: s._out = r[0]; s._save_settings(); return r[0]

    def set_opts(s, beep, openf, quality=None, fmt=None):
        s._beep, s._openf = bool(beep), bool(openf)
        if quality in ('480p','720p','1080p','2160p'): s._quality = quality
        if fmt in ('MP4','MKV','WEBM','MP3'): s._format = fmt
        s._save_settings()

    def open(s, p):
        if p and Path(p).exists(): openp(p)
        else: s.js('ui.err("Файл или папка уже не существуют")')

    def cancel(s):
        s._cancel_event.set()
        with s._proc_lock:
            proc = s._proc
        try:
            if proc and proc.poll() is None:
                proc.terminate()
                try: proc.wait(timeout=3)
                except subprocess.TimeoutExpired: proc.kill()
        except Exception: pass

    def _chk(s):
        if s._cancel_event.is_set(): raise Cancelled()

    def _run(s, cmd, **kw):
        s._chk()
        proc = subprocess.Popen(cmd, creationflags=NOWIN, **kw)
        with s._proc_lock: s._proc = proc
        return proc

    def download(s, url, q, f, r1='', r2=''):
        urls = list(dict.fromkeys(re.findall(r'https?://[^\s<>"\']+', url or '', re.I)))
        if not urls: return s.js('ui.dlerr("Вставь корректную ссылку, начинающуюся с http:// или https://")')
        if len(urls) > 50: return s.js('ui.dlerr("Слишком много ссылок за раз: максимум 50")')
        if q not in ('480p','720p','1080p','2160p') or f not in ('MP4','MKV','WEBM','MP3'): return s.js('ui.dlerr("Выбраны неизвестные формат или качество")')
        rng = None
        if (r1 or r2):
            try: ok = ts(r2) > ts(r1)
            except ValueError: ok = False
            if not ok: return s.js('ui.dlerr("Отрезок: укажи начало и конец (например 1:30 и 2:10), конец позже начала")')
            rng = (r1.strip(), r2.strip())
        if not s._begin_task('download'): return
        threading.Thread(target=s._download, args=(urls, q, f, rng), daemon=True).start()

    def _download(s, urls, q, f, rng=None):
        """Качает ссылки по очереди. Ошибка одной ссылки не останавливает остальные."""
        n, ok, have, bad, last, errs = len(urls), 0, 0, 0, None, []
        try:
            for i, url in enumerate(urls, 1):
                s._chk()
                try: kind, val = s._dl_one(url, q, f, rng, f'[{i}/{n}] ' if n > 1 else '')
                except Cancelled: raise
                except Exception as e:
                    if n == 1: raise
                    bad += 1; errs.append(f'{i}) {str(e)[:120]}'); continue
                if kind == 'have':
                    have += 1; last = val
                    if n == 1: return s.js(f'ui.have({json.dumps(os.path.basename(val))})')
                else:
                    ok += 1; last = val['first']
                    s.js(f'ui.dl({json.dumps(val)})' if n == 1 else f'ui.dlq_item({json.dumps(val)})')
            if ok: s._finish()
            if n > 1:
                msg = f'Готово: скачано {ok} из {n}' + (f', уже было {have}' if have else '') + (f', с ошибкой {bad}: ' + ' | '.join(errs) if bad else '')
                s.js(f'ui.dlq_done({json.dumps(msg)}, {json.dumps(os.path.basename(last) if last else "")}, {1 if bad else 0})')
        except Cancelled:
            s.js('ui.cancelled()')
        except Exception as e:
            s.js(f'ui.dlerr({json.dumps(str(e))})')
        finally:
            s._end_task()

    def _dl_one(s, url, q, f, rng, pre=''):
        """Одна ссылка. Возвращает ('have', путь) если уже скачано или ('ok', запись для списка). Ошибки пробрасывает."""
        def pg(p, t, force=False): s._pg(p, pre + t, force, 'dlp')
        ensure_ffmpeg(s._ffcb('dlp'))
        env = {**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1'}
        tag = f' [{rng[0].replace(":", ".")}-{rng[1].replace(":", ".")}]' if rng else ''
        fa = ['-f', 'ba/b', '-x', '--audio-format', 'mp3', '--audio-quality', '0'] if f == 'MP3' else \
            ['-f', f"bv*[height<={q.rstrip('p')}]+ba/b", '--merge-output-format', f.lower()]
        if FROZEN and not YTDLP_EXE.exists(): pg(0, 'Загружаю yt-dlp, один раз…', True)
        base = [*ytdlp_cmd(), *fa,
                '-o', os.path.join(s._out, f'%(title).80s{tag}.%(ext)s'), '--no-playlist']
        if rng: base += ['--download-sections', f'*{rng[0]}-{rng[1]}', '--force-keyframes-at-cuts']
        pg(0, 'Проверяю, не скачано ли уже…', True)
        names = sh(base + ['--print', 'filename', url], env=env).stdout.strip().splitlines()
        s._chk()
        name = (os.path.splitext(names[-1])[0] + '.mp3') if names and f == 'MP3' else (names[-1] if names else '')
        if name and os.path.isfile(name):
            s._f = name
            return 'have', name
        for attempt in (0, 1):
            p = s._run(base + ['--newline', '--progress-template', 'download:DL|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s',
                               '--print', 'after_move:filepath', '--no-simulate', url],
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace', env=env)
            path, tail = None, []
            for line in p.stdout:
                line = line.strip()
                if line.startswith('DL|'):
                    try:
                        _, pc, sp, eta = [x.strip() for x in line.split('|')[:4]]
                        pg(float(pc.rstrip('%')), f'Скачиваю: {pc} • {sp} • осталось {eta}')
                    except ValueError: pass
                elif line:
                    tail.append(line)
                    if os.path.isfile(line): path = line
            p.wait(); s._chk()
            if p.returncode == 0 and path: break
            if attempt == 0 and not getattr(s, '_updated', False):
                s._updated = True
                pg(0, 'Обновляю yt-dlp и пробую ещё раз…', True)
                sh([str(YTDLP_EXE), '-U'] if FROZEN else [sys.executable, '-m', 'pip', 'install', '-U', 'yt-dlp', '--default-timeout=100'])
                continue
            raise RuntimeError(tail[-1] if tail else 'ошибка yt-dlp')
        s._f = path
        return 'ok', s._item(os.path.basename(path), f'{os.path.getsize(path) / 1048576:.1f} МБ • {q if f != "MP3" else "MP3"}', os.path.dirname(path), path)

    def cut(s, o):
        if not s._f or not Path(s._f).is_file(): return s.js('ui.err("Сначала выберите существующий видеофайл")')
        if not s._begin_task('cut'): return
        threading.Thread(target=s._cut, args=(o,), daemon=True).start()

    def _finish(s):
        if s._beep:
            try:
                import winsound; winsound.MessageBeep()
            except Exception: print('\a')

    def _analyze(s, f, d):
        """Один проход по звуку: паузы в речи и громкость по секундам (для «Лучших моментов»)."""
        s._pg(2, 'Анализирую звук…', True)
        af = ('silencedetect=n=-30dB:d=0.4,aresample=8000,asetnsamples=n=8000:p=0,astats=metadata=1:reset=1,'
              'ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=loud.txt')
        (TMP / 'loud.txt').unlink(missing_ok=True)
        p = s._run(['ffmpeg', '-hide_banner', '-nostats', '-progress', 'pipe:1', '-vn', '-i', f, '-af', af, '-f', 'null', '-'],
                   cwd=str(TMP), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
        sil, iv, t0 = [], [], time.time()
        for line in p.stdout:
            if 'silence_start:' in line:
                try: sil.append(float(line.split('silence_start:')[1].split()[0]))
                except ValueError: pass
            elif 'silence_end:' in line:
                try:
                    e_ = float(line.split('silence_end:')[1].split()[0]); iv.append((e_ - float(line.split('silence_duration:')[1].split()[0]), e_))
                except (ValueError, IndexError): pass
            elif line.startswith(('out_time_us=', 'out_time_ms=')):
                try: cur = int(line.split('=')[1]) / 1e6
                except ValueError: continue
                fr = min(cur / d, 1) if d else 0
                eta = (time.time() - t0) * (1 - fr) / fr if fr > 0.02 else 0
                s._pg(2 + 8 * fr, f'Анализирую звук: {int(fr * 100)}%' + (f' • осталось {fmt_t(eta)}' if eta else ''))
        p.wait(); s._chk()
        loud = []
        try:
            for line in (TMP / 'loud.txt').read_text(encoding='utf-8', errors='replace').splitlines():
                if 'RMS_level=' in line:
                    try: v = float(line.split('=')[1])
                    except ValueError: v = -90.0
                    loud.append(-90.0 if v != v else v)
        except OSError: pass
        return sil, loud, iv

    def _cut(s, o):
        try:
            f = s._f
            ensure_ffmpeg(s._ffcb('progress'))
            d = duration(f)
            if not math.isfinite(d) or d <= 0: raise RuntimeError('Не удалось определить длительность видео')
            shutil.rmtree(TMP, ignore_errors=True); TMP.mkdir(exist_ok=True)
            iv, jump = None, bool(o.get('jump'))
            style = o.get('sub_style') if o.get('sub_style') in ('classic', 'word') else 'classic'
            if o.get('mode') in ('auto', 'best'):
                clip_len = int(o.get('len', 30))
                if clip_len not in (15, 30, 60, 90): raise ValueError('Выбери длину клипа 15, 30, 60 или 90 секунд')
                sil, loud, iv = s._analyze(f, d)
                if o['mode'] == 'auto': segs = auto_segments(sil, d, clip_len)
                else:
                    cnt = int(o.get('count', 5))
                    if not 1 <= cnt <= 50: raise ValueError('Количество клипов: от 1 до 50')
                    segs = best_segments(loud, d, clip_len, cnt)
            elif o.get('mode') == 'manual':
                segs = manual_segments(o.get('manual', ''))
            else: raise ValueError('Неизвестный режим нарезки')
            checked = []
            for a, b in segs:
                if a < 0 or b <= a or a >= d: raise ValueError(f'Некорректный диапазон: {fmt_t(max(0,a))}-{fmt_t(max(0,b))}')
                b = min(b, d)
                if b-a < 0.5: raise ValueError('Слишком короткий отрезок: минимум 0,5 секунды')
                checked.append((a,b))
            segs = checked
            if not segs: raise ValueError('Нет подходящих отрезков')
            if jump and iv is None: iv = s._analyze(f, d)[2]
            items, words, base = None, [], 10
            if o['subs']:
                try:
                    import faster_whisper
                except ImportError:
                    if FROZEN: raise RuntimeError('Компонент субтитров не вошёл в сборку exe')
                    s._pg(10, 'Устанавливаю компонент для субтитров, один раз…', True)
                    r = sh([sys.executable, '-m', 'pip', 'install', 'faster-whisper', '--default-timeout=100'])
                    if r.returncode: raise RuntimeError('Не удалось установить faster-whisper (сеть). Попробуйте позже или через VPN')
                    importlib.invalidate_caches()
                s._pg(10, 'Загружаю модель распознавания речи (один раз)…', True)
                t0 = time.time()

                def tcb(fr):
                    s._chk()
                    eta = (time.time() - t0) * (1 - fr) / fr if fr > 0.02 else 0
                    s._pg(10 + 30 * fr, f'Распознаю речь: {int(fr * 100)}%' + (f' • осталось {fmt_t(eta)}' if eta else ''))
                items, words = transcribe(f, tcb, style == 'word'); base = 40
                tl = str(o.get('tr') or '')
                if tl in TR_LANGS and items:
                    s._pg(40, 'Перевожу субтитры…', True)

                    def trcb(fr):
                        s._chk(); s._pg(40, f'Перевожу субтитры: {int(fr * 100)}%')
                    items, words = translate_subs(items, words, tl, trcb)
            blur, norm = bool(o.get('blur')), bool(o.get('norm'))
            n, tot, done, t0 = len(segs), sum(b - a for a, b in segs), 0.0, time.time()
            for i, (a, b) in enumerate(segs, 1):
                s._chk()
                ranges = keep_ranges(iv, a, b) if jump and iv else None
                sub = None
                if items:
                    if style == 'word': sub = f'clip_{i:02}.ass' if write_ass(words, a, b, TMP / f'clip_{i:02}.ass', o, ranges) else None
                    else: sub = f'clip_{i:02}.srt' if write_srt(items, a, b, TMP / f'clip_{i:02}.srt', ranges) else None
                g = build_filter(blur, sub, ranges)
                af = ','.join(x for x in ((f"aselect='{sel_expr(ranges)}',asetpts=N/SR/TB" if ranges else ''), ('loudnorm=I=-14:TP=-1.5:LRA=11' if norm else '')) if x)
                for attempt in (0, 1):
                    cmd = ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-progress', 'pipe:1', '-nostats', '-ss', str(a),
                           '-i', f, '-t', str(b - a), '-filter_complex' if blur else '-vf', g,
                           *(['-af', af] if af else []),
                           *encoder(), '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-ar', '48000', f'clip_{i:02}.mp4']
                    p = s._run(cmd, cwd=str(TMP), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
                    diagnostics = []
                    for line in p.stdout:
                        if line.strip() and not re.match(r'^[a-z_0-9]+=', line):
                            diagnostics.append(line.strip())
                        if line.startswith(('out_time_us=', 'out_time_ms=')):
                            try: cur = int(line.split('=')[1]) / 1e6
                            except ValueError: continue
                            fr = (done + min(max(cur, 0), b - a)) / tot
                            eta = (time.time() - t0) * (1 - fr) / fr if fr > 0.02 else 0
                            s._pg(base + (96 - base) * fr, f'Клип {i} из {n} • {int(fr * 100)}%' + (f' • осталось {fmt_t(eta)}' if eta else ''))
                    p.wait(); s._chk()
                    if p.returncode == 0: break
                    if attempt == 0 and ENC[1] != 'libx264':
                        ENC[:] = CPU_ENC
                        continue
                    raise RuntimeError(('FFmpeg: ' + ' | '.join(diagnostics[-4:])) if diagnostics else f'FFmpeg завершился с кодом {p.returncode}')
                done += b - a
                [(TMP / f'clip_{i:02}.{x}').unlink(missing_ok=True) for x in ('srt', 'ass')]
            s._pg(97, 'Готовлю превью…', True)
            clips = []
            for i, (a, b) in enumerate(segs, 1):
                pth = TMP / f'clip_{i:02}.mp4'
                clips.append({'i': i, 'name': pth.name, 'path': str(pth), 'dur': round(b - a), 'rng': f'{fmt_t(a)}–{fmt_t(b)}',
                              'thumb': thumb(str(pth), min(1, (b - a) / 2))})
            s._clips, s._stem = clips, Path(f).stem
            s.js(f'ui.review({json.dumps({"clips": clips})})')
            s._finish()
        except Cancelled:
            shutil.rmtree(TMP, ignore_errors=True)
            s.js('ui.cancelled()')
        except FileNotFoundError:
            s.js('ui.err("Не найден ffmpeg. Установите его и добавьте в PATH")')
        except Exception as e:
            s.js(f'ui.err({json.dumps(str(e))})')
        finally:
            s._end_task()

    def save(s, ids):
        try:
            out = Path(s._out) / (s._stem + '_клипы'); out.mkdir(parents=True, exist_ok=True)
            saved = []
            valid_ids = {int(x) for x in ids if str(x).isdigit()}
            for c in s._clips:
                if c['i'] in valid_ids and Path(c['path']).is_file():
                    dest, k = out / c['name'], 1
                    while dest.exists():
                        k += 1; dest = out / f"{Path(c['name']).stem}_{k}.mp4"
                    shutil.copy(c['path'], dest); saved.append(dest)
            if not saved: return s.js('ui.err("Не удалось сохранить: нет выбранных готовых клипов")')
            shutil.rmtree(TMP, ignore_errors=True)
            size = sum(x.stat().st_size for x in saved) / 1048576
            item = s._item(s._stem + '_клипы', f'{len(saved)} клипов • 9:16 • {size:.1f} МБ', str(out), str(saved[0]))
            s.js(f'ui.saved({json.dumps(item)})')
            if s._openf: openp(str(out))
        except Exception as e:
            s.js(f'ui.err({json.dumps(str(e))})')

    def discard(s):
        shutil.rmtree(TMP, ignore_errors=True); s._clips = []


HTML = r'''<!doctype html><html lang="ru"><head><meta charset="utf-8"><style>
*{box-sizing:border-box;margin:0;padding:0}
:root{--bg:#09090a;--side:#0c0c0d;--card:#141415;--in:#1b1b1d;--line:#242427;--tx:#ececee;--mu:#8e8e93;--ac:#e8e8ea}
html,body{height:100%;background:var(--bg);color:var(--tx);font:14px 'Segoe UI Variable','Segoe UI',system-ui,sans-serif;overflow:hidden;user-select:none}
svg{width:22px;height:22px;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round;flex:none}
.app{display:grid;grid-template-columns:250px 1fr;grid-template-rows:64px 1fr;height:100%}
aside{grid-row:1/3;background:var(--side);padding:16px 18px;display:flex;flex-direction:column;gap:6px}
.logo{display:flex;align-items:center;gap:12px;font-weight:600;margin:0 0 18px 6px;height:34px}.logo svg{width:34px;height:34px;color:var(--ac);fill:var(--ac)}
.nav a{display:flex;align-items:center;gap:14px;padding:14px 16px;border-radius:12px;color:#cfcfd3;cursor:pointer;font-size:15px;border:1px solid transparent;margin-bottom:4px}
.nav a.on{background:linear-gradient(90deg,#1d1d1f,#171718);border-color:#323236;color:#fff}
.pro{margin-top:auto;border:1px solid var(--line);border-radius:16px;padding:20px 14px;text-align:center;background:#0f0f10}
.pro svg{color:#aab;width:30px;height:30px}.pro b{display:block;margin:6px 0 4px}.pro small{color:var(--mu);font-size:11.5px;display:block;margin-bottom:14px}
.pro button{width:100%;background:#202022;color:var(--tx);border:0;border-radius:10px;padding:13px;font:600 14px inherit;cursor:pointer}
.top{grid-column:2/3;display:flex;justify-content:flex-end;align-items:flex-start;padding:14px 22px;gap:34px}
.top svg{width:18px;height:18px;cursor:pointer;color:#d4d4d8}
main{grid-column:2;grid-row:2;padding:0 24px 24px;overflow:auto;display:block;scroll-behavior:smooth}.page{display:none;max-width:1250px;margin:0 auto}.page.active{display:flex;flex-direction:column;gap:16px}.page-title{font-size:25px;font-weight:700;margin:4px 0 2px}.about-card{line-height:1.65}.about-card p{color:var(--mu);margin-top:10px}
.right{display:none}
.card{background:var(--card);border:1px solid var(--line);border-radius:20px;padding:22px 24px}
::-webkit-scrollbar{width:0}
h1{font-size:34px;line-height:1.1;font-weight:700;margin:6px 0 12px}h2{font-size:21px;font-weight:700}
.mu{color:var(--mu)}.row{display:flex;gap:12px;align-items:center}
.hero{background:linear-gradient(110deg,var(--card) 55%,#181819)}
.url{flex:1;display:flex;align-items:center;gap:12px;background:var(--in);border:1px solid var(--line);border-radius:12px;padding:0 16px;height:54px;color:var(--mu)}
input[type=text],textarea{background:none;border:0;outline:0;color:var(--tx);font:14px inherit;flex:1;user-select:text;width:100%}
.btn{background:var(--ac);color:#0b0b0c;border:0;border-radius:12px;height:54px;padding:0 26px;font:600 15px inherit;display:flex;align-items:center;gap:10px;cursor:pointer}
.btn:disabled{opacity:.5;cursor:default}.btn svg{width:20px;height:20px}
select{background:var(--in);color:var(--tx);border:1px solid var(--line);border-radius:10px;padding:10px 12px;font:14px inherit;outline:0}
.sel{display:flex;align-items:center;gap:12px;margin-top:16px;color:var(--mu)}
.drop{flex:1.7;border:1.5px dashed #3a3a3e;border-radius:14px;height:112px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:6px;text-align:center;color:#c8c8cc;cursor:pointer;line-height:1.35}
.drop.has,.drop:hover{border-color:var(--ac)}
.fm{flex:1;border:1px solid var(--line);border-radius:14px;height:112px;padding:14px 20px;font-size:13px;color:#c8c8cc}
.fm div{display:flex;gap:7px;margin-top:12px;flex-wrap:wrap}.fm span{border:1px solid #3a3a3e;border-radius:20px;padding:3px 10px;font-size:11px}
.opts{margin-top:16px;display:flex;flex-direction:column;gap:14px}
.seg{display:flex;background:var(--in);border-radius:12px;padding:4px}.seg button{border:0;background:none;color:var(--mu);padding:10px 18px;border-radius:9px;font:600 14px inherit;cursor:pointer}
.seg button.on{background:#2a2a2d;color:#fff}
textarea{background:var(--in);border:1px solid var(--line);border-radius:12px;padding:12px 14px;height:72px;resize:none}
.bar{height:8px;background:var(--in);border-radius:8px;overflow:hidden}.bar i{display:block;height:100%;width:0;background:var(--ac);transition:width .3s}
.er{color:#ff8a8a}
.sw{position:relative;width:46px;height:28px;flex:none}.sw input{display:none}
.sw i{position:absolute;inset:0;background:#2e2e31;border-radius:20px;cursor:pointer;transition:.2s}
.sw i:after{content:"";position:absolute;width:20px;height:20px;border-radius:50%;background:#b4b4b9;top:4px;left:4px;transition:.2s}
.sw input:checked+i{background:var(--ac)}.sw input:checked+i:after{left:22px;background:#111}
.hd{display:flex;align-items:center;gap:12px;margin-bottom:16px}.hd a{margin-left:auto;color:#cfcfd3;font-size:13px;cursor:pointer}
.it{display:flex;align-items:center;gap:16px;padding:10px 0;border-top:1px solid var(--line)}
.th{width:164px;height:54px;border-radius:8px;background:linear-gradient(135deg,#2b2b2e,#171718);display:flex;align-items:center;justify-content:center;color:#8a8a90}
.it b{font-weight:600;font-size:15px}.it small{display:block;color:var(--mu);margin-top:5px}.it .g{flex:1}
.ib{width:44px;height:38px;border-radius:10px;background:#202022;border:0;color:#e4e4e8;display:flex;align-items:center;justify-content:center;cursor:pointer}
.ib.f{background:none}.ib svg{width:20px;height:20px}
.lab{margin:18px 0 8px;color:#cfcfd3}.pa{display:flex;align-items:center;background:var(--in);border-radius:12px;padding:0 8px 0 16px;height:52px;gap:10px}
.pa span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.pa .ib{width:34px;height:34px;border-radius:50%}
.tg{display:flex;align-items:center;gap:14px;margin-top:20px;font-size:13.5px;color:#cfcfd3}.tg span{flex:1}
.info a{color:#e2e2e6;cursor:pointer;text-decoration:underline}
.hero{position:relative;overflow:hidden}.hero>*{position:relative;z-index:1}.hero>.art{position:absolute;z-index:0;right:0;top:0;width:560px;height:100%;pointer-events:none}
.scr{position:absolute;right:70px;top:34px;width:380px;height:230px;border-radius:14px;background:linear-gradient(135deg,#2a2a2d,#121213);border:1px solid #2e2e32;transform:perspective(900px) rotateY(-26deg) rotateX(8deg);box-shadow:0 24px 60px #000a}
.scr:after{content:"";position:absolute;inset:16px;border-radius:8px;background:repeating-linear-gradient(90deg,#ffffff0b 0 64px,transparent 64px 70px)}
.tri{position:absolute;right:360px;top:50px;width:92px;height:104px;background:linear-gradient(135deg,#2f2f32,#161617);clip-path:polygon(4% 0,100% 50%,4% 100%);opacity:.85}
.ib2{background:#202022;color:var(--tx);border:0;border-radius:8px;padding:7px 12px;font:600 13px inherit;cursor:pointer;margin-left:8px}.ib2:hover{background:#2a2a2d}
[hidden]{display:none!important}
.ghost{background:#202022;color:var(--tx)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(128px,1fr));gap:12px;max-height:440px;overflow:auto}
.cl{background:var(--in);border-radius:12px;overflow:hidden;border:2px solid transparent;cursor:pointer;padding-bottom:8px}.cl.on{border-color:#e8e8ea}
.cl .im{aspect-ratio:9/16;background:#000 center/cover;position:relative;margin-bottom:8px}.cl small{color:var(--mu);padding:0 8px;display:block;font-size:12px}
.cl .im .ib{position:absolute;right:6px;bottom:6px;width:34px;height:30px;background:#000a;color:#fff}
.loc{margin-left:auto;display:flex;align-items:center}.loc b{color:var(--tx);font-weight:500;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-left:6px}
.url{height:auto;min-height:54px}.url textarea{background:none;border:0;border-radius:0;padding:15px 0;height:54px;line-height:24px;overflow:hidden}
#updm{position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:900;display:flex;align-items:center;justify-content:center}
.mbox{background:var(--card);border:1px solid var(--line);border-radius:20px;padding:24px;max-width:540px;width:90%}.mbox h3{font-size:20px;margin-bottom:12px}
#updn{color:var(--mu);white-space:pre-wrap;max-height:260px;overflow:auto;margin-bottom:20px;user-select:text;line-height:1.5}.mbox .btn{height:46px}
</style></head><body><div class="app">
<aside><div class="logo"><i data-i="play"></i>VideoDownloader</div><div class="nav">
<a class="on" data-go="home"><i data-i="home"></i>Главная</a><a data-go="downloads"><i data-i="download"></i>Загрузки</a>
<a data-go="cut"><i data-i="cut"></i>Нарезка видео</a><a data-go="settings"><i data-i="gear"></i>Настройки</a><a data-go="about"><i data-i="info"></i>О программе</a></div>
<div class="pro"><i data-i="crown"></i><b>Pro версия</b><small>Больше возможностей для работы с видео</small><button>Улучшить</button></div></aside>
<div class="top pywebview-drag-region"><i data-i="min" onclick="W('min')"></i><i data-i="max" onclick="W('max')"></i><i data-i="x" onclick="W('x')"></i></div>
<main>
<section class="page active" id="page-home">
<div class="page-title">Главная</div>
<section class="card hero" id="hero"><div class="art"><div class="scr"></div><div class="tri"></div></div><h1>Скачивай видео<br>по ссылке</h1><div class="mu" style="margin-bottom:20px">Поддерживаются YouTube, TikTok, VK и другие платформы</div>
<div class="row"><div class="url"><i data-i="link"></i><textarea id="url" rows="1" placeholder="Вставьте ссылку на видео (можно несколько, по одной в строке)…"></textarea></div><button class="btn" id="dl"><i data-i="download"></i>Скачать</button><button class="btn ghost" id="dcancel" hidden>Отмена</button></div>
<div class="sel">Формат: <select id="fm"><option>MP4</option><option>MKV</option><option>WEBM</option><option>MP3</option></select>Качество: <select id="q"><option>1080p</option><option>720p</option><option>480p</option><option>2160p</option></select><span class="row mu">Отрезок: <input type="text" id="r1" placeholder="0:30" style="width:64px;flex:none;background:var(--in);border-radius:8px;padding:8px 10px"> – <input type="text" id="r2" placeholder="1:10" style="width:64px;flex:none;background:var(--in);border-radius:8px;padding:8px 10px"></span><span class="loc">Папка: <b id="p1"></b><button class="ib2" id="pd1">Изменить</button></span></div><div id="dst" class="mu" style="margin-top:14px"></div><div class="bar" id="dbar" hidden style="margin-top:8px"><i id="dfill"></i></div></section>
</section>
<section class="page" id="page-downloads">
<div class="page-title">Загрузки</div>
<section class="card" id="rec"><div class="hd"><i data-i="clock" style="width:26px;height:26px"></i><h2 style="font-size:18px">Последние загрузки</h2><a onclick="pywebview.api.open(OUT)">Открыть папку</a></div>
<div id="list" class="mu">Здесь появятся скачанные видео и готовые клипы</div></section>
</section>
<section class="page" id="page-cut">
<div class="page-title">Нарезка видео</div>
<section class="card" id="cutc"><div class="hd"><i data-i="cut" style="width:34px;height:34px"></i><div><h2 style="font-size:23px">Нарежь видео</h2><div class="mu" style="margin-top:4px">Загружай свои видео и вырезай нужные отрывки</div></div></div>
<div class="row"><div class="drop" id="drop" ondragover="event.preventDefault()"><i data-i="up" style="width:34px;height:34px"></i><span id="dn">Перетащите файл сюда<br>или нажмите, чтобы выбрать</span></div>
<div class="fm">Поддерживаемые форматы:<div><span>MP4</span><span>MOV</span><span>AVI</span><span>MKV</span><span>WEBM</span></div></div></div>
<div class="opts" id="opts" hidden><div class="row"><div class="seg"><button class="on" data-m="auto">Авто</button><button data-m="best">Лучшие моменты</button><button data-m="manual">Вручную</button></div>
<span id="lw" class="row mu">Длина клипа: <select id="len"><option value="15">15 сек</option><option value="30" selected>30 сек</option><option value="60">60 сек</option><option value="90">90 сек</option></select></span>
<span id="cw" class="row mu" hidden>Клипов: <select id="cnt"><option>3</option><option selected>5</option><option>10</option><option>20</option></select></span>
<span class="row mu" style="margin-left:auto">Субтитры <label class="sw"><input type="checkbox" id="subs"><i></i></label></span></div>
<div class="row mu">Пресет: <select id="pre"><option value="">Пресет…</option></select><button class="ib2" id="psave">Сохранить настройки</button><button class="ib2" id="pdel">Удалить</button></div>
<div class="row mu" id="sst" hidden style="flex-wrap:wrap">Субтитры: <select id="sstyle"><option value="word">Слова (TikTok)</option><option value="classic">Классика</option></select><span class="row wo">Цвет <select id="scol"><option>Жёлтый</option><option>Зелёный</option><option>Красный</option><option>Голубой</option><option>Белый</option></select></span><span class="row wo">Положение <select id="spos"><option>Снизу</option><option>По центру</option><option>Сверху</option></select></span><span class="row wo">Шрифт <select id="sfont"><option>Impact</option><option>Arial Black</option><option>Segoe UI Black</option><option>Bahnschrift</option></select></span><span class="row">Перевод <select id="strl"><option value="">Без перевода</option><option value="ru">Русский</option><option value="en">English</option><option value="uk">Українська</option><option value="es">Español</option><option value="de">Deutsch</option><option value="fr">Français</option><option value="it">Italiano</option><option value="pt">Português</option><option value="pl">Polski</option><option value="tr">Türkçe</option><option value="ar">العربية</option><option value="hi">हिन्दी</option><option value="zh-CN">中文</option><option value="ja">日本語</option><option value="ko">한국어</option></select></span></div>
<div class="row mu"><span class="row">Размытый фон <label class="sw"><input type="checkbox" id="blur"><i></i></label></span><span class="row">Нормализовать звук <label class="sw"><input type="checkbox" id="norm" checked><i></i></label></span><span class="row">Вырезать паузы <label class="sw"><input type="checkbox" id="jump"><i></i></label></span></div>
<textarea id="man" hidden placeholder="Тайминги: 0:30-1:10, 2:00-2:45"></textarea>
<div class="row mu">Сохранять в: <b id="p2" style="color:var(--tx);font-weight:500;margin-left:6px"></b><button class="ib2" id="pd2">Изменить</button></div><div class="row"><button class="btn" id="go"><i data-i="cut"></i>Нарезать</button><button class="btn ghost" id="cancel" hidden>Отмена</button><span id="pt" class="mu"></span></div><div class="bar" id="bar" hidden><i id="fill"></i></div>
<div id="rev" hidden><div class="row" style="margin:6px 0 12px"><b style="font-size:16px;margin-right:auto">Выбери, что сохранить</b><button class="ib2" id="sa">Выбрать все</button><button class="ib2" id="sn">Снять все</button></div><div class="grid" id="grid"></div><div class="row" style="margin-top:14px"><button class="btn" id="sv">Сохранить выбранные</button><button class="btn ghost" id="ds">Не сохранять</button></div></div></div></section>
</section>
<section class="page" id="page-settings">
<div class="page-title">Настройки</div>
<section class="card" id="par"><div class="hd"><i data-i="gear" style="width:30px;height:30px"></i><h2 style="font-size:18px">Параметры</h2></div>
<div class="lab" style="margin-top:0">Качество по умолчанию:</div><select id="dq" style="width:100%;padding:15px"><option>1080p</option><option>720p</option><option>480p</option><option>2160p</option></select>
<div class="lab">Формат по умолчанию:</div><select id="df" style="width:100%;padding:15px"><option>MP4</option><option>MKV</option><option>WEBM</option><option>MP3</option></select>
<div class="lab">Путь сохранения:</div><div class="pa"><i data-i="folder"></i><span id="path"></span><button class="ib" id="pd"><i data-i="dots"></i></button></div>
<div class="tg"><i data-i="wave"></i><span>Звуковой сигнал по завершении</span><label class="sw"><input type="checkbox" id="beep"><i></i></label></div>
<div class="tg"><i data-i="folder"></i><span>Открывать папку после загрузки</span><label class="sw"><input type="checkbox" id="openf" checked><i></i></label></div>
<div class="tg"><i data-i="download"></i><span>Проверять обновления при запуске</span><label class="sw"><input type="checkbox" id="autoupd" checked><i></i></label></div>
<div class="tg"><i data-i="info"></i><span>Версия: <b id="ver" style="color:var(--tx)"></b><span id="updst" class="mu" style="margin-left:12px"></span></span><button class="ib2" id="updchk">Проверить обновления</button></div></section>
</section>
<section class="page" id="page-about">
<div class="page-title">О программе</div>
<section class="card about-card"><div class="hd"><i data-i="info"></i><h2>VideoDownloader</h2></div>
<p>Приложение для загрузки видео по ссылкам и нарезки длинных роликов на вертикальные клипы формата 9:16.</p>
<p><b>Возможности:</b> загрузка через yt-dlp, обработка через FFmpeg, автоматическая и ручная нарезка, распознавание речи и субтитры через faster-whisper.</p>
<p>Настройки и история хранятся локально рядом с приложением.</p>
<p>Версия: <b id="ver2" style="color:var(--tx)"></b></p></section>
</section>
</main>
<div id="updm" hidden><div class="mbox"><h3 id="updt"></h3><div id="updn"></div><div class="row" id="updbtn"><button class="btn" id="updy">Обновить</button><button class="btn ghost" id="updl">Не сейчас</button></div></div></div>
<script>
const $=s=>document.querySelector(s),P={
home:'<path d="M3 11l9-8 9 8M5 10v10h14V10"/>',download:'<path d="M12 3v12m0 0l-4-4m4 4l4-4M4 20h16"/>',
cut:'<circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M20 4L8.1 15.9M14.5 14.5L20 20M8.1 8.1L12 12"/>',
gear:'<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2M7 17l-2 2"/>',
info:'<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/>',link:'<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>',
play:'<path d="M6 4l14 8-14 8z"/>',folder:'<path d="M3 7h6l2 2h10v10H3z"/>',clock:'<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
up:'<path d="M7 18a5 5 0 0 1-.5-10A6 6 0 0 1 18 9a4.5 4.5 0 0 1-.5 9M12 12v7m0-7l-3 3m3-3l3 3"/>',crown:'<path d="M3 8l4 4 5-7 5 7 4-4-2 11H5z"/>',
min:'<path d="M5 12h14"/>',max:'<rect x="5" y="5" width="14" height="14"/>',x:'<path d="M6 6l12 12M18 6L6 18"/>',dots:'<path d="M6 12h.01M12 12h.01M18 12h.01"/>',
wave:'<path d="M4 12h2M8 7v10M12 4v16M16 8v8M20 11v2"/>',vdots:'<path d="M12 6h.01M12 12h.01M12 18h.01"/>'};
const ic=n=>`<svg viewBox="0 0 24 24">${P[n]}</svg>`;
document.querySelectorAll('[data-i]').forEach(e=>{const st=e.getAttribute('style')||'',oc=e.getAttribute('onclick')||'';e.outerHTML=ic(e.dataset.i).replace('<svg','<svg style="'+st+'" onclick="'+oc.replace(/"/g,'&quot;')+'"')});
let OUT='',mode='auto',recent=[];const W=a=>pywebview.api.win(a);
function showPage(name){document.querySelectorAll('.page').forEach(p=>p.classList.toggle('active',p.id==='page-'+name));document.querySelectorAll('.nav a').forEach(a=>a.classList.toggle('on',a.dataset.go===name));}
window.addEventListener('pywebviewready',()=>pywebview.api.state().then(s=>{setOut(s.out);recent=s.recent||[];$('#beep').checked=!!s.beep;$('#openf').checked=s.openf!==false;$('#dq').value=s.quality||'1080p';$('#df').value=s.format||'MP4';$('#q').value=$('#dq').value;$('#fm').value=$('#df').value;render()}));
document.querySelectorAll('[data-go]').forEach(a=>a.onclick=()=>showPage(a.dataset.go));
$('#drop').onclick=()=>pywebview.api.pick_file().then(n=>n&&ui.picked(n));
['pd','pd1','pd2'].forEach(i=>$('#'+i).onclick=()=>pywebview.api.pick_dir().then(p=>p&&setOut(p)));
$('#dq').onchange=e=>$('#q').value=e.target.value;$('#df').onchange=e=>$('#fm').value=e.target.value;
['beep','openf'].forEach(i=>$('#'+i).onchange=()=>pywebview.api.set_opts($('#beep').checked,$('#openf').checked,$('#dq').value,$('#df').value));
['dq','df'].forEach(i=>$('#'+i).onchange=()=>{if(i==='dq')$('#q').value=$('#dq').value;else $('#fm').value=$('#df').value;pywebview.api.set_opts($('#beep').checked,$('#openf').checked,$('#dq').value,$('#df').value)});
document.querySelectorAll('[data-m]').forEach(b=>b.onclick=()=>{mode=b.dataset.m;document.querySelectorAll('[data-m]').forEach(x=>x.classList.toggle('on',x==b));
 $('#man').hidden=mode!='manual';$('#lw').hidden=mode=='manual';$('#cw').hidden=mode!='best'});
$('#dl').onclick=()=>{const u=$('#url').value.trim();if(!u)return;$('#dst').className='';$('#dl').disabled=true;$('#dcancel').hidden=false;ui.dlp(0,'Подключаюсь…');pywebview.api.download(u,$('#q').value,$('#fm').value,$('#r1').value.trim(),$('#r2').value.trim())};
$('#go').onclick=()=>{$('#go').disabled=true;$('#cancel').hidden=false;$('#rev').hidden=true;$('#pt').className='mu';pywebview.api.cut(getOpts())};
function setOut(p){OUT=p;['#path','#p1','#p2'].forEach(i=>{$(i).textContent=p;$(i).title=p})}
const esc=t=>t.replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fd=ts=>{const d=new Date(ts*1e3),n=new Date(),k=Math.round((new Date(n.toDateString())-new Date(d.toDateString()))/864e5),t=d.toTimeString().slice(0,5);return k==0?'Сегодня, '+t:k==1?'Вчера, '+t:d.toLocaleDateString('ru-RU')};
function render(){const l=$('#list');if(!recent.length){l.className='mu';l.textContent='Здесь появятся скачанные видео и готовые клипы';return}
 l.className='';l.innerHTML=recent.slice(0,4).map((r,i)=>`<div class="it"><div class="th" style="${r.thumb?`background:url(${r.thumb}) center/cover`:''}">${r.thumb?'':ic('play')}</div><div class="g"><b>${esc(r.name)}</b><small>${esc(r.meta)} • ${fd(r.ts)}</small></div><button class="ib" onclick="pywebview.api.open(recent[${i}].first)">${ic('play')}</button><button class="ib f" onclick="pywebview.api.open(recent[${i}].dir)">${ic('folder')}</button><button class="ib f" title="Убрать из списка" onclick="rm(${i})">${ic('vdots')}</button></div>`).join('')}
function add(it){recent.unshift(it);recent.length=Math.min(recent.length,30);render()}
function rm(i){pywebview.api.remove(i);recent.splice(i,1);render()}
let clips=[];const stop=()=>{$('#cancel').hidden=true;$('#dcancel').hidden=true;$('#go').disabled=false;$('#dl').disabled=false};
function draw(){$('#grid').innerHTML=clips.map((c,k)=>`<div class="cl ${c.on?'on':''}" onclick="clips[${k}].on=!clips[${k}].on;draw()"><div class="im" style="background-image:url(${c.thumb})"><button class="ib" title="Посмотреть" onclick="event.stopPropagation();pywebview.api.open(clips[${k}].path)">${ic('play')}</button></div><small>#${c.i} • ${c.rng} • ${c.dur} сек</small></div>`).join('');
 const n=clips.filter(c=>c.on).length;$('#sv').textContent='Сохранить выбранные ('+n+')';$('#sv').disabled=!n}
$('#sa').onclick=()=>{clips.forEach(c=>c.on=true);draw()};$('#sn').onclick=()=>{clips.forEach(c=>c.on=false);draw()};
$('#sv').onclick=()=>{$('#sv').disabled=true;pywebview.api.save(clips.filter(c=>c.on).map(c=>c.i))};
$('#ds').onclick=()=>{pywebview.api.discard();ui.discarded()};
$('#cancel').onclick=$('#dcancel').onclick=()=>pywebview.api.cancel();
const ui={picked(n){$('#dn').textContent=n;$('#opts').hidden=false;$('#drop').classList.add('has')},
progress(p,t){$('#bar').hidden=false;$('#fill').style.width=p+'%';$('#pt').className='mu';$('#pt').textContent=t},
review(r){stop();ui.progress(100,'Готово: '+r.clips.length+' клипов. Выбери, что сохранить');clips=r.clips.map(c=>({...c,on:true}));$('#rev').hidden=false;draw()},
saved(it){$('#rev').hidden=true;$('#bar').hidden=true;$('#pt').className='mu';$('#pt').textContent='Сохранено: '+it.meta;add(it)},
discarded(){$('#rev').hidden=true;$('#bar').hidden=true;$('#pt').className='mu';$('#pt').textContent='Клипы не сохранены'},
cancelled(){stop();$('#bar').hidden=true;$('#dbar').hidden=true;$('#pt').className='mu';$('#pt').textContent='Отменено';$('#dst').className='mu';$('#dst').textContent=''},
err(m){stop();$('#pt').textContent=m;$('#pt').className='er'},
dlp(p,t){$('#dbar').hidden=false;$('#dfill').style.width=p+'%';$('#dst').className='mu';$('#dst').textContent=t},
dl(it){stop();$('#dbar').hidden=true;$('#dst').textContent='Скачано: '+it.name;add(it);ui.picked(it.name)},
have(n){stop();$('#dbar').hidden=true;$('#dst').className='mu';$('#dst').textContent='Уже скачано, повторно не качаю: '+n;ui.picked(n)},
dlerr(m){stop();$('#dbar').hidden=true;$('#dst').textContent=m;$('#dst').className='er'},
busy(){alert('Другая операция ещё выполняется. Дождись её завершения или отмени её.')}};
const ug=()=>{const t=$('#url');t.style.height='54px';const h=Math.min(t.scrollHeight,54+24*4);t.style.height=h+'px';t.style.overflowY=t.scrollHeight>h?'auto':'hidden'};
$('#url').addEventListener('input',ug);
$('#url').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();$('#dl').click()}});
Object.assign(ui,{updask(tag,cur,notes){$('#updt').textContent='Доступна версия '+tag+' (у вас '+cur+')';$('#updn').textContent=notes?'Что нового:\n'+notes:'Список изменений не указан.';$('#updy').hidden=false;$('#updl').textContent='Не сейчас';$('#updbtn').hidden=false;$('#updm').hidden=false;$('#updst').textContent='Доступна версия '+tag},
updprog(t){$('#updm').hidden=false;$('#updt').textContent='Обновление';$('#updn').textContent=t;$('#updbtn').hidden=true},
updfail(m){$('#updm').hidden=false;$('#updt').textContent='Обновление не выполнено';$('#updn').textContent=m;$('#updy').hidden=true;$('#updl').textContent='Закрыть';$('#updbtn').hidden=false},
updst(t){$('#updst').textContent=t},
dlq_item(it){add(it)},
dlq_done(m,n,bad){stop();$('#dbar').hidden=true;$('#dst').className=bad?'er':'mu';$('#dst').textContent=m;if(n)ui.picked(n)}});
$('#updy').onclick=()=>pywebview.api.do_update();$('#updl').onclick=()=>{$('#updm').hidden=true};
$('#updchk').onclick=()=>{$('#updst').textContent='Проверяю…';pywebview.api.check_updates_now()};
$('#autoupd').onchange=()=>pywebview.api.set_autoupd($('#autoupd').checked);
addEventListener('pywebviewready',()=>pywebview.api.state().then(s=>{$('#autoupd').checked=s.autoupd!==false;$('#ver').textContent=$('#ver2').textContent=s.ver}));
const BUILTIN={TikTok:{len:30,blur:false,norm:true,subs:true,sub_style:'word',jump:false},Shorts:{len:60,blur:false,norm:true,subs:true,sub_style:'word',jump:false},Reels:{len:90,blur:false,norm:true,subs:true,sub_style:'word',jump:false}};
let UP={},lastClip='';
const getOpts=()=>({mode,len:$('#len').value,manual:$('#man').value,count:$('#cnt').value,subs:$('#subs').checked,blur:$('#blur').checked,norm:$('#norm').checked,jump:$('#jump').checked,sub_style:$('#sstyle').value,tr:$('#strl').value,color:$('#scol').value,pos:$('#spos').value,font:$('#sfont').value});
function syncSub(){$('#sst').hidden=!$('#subs').checked;document.querySelectorAll('.wo').forEach(e=>e.hidden=$('#sstyle').value!='word')}
function applyOpts(o){const set=(id,k)=>{if(o[k]!==undefined){const e=$(id);if(e.type==='checkbox')e.checked=!!o[k];else e.value=o[k]}};
 set('#len','len');set('#cnt','count');['subs','blur','norm','jump'].forEach(k=>set('#'+k,k));set('#sstyle','sub_style');set('#strl','tr');set('#scol','color');set('#spos','pos');set('#sfont','font');
 if(o.mode){const b=document.querySelector(`[data-m="${o.mode}"]`);if(b)b.click()}syncSub()}
function fillPresets(){$('#pre').innerHTML='<option value="">Пресет…</option>'+Object.keys(BUILTIN).concat(Object.keys(UP)).map(n=>`<option>${esc(n)}</option>`).join('')}
$('#subs').onchange=$('#sstyle').onchange=syncSub;
$('#pre').onchange=()=>{const n=$('#pre').value;if(n)applyOpts(BUILTIN[n]||UP[n])};
$('#psave').onclick=()=>{const n=(prompt('Название пресета:')||'').trim();if(!n)return;const o=getOpts();delete o.manual;UP[n]=o;pywebview.api.save_preset(n,o);fillPresets();$('#pre').value=n};
$('#pdel').onclick=()=>{const n=$('#pre').value;if(UP[n]){delete UP[n];pywebview.api.delete_preset(n);fillPresets()}};
function pasteCheck(){if($('#url').value.trim())return;pywebview.api.clipboard().then(t=>{if(t&&/^https?:\/\//i.test(t)&&t!==lastClip){lastClip=t;const L=t.match(/https?:\/\/[^\s<>"']+/g)||[];$('#url').value=L.join('\n');ug();$('#dst').className='mu';$('#dst').textContent=L.length>1?'Ссылки подхвачены из буфера обмена: '+L.length:'Ссылка подхвачена из буфера обмена'}})}
addEventListener('pywebviewready',()=>{pywebview.api.state().then(s=>{UP=s.presets||{};fillPresets()});pasteCheck()});addEventListener('focus',pasteCheck);syncSub();fillPresets();
/* ===== Новогодняя заставка при запуске (5 сек). Чтобы отключить: INTRO=false. Пропуск: клик или любая клавиша ===== */
(function(){
const INTRO=true;if(!INTRO)return;
const root=document.createElement('div');root.id='intro';
root.style.cssText='position:fixed;inset:0;z-index:9999;background:#05060a;transition:opacity .6s;cursor:pointer';
const cv=document.createElement('canvas');cv.style.cssText='width:100%;height:100%;display:block';root.appendChild(cv);document.body.appendChild(root);
const ctx=cv.getContext('2d');let W,H,cw,ch,cols,rows,S,zb;
function size(){const d=devicePixelRatio||1;W=innerWidth;H=innerHeight;cv.width=W*d;cv.height=H*d;ctx.setTransform(d,0,0,d,0,0);
 ch=H/72;cw=ch*.55;cols=Math.ceil(W/cw)+1;rows=Math.ceil(H/ch)+1;S=Math.min(H*.47,W*.8);zb=new Float32Array(cols*rows)}
size();addEventListener('resize',size);
let sd=11;const R=()=>(sd=(sd*1664525+1013904223)>>>0)/4294967296;
const clamp=(x,a=0,b=1)=>x<a?a:x>b?b:x,ease=x=>1-Math.pow(1-clamp(x),3);
const back=x=>{x=clamp(x);return 1+2.70158*Math.pow(x-1,3)+1.70158*Math.pow(x-1,2)};
const bounce=x=>{x=clamp(x);if(x<.3636)return 7.5625*x*x;if(x<.7273){x-=.5454;return 7.5625*x*x+.75}if(x<.9091){x-=.8182;return 7.5625*x*x+.9375}x-=.9545;return 7.5625*x*x+.984375};
const rad=y=>.58*(1-.93*y)*(.62+.38*(1-((y*6)%1)));
const P=[];
// хвоя
for(let i=0;i<7600;i++){const y=Math.pow(R(),.9),th=R()*6.283,rr=rad(y)*(R()<.8?.85+.15*R():R()),tip=R()<.06;
 P.push({k:0,y,rr,cx:Math.cos(th),cz:Math.sin(th),c:tip?[190,225,130]:[15+R()*45,120+R()*120,25+R()*55]})}
// ствол и снежная площадка
for(let i=0;i<260;i++){const th=R()*6.283;P.push({k:1,y:-.55+R()*.15,rr:.055,cx:Math.cos(th),cz:Math.sin(th),c:[120,80,45]})}
for(let i=0;i<1300;i++){const th=R()*6.283,rr=.98*Math.sqrt(R());P.push({k:2,y:-.55+.03*Math.cos(rr*5),rr,cx:Math.cos(th),cz:Math.sin(th),c:R()<.5?[225,235,255]:[160,180,225]})}
// гирлянда
for(let i=0;i<620;i++){const u=R(),y=.06+.86*u,th=u*6.283*4.2+(i%2)*3.1416;P.push({k:3,y,rr:rad(y)*1.07,cx:Math.cos(th),cz:Math.sin(th),c:i%3?[255,205,80]:[255,240,200]})}
// огоньки
const LC=[[255,230,150],[255,90,90],[120,200,255],[255,255,255],[255,160,60]];
for(let i=0;i<120;i++){const y=.05+.9*R(),th=R()*6.283;P.push({k:4,y,rr:rad(y)*1.04,cx:Math.cos(th),cz:Math.sin(th),c:LC[i%5],ph:R()*6.283})}
// шарики
const BC=[[225,30,40],[240,190,60],[210,215,230],[60,110,235]];
for(let i=0;i<30;i++){const y=.08+.82*R(),th=R()*6.283,c=BC[i%4];for(let j=0;j<16;j++){let a=R()*2-1,b=R()*2-1,d=R()*2-1;const l=Math.hypot(a,b,d)||1;
 P.push({k:5,y,rr:rad(y),cx:Math.cos(th),cz:Math.sin(th),dx:a/l*.042,dy:b/l*.042,dz:d/l*.042,c:j<3?[255,255,255]:c})}}
// звезда
for(let i=0;i<170;i++){const f=R()*6.283,m=.045+.06*Math.pow(Math.abs(Math.cos(2.5*(f-1.5708))),2.5),r=m*Math.sqrt(R()),a=r*Math.cos(f),b=r*Math.sin(f),e=(R()-.5)*.03;
 P.push({k:6,a:i%2?a:e,b,c2:i%2?e:a,c:[255,230,100+R()*60]})}
for(let i=0;i<16;i++)P.push({k:8,ph:R()*6.283,r:.13+.08*R(),c:[255,255,235]});
// подарки
const GC=[[[210,40,50],[255,240,200]],[[50,90,220],[255,255,255]],[[40,160,80],[255,215,90]],[[150,70,200],[255,255,255]],[[230,180,50],[220,40,50]]];
const GA=[.35,1.55,2.65,3.9,5.15],GW=[.25,.2,.3,.22,.26];
GA.forEach((ang,gi)=>{const w=GW[gi],h=w*.8,yw=R()*6.283,gx=.64*Math.cos(ang),gz=.64*Math.sin(ang),[bc,rc]=GC[gi],T=3.1+gi*.25;
 for(let n=0;n<400;n++){const f=R()*5|0,u=R()-.5,v=R();let lx,ly,lz,nx=0,ny=0,nz=0,rib;
  if(f<2){lx=(f?-1:1)*w/2;ly=v*h;lz=u*w;nx=f?-1:1;rib=Math.abs(u)<.09}else if(f<4){lx=u*w;ly=v*h;lz=(f==2?1:-1)*w/2;nz=f==2?1:-1;rib=Math.abs(u)<.09}
  else{lx=u*w;ly=h;lz=(v-.5)*w;ny=1;rib=Math.abs(u)<.09||Math.abs(v-.5)<.09}
  P.push({k:7,gx,gz,yw,T,lx,ly,lz,nx,ny,nz,rib,c:rib?rc:bc})}
 for(let n=0;n<22;n++){const th=R()*6.283;P.push({k:7,gx,gz,yw,T,lx:Math.cos(th)*.05,ly:h+.02+R()*.05,lz:Math.sin(th)*.05,nx:0,ny:1,nz:0,rib:1,c:rc})}});
// снег и фоновые точки
const SN=[],BG=[];for(let i=0;i<200;i++)SN.push({x:R(),y:R(),v:.06+R()*.12,dr:R()*6.283,ch:'.*·:'[R()*4|0],b:.4+R()*.6});
for(let i=0;i<260;i++)BG.push({x:R(),y:R(),ph:R()*6.283});
const RAMP=' .:-=+*#%@',GRAMP='.:=+#%@';
let used=[],cc=[],cr=[];
function put(i,j,z,c,r){if(i<0||j<0||i>=cols||j>=rows)return;const id=j*cols+i;if(z>=zb[id])return;if(zb[id]>=1e8)used.push(id);zb[id]=z;cc[id]=c;cr[id]=r}
function frame(t){
 ctx.fillStyle='#05060a';ctx.fillRect(0,0,W,H);zb.fill(1e9);used=[];
 for(const s of BG)put((s.x*cols)|0,(s.y*rows)|0,9e8,'.',`rgb(${30+25*Math.sin(t*2+s.ph)|0},${40+25*Math.sin(t*2+s.ph)|0},70)`);
 for(const s of SN){const y=((s.y+t*s.v)%1),x=s.x+Math.sin(t*.8+s.dr)*.012,k=s.b*255|0;put((x*cols)|0,(y*rows)|0,8e8,s.ch,`rgb(${k},${k},${k+10>255?255:k+10})`)}
 const A=.5+t*.85,ca=Math.cos(A),sa=Math.sin(A),g=ease((t-.45)/2.55),gk=ease((t-.1)/.7);
 for(const p of P){let x,y,z,b=-1,col=p.c,chr=null;
  switch(p.k){
   case 0:{const k=clamp((g-p.y)*5);if(k<=0)continue;x=p.rr*p.cx*k;z=p.rr*p.cz*k;y=-.45+p.y*1.45;break}
   case 1:case 2:{const k=p.k==1?clamp((t-.3)*3):gk;if(k<=0)continue;x=p.rr*p.cx*k;z=p.rr*p.cz*k;y=p.y;chr=p.k==1?'#':(p.rr>.7?'.':':');b=p.k==1?.7:.9;break}
   case 3:{const k=clamp((g-p.y-.08)*6);if(k<=0)continue;x=p.rr*p.cx;z=p.rr*p.cz;y=-.45+p.y*1.45;chr='o';b=1;break}
   case 4:{const k=clamp((g-p.y-.1)*6);if(k<=0)continue;x=p.rr*p.cx;z=p.rr*p.cz;y=-.45+p.y*1.45;chr='o';b=.45+.55*Math.sin(t*5+p.ph)**2;break}
   case 5:{const k=back((g-p.y-.12)*5);if(k<=.001)continue;x=p.rr*p.cx+p.dx*k;z=p.rr*p.cz+p.dz*k;y=-.45+p.y*1.45+p.dy*k;chr='@';b=1;break}
   case 6:{if(t<3)continue;const k=back((t-3)/.45);x=p.a*k;y=1.1+p.b*k;z=p.c2*k;chr=Math.abs(p.a)+Math.abs(p.b)<.06?'#':'*';b=1.25-clamp((t-3)/.6)*.25;break}
   case 8:{if(t<3.3)continue;const a=p.ph+t*2.5;x=Math.cos(a)*p.r;z=Math.sin(a)*p.r;y=1.1+Math.sin(a*1.7)*.08;chr='+';b=Math.sin(t*9+p.ph*3)>.2?1:0;if(!b)continue;break}
   case 7:{if(t<p.T)continue;const e=bounce((t-p.T)/.6),cy=Math.cos(p.yw),sy=Math.sin(p.yw);
    x=p.gx+p.lx*cy-p.lz*sy;z=p.gz+p.lx*sy+p.lz*cy;y=-.55+p.ly+(1-e)*1.1;
    const nx0=p.nx*cy-p.nz*sy,nz0=p.nx*sy+p.nz*cy,nx=nx0*ca-nz0*sa,nz=nx0*sa+nz0*ca;
    b=.3+.7*Math.max(0,nx*.35+p.ny*.7-nz*.6);chr=p.rib?'+':'=#%@'[clamp(b*4|0,0,3)];if(p.rib)b=Math.min(1,b+.25);break}}
  const xr=x*ca-z*sa,zr=x*sa+z*ca,f=3.2/(3.2+zr),sx=W/2+xr*S*f,sy=H/2-(y-.3)*S*f;
  if(b<0)b=.55+.45*clamp((1.15-zr)/2.3);
  if(!chr)chr=GRAMP[clamp(b*7.4|0,0,6)];
  const q=Math.min(1.3,b);put((sx/cw)|0,(sy/ch)|0,zr,chr,`rgb(${Math.min(255,col[0]*q)|0},${Math.min(255,col[1]*q)|0},${Math.min(255,col[2]*q)|0})`)}
 ctx.font=`bold ${ch*.95}px Consolas,Menlo,"DejaVu Sans Mono","Courier New",monospace`;ctx.textBaseline='top';
 for(const id of used){ctx.fillStyle=cr[id];ctx.fillText(cc[id],(id%cols)*cw,((id/cols)|0)*ch)}
}
let done=false,t0=performance.now();
function finish(){if(done)return;done=true;root.style.opacity=0;setTimeout(()=>root.remove(),700);removeEventListener('keydown',finish)}
root.onclick=finish;addEventListener('keydown',finish);
function loop(){if(done&&!root.isConnected)return;const t=(performance.now()-t0)/1000;try{frame(Math.min(t,5))}catch(e){finish();return}
 if(t>=5)finish();if(root.isConnected)requestAnimationFrame(loop)}
window.__intro={frame};if(!window.__introManual)loop();
})();

</script></body></html>'''


if __name__ == '__main__':
    api = Api()
    try:
        sc = webview.screens[0]; W_, H_ = min(1672, int(sc.width * .85)), min(941, int(sc.height * .85))
    except Exception:
        W_, H_ = 1400, 800
    win = webview.create_window('VideoDownloader', html=HTML, js_api=api, width=W_, height=H_,
                                min_size=(1000, 640), frameless=True, background_color='#09090a')
    api._w = win

    def bind(w):
        try:
            from webview.dom import DOMEventHandler

            def drop(e):
                fs = e['dataTransfer']['files']
                if fs and fs[0].get('pywebviewFullPath'):
                    api._f = fs[0]['pywebviewFullPath']
                    api.js(f"ui.picked({json.dumps(os.path.basename(api._f))})")
            w.dom.get_element('#drop').events.drop += DOMEventHandler(drop, True, True)
        except Exception:
            pass

    webview.start(bind, win)
