# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = ["edge-tts>=7", "pillow>=11", "faster-whisper>=1.1"]
# ///
"""Конвейер коротких видео для изучения английского.

  uv run pipeline.py gen "в кофейне" "знакомство" ...   # сгенерировать ролики по темам
  uv run pipeline.py yt URL [URL ...]                    # YouTube-шортсы / TikTok / всё, что качает yt-dlp
                                                         # (ссылка на канал …/@name/shorts = 5 последних)
  uv run pipeline.py auto 30                             # Claude сам придумает 30 новых тем и соберёт ролики
  uv run pipeline.py yt                                  # без ссылок — берёт каналы из sources.txt
  uv run pipeline.py feed                                # пересобрать content/feed.json

Каждый ролик кладётся в content/clips/<id>/: video.mp4 (чистое видео для приложения),
export.mp4 (с вшитыми субтитрами EN+RU — для публикации), ru_<голос>_<n>.mp3 (русская озвучка
построчно) и clip.json (строки с таймингами EN/RU).
"""
import asyncio, functools, hashlib, json, random, re, shutil, subprocess, sys, urllib.parse, urllib.request
from pathlib import Path

import edge_tts
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).parent
CLIPS = ROOT / "content" / "clips"
W, H = 720, 1280
EN_VOICE, EN_RATE = "en-US-AndrewNeural", "-20%"  # медленный тёплый голос для старта
RU_VOICES = {  # ключ -> голос edge-tts (бесплатный нейро-TTS Microsoft, без ключа).
    # ru-RU-* (Дмитрий/Светлана) сервис сейчас не отдаёт — берём многоязычные, они чисто говорят по-русски.
    "andrew": "en-US-AndrewMultilingualNeural",  # тёплый мужской, «дикторский»
    "brian": "en-US-BrianMultilingualNeural",    # мягкий мужской, разговорный
    "ava": "en-US-AvaMultilingualNeural",        # женский
}
FONT_B = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"
FONT = "/System/Library/Fonts/Supplemental/Arial.ttf"


def sh(*cmd):
    subprocess.run([str(c) for c in cmd], check=True, capture_output=True)


def duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         check=True, capture_output=True, text=True).stdout
    return float(out)


def ask_claude(prompt, model="sonnet"):
    """Зовём локальный Claude Code CLI и вытаскиваем JSON из ответа."""
    out = subprocess.run(["claude", "-p", "--model", model], input=prompt, check=True,
                         capture_output=True, text=True).stdout
    m = re.search(r"[\[{].*[\]}]", out, re.S)
    if not m:
        raise ValueError(f"Claude вернул не JSON: {out[:300]}")
    return json.loads(m.group(0))


def tts_all(jobs, limit=3):
    """jobs: [(text, voice, path, rate)]. По умолчанию не больше 3 запросов разом — сервис рвёт соединения."""
    async def run():
        sem = asyncio.Semaphore(limit)

        async def one(text, voice, path, rate):
            async with sem:
                for attempt in range(4):
                    try:
                        return await edge_tts.Communicate(text, voice, rate=rate).save(str(path))
                    except Exception:
                        if attempt == 3:
                            raise
                        await asyncio.sleep(2 * (attempt + 1))
        await asyncio.gather(*(one(*j) for j in jobs))
    asyncio.run(run())


def ru_jobs(lines, d):
    return [(l["ru"], v, d / f"ru_{k}_{i}.mp3", "+0%") for k, v in RU_VOICES.items() for i, l in enumerate(lines) if l["ru"]]


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "clip"


# ---------- генерация ----------

SCRIPT_PROMPT = """Ты автор коротких обучающих видео (как TikTok) для русскоязычного новичка, уровень A1.
Тема: {topic}
Напиши мини-историю из 6-8 коротких предложений на очень простом английском (3-9 слов, Present Simple/Continuous,
частотная лексика, одна полезная разговорная фраза в центре истории). Первая строка — цепляющий хук.
Ответь ТОЛЬКО JSON без пояснений:
{{"title": "короткий заголовок на английском", "title_ru": "заголовок по-русски",
 "key_phrase": "главная фраза ролика", "lines": [{{"en": "...", "ru": "естественный перевод", "image_query": "2-3 english words for a stock photo of this scene"}}]}}"""


def fetch_image(query, path):
    """Фото под сцену из Openverse (CC-лицензии, без ключа). Нет фото — градиент."""
    url = "https://api.openverse.org/v1/images/?" + urllib.parse.urlencode(
        {"q": query, "page_size": 8, "aspect_ratio": "tall", "mature": "false"})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "shorts-learner-poc"}), timeout=20) as r:
            results = json.load(r)["results"]
        for res in results:
            try:
                req = urllib.request.Request(res["url"], headers={"User-Agent": "shorts-learner-poc"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    path.write_bytes(r.read())
                Image.open(path).verify()
                return f'"{res["title"]}" by {res["creator"]} ({res["license"].upper()} {res["license_version"]}) {res["foreign_landing_url"]}'
            except Exception:
                continue  # битая ссылка — пробуем следующее фото
    except Exception as e:
        print(f"  openverse: {e}", file=sys.stderr)
    a, b = (tuple(random.randint(30, 140) for _ in range(3)) for _ in range(2))
    img = Image.new("RGB", (1, 2))
    img.putpixel((0, 0), a), img.putpixel((0, 1), b)
    img.resize((W, H), Image.BILINEAR).save(path, "PNG")
    return None


def cover(src, dst, w, h):
    img = Image.open(src).convert("RGB")
    s = max(w / img.width, h / img.height)
    img = img.resize((round(img.width * s), round(img.height * s)), Image.LANCZOS)
    l, t = (img.width - w) // 2, (img.height - h) // 2
    img.crop((l, t, l + w, t + h)).save(dst, quality=92)


def wrap(draw, text, font, maxw):
    lines, cur = [], ""
    for word in text.split():
        test = f"{cur} {word}".strip()
        if draw.textlength(test, font=font) <= maxw or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = word
    return lines + [cur]


def caption_png(en, ru, path):
    """Прозрачная плашка с субтитрами для export.mp4 (в ffmpeg нет drawtext/libass)."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    fe, fr = ImageFont.truetype(FONT_B, 54), ImageFont.truetype(FONT, 36)
    en_l, ru_l = wrap(d, en, fe, W - 80), wrap(d, ru, fr, W - 80)
    y = H - 330 - 64 * len(en_l)
    d.rounded_rectangle((24, y - 24, W - 24, y + 64 * len(en_l) + 46 * len(ru_l) + 24), 28, fill=(0, 0, 0, 150))
    for l in en_l:
        d.text((W / 2, y), l, font=fe, fill="white", anchor="mt")
        y += 64
    y += 8
    for l in ru_l:
        d.text((W / 2, y), l, font=fr, fill=(255, 214, 90), anchor="mt")
        y += 46
    img.save(path)


def gen(topic):
    print(f"▶ {topic}: пишу сценарий…")
    s = ask_claude(SCRIPT_PROMPT.format(topic=topic))
    d = CLIPS / f"gen-{slug(s['title'])}-{hashlib.md5(topic.encode()).hexdigest()[:4]}"  # одинаковые заголовки не затирают друг друга
    shutil.rmtree(d, ignore_errors=True)
    tmp = d / "tmp"
    tmp.mkdir(parents=True)

    print("  озвучка…")
    tts_all([(l["en"], EN_VOICE, tmp / f"en_{i}.mp3", EN_RATE) for i, l in enumerate(s["lines"])] + ru_jobs(s["lines"], d))

    print("  картинки и рендер…")
    t, lines, credits, segs = 0.0, [], [], []
    for i, l in enumerate(s["lines"]):
        raw, bg, cap = tmp / f"raw_{i}", tmp / f"bg_{i}.jpg", tmp / f"cap_{i}.png"
        if (c := fetch_image(l["image_query"], raw)):
            credits.append(c)
        cover(raw, bg, W * 2, H * 2)  # с запасом под плавный зум
        caption_png(l["en"], l["ru"], cap)
        dur = duration(tmp / f"en_{i}.mp3") + 0.8
        fr = round(dur * 30)
        zoom = f"zoompan=z='1+0.12*on/{fr}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d={fr}:s={W}x{H}:fps=30"
        enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100", "-ac", "1", "-t", f"{dur:.3f}"]
        sh("ffmpeg", "-y", "-i", bg, "-i", tmp / f"en_{i}.mp3", "-i", cap, "-filter_complex",
           f"[0]{zoom},split[v1][v];[v][2]overlay[vb];[1]apad,asplit[a1][a2]",
           "-map", "[v1]", "-map", "[a1]", *enc, tmp / f"seg_{i}.mp4",
           "-map", "[vb]", "-map", "[a2]", *enc, tmp / f"segb_{i}.mp4")
        segs.append(i)
        lines.append({"start": round(t + 0.15, 2), "end": round(t + dur - 0.5, 2), "en": l["en"], "ru": l["ru"]})
        t += dur

    for name, pre in (("video.mp4", "seg"), ("export.mp4", "segb")):
        (tmp / f"{pre}.txt").write_text("".join(f"file '{pre}_{i}.mp4'\n" for i in segs))
        sh("ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", tmp / f"{pre}.txt", "-c", "copy", "-movflags", "+faststart", d / name)
    shutil.rmtree(tmp)
    meta = {"title": s["title"], "title_ru": s["title_ru"], "key_phrase": s.get("key_phrase"), "source": "generated",
            "topic": topic, "lines": lines, "credits": credits}
    (d / "clip.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    print(f"  ✓ {d}")


# ---------- YouTube ----------

@functools.cache
def whisper(model):
    from faster_whisper import WhisperModel
    try:  # видеокарта Mac: в ~2.5 раза быстрее процессора (бэкенд пока экспериментальный)
        return WhisperModel(model, device="mps", compute_type="float16")
    except Exception:
        return WhisperModel(model, device="cpu", compute_type="int8")


def transcribe(path, model="small.en"):
    """Речь -> (строки с таймингами, язык). Локальный Whisper: субтитры YouTube часто режет 429, а у TikTok их нет."""
    import numpy as np
    # звук отдаём массивом: встроенный декодер faster-whisper ломается на свежих версиях PyAV
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                         check=True, capture_output=True).stdout
    audio = np.frombuffer(pcm, np.float32)
    segs, info = whisper(model).transcribe(audio, vad_filter=True)
    return [{"start": round(x.start, 2), "end": round(x.end, 2), "en": x.text.strip()} for x in segs if x.text.strip()], info.language


TRANSLATE_PROMPT = """Вот строки английских субтитров (JSON-массив). Для КАЖДОЙ строки, сохраняя порядок и количество,
верни объект {{"en": та же фраза с нормальной пунктуацией и заглавными буквами (слова не менять), "ru": естественный русский перевод с учётом контекста}}.
Ответь ТОЛЬКО JSON-массивом той же длины ({n}).
{lines}"""


YT = ["yt-dlp", "--remote-components", "ejs:github", "--no-playlist", "-q", "--no-warnings"]


def yt_expand(url, n=5):
    """Канал (@name/shorts) или плейлист -> последние n роликов; одиночная ссылка как есть."""
    if "/@" not in url and "list=" not in url:
        return [url]
    out = subprocess.run([*YT, "--yes-playlist", "--flat-playlist", "--playlist-end", str(n), "--print", "url", url],
                         check=True, capture_output=True, text=True).stdout
    return out.split()


def yt(url):
    print(f"▶ {url}")
    info = json.loads(subprocess.run([*YT, "-J", url], check=True, capture_output=True, text=True).stdout)
    d = CLIPS / f"{slug(info['extractor_key'])}-{info['id']}"
    if (d / "clip.json").exists():
        print("  уже есть — пропускаю")
        return
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    sh(*YT, "-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b", "--merge-output-format", "mp4",
       "-o", str(d / "video.%(ext)s"), url)
    print("  распознаю речь…")
    lines, _ = transcribe(d / "video.mp4")
    if not lines:
        shutil.rmtree(d)
        print("  ✗ речи не нашлось — пропускаю")
        return
    print(f"  перевод {len(lines)} строк…")
    tr = ask_claude(TRANSLATE_PROMPT.format(n=len(lines), lines=json.dumps([l["en"] for l in lines], ensure_ascii=False)))
    assert len(tr) == len(lines), f"перевод вернул {len(tr)} строк вместо {len(lines)}"
    for l, x in zip(lines, tr):
        l.update(en=x["en"], ru=x["ru"])
    tts_all(ru_jobs(lines, d))
    meta = {"title": info["title"], "title_ru": "", "source": info["extractor_key"].lower(), "url": info["webpage_url"],
            "credits": [f"{info.get('channel')} — {info['webpage_url']}"], "lines": lines}
    (d / "clip.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    print(f"  ✓ {d}")


# ---------- лента ----------

def feed():
    clips = []
    for f in sorted(CLIPS.glob("*/clip.json")):
        m = json.loads(f.read_text())
        m["id"] = f.parent.name
        m["voices"] = {k: [(f.parent / f"ru_{k}_{i}.mp3").exists() for i in range(len(m["lines"]))] for k in RU_VOICES}
        clips.append(m)
    random.shuffle(clips)
    (ROOT / "content" / "feed.json").write_text(json.dumps(clips, ensure_ascii=False))
    print(f"feed.json: {len(clips)} роликов")


TOPICS_PROMPT = """Придумай {n} тем для коротких (30 сек) роликов по английскому для русскоязычного новичка (A1→A2):
бытовые ситуации, смешные жизненные истории, путешествия, работа, отношения, еда — от простого к сложному, без повторов.
Уже есть (не повторяй): {have}
Ответь ТОЛЬКО JSON-массивом строк на русском, каждая тема — 3-8 слов."""


def run(fn, a):
    try:
        fn(a)
    except Exception as e:  # один сломанный ролик не валит всю пачку
        print(f"  ✗ {a}: {e}", file=sys.stderr)


if __name__ == "__main__":
    from concurrent.futures import ThreadPoolExecutor
    sys.stdout.reconfigure(line_buffering=True)  # чтобы прогресс был виден в логе сразу
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "auto":
        have = [json.loads(f.read_text()).get("topic") for f in CLIPS.glob("gen-*/clip.json")]
        args = ask_claude(TOPICS_PROMPT.format(n=int(args[0]) if args else 20, have=json.dumps(have, ensure_ascii=False)))
        print("темы:", *args, sep="\n  ")
        cmd = "gen"
    if cmd == "yt":
        src = args or [l.strip() for l in (ROOT / "sources.txt").read_text().splitlines() if l.strip() and not l.startswith("#")]
        args = [u for a in src for u in yt_expand(a)]
    # gen упирается в сеть и ffmpeg — 3 параллельно; yt грузит Whisper — по одному
    with ThreadPoolExecutor(3 if cmd == "gen" else 1) as ex:
        list(ex.map(lambda a: run({"gen": gen, "yt": yt}[cmd], a), args))
    feed()
