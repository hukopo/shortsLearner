# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = ["edge-tts>=7", "pillow>=11", "faster-whisper>=1.1"]
# ///
"""Локальный бэкенд для расширения extension/: шортс -> субтитры, перевод и английский дубляж.

  uv run server.py        # слушает http://localhost:8777

GET /clip?id=<youtube id> -> {"lang", "lines": [{start, end, en, ru}], "audio": [base64 mp3 | null]}
Английский шортс: субтитры + русский перевод. Любой другой язык: английский перевод + озвучка каждой строки.
Результат кэшируется в content/ext-cache/<id>/.
"""
import base64, collections, json, re, shutil, subprocess, threading, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from pipeline import ROOT, TRANSLATE_PROMPT, YT, ask_claude, transcribe, tts_all, whisper

CACHE = ROOT / "content" / "ext-cache"
DUB_VOICE, DUB_RATE = "en-US-AndrewNeural", "-10%"  # чуть медленнее обычного — для ученика
whisper_lock = threading.Lock()  # один Whisper на всех; качать и переводить можно параллельно
locks = collections.defaultdict(threading.Lock)  # один ролик не обрабатываем дважды
wanted = set()  # текущий шортс + следующие (присылает расширение); остальное бросаем, чтобы не занимать Whisper


class Skipped(Exception):
    pass


def check(vid):
    if vid not in wanted:
        raise Skipped(vid)

DUB_PROMPT = """Вот строки субтитров на языке "{lang}" (JSON-массив). Для КАЖДОЙ строки, сохраняя порядок и количество,
верни объект {{"ru": исходная фраза с нормальной пунктуацией (если язык не русский — русский перевод),
"en": естественный разговорный английский перевод для закадрового дубляжа: простой (уровень B1), не длиннее оригинала}}.
Ответь ТОЛЬКО JSON-массивом той же длины ({n}).
{lines}"""


def fetch_audio(vid, d):
    """YouTube режет скорость каждого соединения (~20 КБ/с), поэтому качаем файл 8 кусками параллельно: 17 с -> <1 с."""
    url = subprocess.run([*YT, "-f", "ba/b", "-g", f"https://www.youtube.com/shorts/{vid}"],
                         check=True, capture_output=True, text=True).stdout.split()[0]
    try:
        return fetch_parallel(url, d)
    except Exception as e:  # HLS-плейлист, 403 и т.п. — пусть yt-dlp качает сам, медленно
        print(f"{vid}: быстрая загрузка не вышла ({e}), качаю через yt-dlp", flush=True)
        subprocess.run([*YT, "-f", "ba/b", "-o", str(d / "audio.%(ext)s"), f"https://www.youtube.com/shorts/{vid}"],
                       check=True, capture_output=True)
        return next(d.glob("audio.*"))


def fetch_parallel(url, d):
    assert "/videoplayback" in url, "не прямая ссылка"

    def get(a, b):
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Range": f"bytes={a}-{b}"}), timeout=60) as r:
            return r.read(), r.headers.get("Content-Range")
    _, rng = get(0, 0)
    size = int(rng.split("/")[1])
    parts = [(size * i // 8, size * (i + 1) // 8 - 1) for i in range(8)]
    with ThreadPoolExecutor(8) as ex:
        data = b"".join(chunk for chunk, _ in ex.map(lambda p: get(*p), parts))
    assert len(data) == size, f"скачано {len(data)} из {size} байт"
    (d / "audio.media").write_bytes(data)  # формат ffmpeg определит сам
    return d / "audio.media"


def process(vid):
    d = CACHE / vid
    if (d / "clip.json").exists():
        return json.loads((d / "clip.json").read_text())
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    t = time.time()
    audio = fetch_audio(vid, d)
    log = f"{vid}: звук {time.time() - t:.1f}с"
    with whisper_lock:
        check(vid)  # пока ждали очередь, ролик пролистали
        t = time.time()
        lines, lang = transcribe(audio, "small")
    log += f", whisper {time.time() - t:.1f}с"
    t = time.time()
    clip = {"lang": lang, "lines": lines}
    if lines:
        src = json.dumps([l["en"] for l in lines], ensure_ascii=False)
        prompt = (TRANSLATE_PROMPT if lang == "en" else DUB_PROMPT).format(n=len(lines), lines=src, lang=lang)
        check(vid)
        tr = ask_claude(prompt, "haiku")
        assert len(tr) == len(lines), f"перевод вернул {len(tr)} строк вместо {len(lines)}"
        for l, x in zip(lines, tr):
            l.update(en=x["en"], ru=x["ru"])
        if lang != "en":
            tts_all([(l["en"], DUB_VOICE, d / f"en_{i}.mp3", DUB_RATE) for i, l in enumerate(lines) if l["en"]], limit=8)
    (d / "clip.json").write_text(json.dumps(clip, ensure_ascii=False, indent=1))
    print(f"{log}, перевод+озвучка {time.time() - t:.1f}с ({lang}, {len(lines)} строк)", flush=True)
    return clip


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        vid = q.get("id", [""])[0]
        if u.path != "/clip" or not re.fullmatch(r"[\w-]{6,20}", vid):  # id идёт в путь к файлу и в yt-dlp
            return self.send_error(404)
        wanted.clear()
        wanted.update(q.get("want", [vid])[0].split(","))
        try:
            with locks[vid]:
                clip = process(vid)
        except Skipped:
            shutil.rmtree(CACHE / vid, ignore_errors=True)
            print(f"{vid}: пролистали — бросил", flush=True)
            return self.reply(409, {"error": "пролистали"})
        except Exception as e:
            shutil.rmtree(CACHE / vid, ignore_errors=True)
            print(f"✗ {vid}: {e}")
            return self.reply(500, {"error": str(e)[:300]})
        mp3 = [CACHE / vid / f"en_{i}.mp3" for i in range(len(clip["lines"]))]
        # звук отдаём прямо в JSON: так расширению не нужен доступ к localhost со страницы YouTube
        self.reply(200, {**clip, "audio": [base64.b64encode(p.read_bytes()).decode() if p.exists() else None for p in mp3]})

    def reply(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        try:
            self.end_headers()
            self.wfile.write(body)
        except BrokenPipeError:  # вкладку закрыли или ролик пролистали — ответ уже не нужен
            pass


if __name__ == "__main__":
    whisper("small")  # грузим модель сразу, а не на первом ролике
    print("Shorts Learner: http://localhost:8777")
    ThreadingHTTPServer(("127.0.0.1", 8777), Handler).serve_forever()
