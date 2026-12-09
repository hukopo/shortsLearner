# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = ["edge-tts>=7", "mlx-whisper>=0.4"]
# ///
"""Локальный бэкенд расширения extension/: шортс -> субтитры, перевод и английский дубляж.

  uv run server.py        # слушает http://localhost:8777

GET /clip?id=<youtube id>&want=<id,id,...> -> {"lang", "lines": [{start, end, en, ru}], "audio": [base64 mp3 | null]}
Английский шортс: субтитры + русский перевод. Любой другой язык: английский перевод + озвучка каждой строки.
want — текущий шортс и следующие; всё, что выпало из этого окна, сервер бросает. Кэш — cache/<id>/.
"""
import asyncio, base64, collections, json, re, shutil, subprocess, threading, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import edge_tts
import mlx_whisper
import numpy as np

CACHE = Path(__file__).parent / "cache"
WHISPER = "mlx-community/whisper-small-mlx"  # на Apple Silicon ~6x быстрее реального времени; turbo точнее, но вдвое медленнее
DUB_VOICE, DUB_RATE = "en-US-AndrewNeural", "-10%"  # чуть медленнее обычного — для ученика
YT = ["yt-dlp", "--remote-components", "ejs:github", "--no-playlist", "-q", "--no-warnings"]
whisper_lock = threading.Lock()  # один Whisper на всех; качать и переводить можно параллельно
locks = collections.defaultdict(threading.Lock)  # один ролик не обрабатываем дважды
# ponytail: окно одно на весь сервер — две вкладки с шортсами будут сбивать друг другу предзагрузку
wanted = set()

TRANSLATE_PROMPT = """Вот строки английских субтитров (JSON-массив). Для КАЖДОЙ строки, сохраняя порядок и количество,
верни объект {{"en": та же фраза с нормальной пунктуацией и заглавными буквами (слова не менять), "ru": естественный русский перевод с учётом контекста}}.
Ответь ТОЛЬКО JSON-массивом той же длины ({n}).
{lines}"""

DUB_PROMPT = """Вот строки субтитров на языке "{lang}" (JSON-массив). Для КАЖДОЙ строки, сохраняя порядок и количество,
верни объект {{"ru": исходная фраза с нормальной пунктуацией (если язык не русский — русский перевод),
"en": естественный разговорный английский перевод для закадрового дубляжа: простой (уровень B1), не длиннее оригинала}}.
Ответь ТОЛЬКО JSON-массивом той же длины ({n}).
{lines}"""


class Skipped(Exception):
    pass


def check(vid):
    if vid not in wanted:
        raise Skipped(vid)


def ask_claude(prompt):
    """Локальный Claude Code CLI; вытаскиваем JSON из ответа."""
    out = subprocess.run(["claude", "-p", "--model", "haiku"], input=prompt, check=True, capture_output=True, text=True).stdout
    m = re.search(r"[\[{].*[\]}]", out, re.S)
    if not m:
        raise ValueError(f"Claude вернул не JSON: {out[:300]}")
    return json.loads(m.group(0))


def tts_all(jobs, limit=8):
    """jobs: [(text, path)]. Бесплатный нейро-TTS Microsoft (edge-tts); больше ~8 запросов разом сервис рвёт."""
    async def run():
        sem = asyncio.Semaphore(limit)

        async def one(text, path):
            async with sem:
                for attempt in range(4):
                    try:
                        return await edge_tts.Communicate(text, DUB_VOICE, rate=DUB_RATE).save(str(path))
                    except Exception:
                        if attempt == 3:
                            raise
                        await asyncio.sleep(2 * (attempt + 1))
        await asyncio.gather(*(one(*j) for j in jobs))
    asyncio.run(run())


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


def transcribe(path):
    r = mlx_whisper.transcribe(str(path), path_or_hf_repo=WHISPER)
    lines = [{"start": round(s["start"], 2), "end": round(s["end"], 2), "src": s["text"].strip()} for s in r["segments"]]
    return [l for l in lines if l["src"]], r["language"]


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
        lines, lang = transcribe(audio)
    log += f", whisper {time.time() - t:.1f}с"
    t = time.time()
    if lines:
        src = json.dumps([l.pop("src") for l in lines], ensure_ascii=False)
        check(vid)
        tr = ask_claude((TRANSLATE_PROMPT if lang == "en" else DUB_PROMPT).format(n=len(lines), lines=src, lang=lang))
        assert len(tr) == len(lines), f"перевод вернул {len(tr)} строк вместо {len(lines)}"
        for l, x in zip(lines, tr):
            l.update(en=x["en"], ru=x["ru"])
        if lang != "en":
            check(vid)
            tts_all([(l["en"], d / f"en_{i}.mp3") for i, l in enumerate(lines) if l["en"]])
    clip = {"lang": lang, "lines": lines}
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
            print(f"✗ {vid}: {e}", flush=True)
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
        except (BrokenPipeError, ConnectionResetError):  # вкладку закрыли или ролик пролистали — ответ уже не нужен
            pass


if __name__ == "__main__":
    mlx_whisper.transcribe(np.zeros(16000, np.float32), path_or_hf_repo=WHISPER)  # скачать/загрузить модель сразу
    print("Shorts Learner: http://localhost:8777", flush=True)
    ThreadingHTTPServer(("127.0.0.1", 8777), Handler).serve_forever()
