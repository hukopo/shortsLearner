// Поверх YouTube Shorts: английские субтитры, наведение — пауза и перевод.
// Шортс не на английском — английский дубляж построчно (оригинал тихо под ним), как в index.html.
// innerHTML не используем: YouTube требует Trusted Types и роняет такие присваивания.
const DUCK = 0; // под дубляжом оригинал глушим полностью, иначе русский голос мешает
const AHEAD = 3; // сколько следующих шортсов переводить заранее
let seq = []; // очередь YouTube в порядке показа (присылает hook.js), YouTube её перестраивает на ходу
const asked = new Set(); // что уже отдали серверу
let dubOn = localStorage.slDub !== "0", slow = localStorage.slSlow === "1", showRu = localStorage.slRu === "1", cur = null;

const css = document.createElement("style");
css.textContent = `
#sl-pill { position: fixed; top: 70px; left: 50%; transform: translateX(-50%); z-index: 9999; border: 0; border-radius: 99px;
  padding: 6px 14px; font: 600 14px system-ui; color: #fff; background: rgba(0,0,0,.7); pointer-events: none; }
#sl-bar { position: fixed; z-index: 9999; display: flex; gap: 6px; justify-content: center; flex-wrap: wrap; }
#sl-bar button { border: 0; border-radius: 99px; padding: 7px 12px; font: 600 14px system-ui; color: #fff;
  background: rgba(0,0,0,.65); backdrop-filter: blur(8px); cursor: pointer; }
#sl-bar button[aria-pressed="true"] { background: #fff; color: #000; }
#sl-sub { position: fixed; z-index: 9999; text-align: center; padding: 8px 12px; border-radius: 14px; font: 700 22px/1.3 system-ui;
  color: #fff; text-shadow: 0 2px 6px #000, 0 0 2px #000; cursor: help; }
#sl-sub:hover { background: rgba(20,20,28,.88); }
#sl-sub span { display: none; margin-top: 6px; font-size: 18px; color: #ffd65a; }
#sl-sub:hover span, #sl-sub.ru span { display: block; }
#sl-sub:empty, #sl-sub.empty { display: none; }`;
const pill = Object.assign(document.createElement("div"), { id: "sl-pill" });
const bar = Object.assign(document.createElement("div"), { id: "sl-bar" });
const sub = Object.assign(document.createElement("div"), { id: "sl-sub" });
const subEn = document.createElement("b"), subRu = document.createElement("span");
sub.append(subEn, subRu);

const video = () => document.querySelector("#shorts-player video");
const dubbing = s => dubOn && s?.clip && s.clip.lang !== "en" && s.audio.some(Boolean);
const lineAt = (lines, t) => lines.findLastIndex(l => l.start <= t + 0.05);

function status() {
  const c = cur?.clip;
  pill.textContent = !cur ? "" : cur.error ? `⚠️ ${cur.error}` : !c ? `⏳ перевожу… ${Math.round((Date.now() - cur.t0) / 1000)} с`
    : !c.lines.length ? "🤐 речи нет" : c.lang === "en" ? "🇬🇧 оригинал + субтитры"
    : dubOn ? `🇬🇧 дубляж (${c.lang})` : `оригинал (${c.lang})`;
  pill.style.display = bar.style.display = cur ? "" : "none";
}

function unduck(s) {
  if (!s) return;
  s.dub.pause(); s.played = -1; s.waiting = false;
  const v = video();
  if (s.ducked && v) v.volume = s.vol;
  s.ducked = false;
}

const ahead = () => { const i = seq.indexOf(cur?.id); return i < 0 ? [] : seq.slice(i + 1, i + 1 + AHEAD); };
const want = () => [cur.id, ...ahead()].join(","); // сервер бросает всё, что не в этом окне
function prefetch() {
  for (const id of ahead())
    if (!asked.has(id)) { asked.add(id); chrome.runtime.sendMessage({ id, want: want(), prefetch: true }); }
}
addEventListener("message", e => {
  if (e.source !== window || !Array.isArray(e.data?.slSeq)) return;
  seq = e.data.slSeq.filter(id => /^[\w-]{11}$/.test(id));
  prefetch();
});

function load(id) {
  unduck(cur);

  const s = cur = { id, clip: null, audio: [], dub: new Audio(), played: -1, waiting: false, last: 0, ducked: false, hover: false, t0: Date.now() };
  s.dub.onended = () => { if (s.waiting && cur === s && !s.hover) { s.waiting = false; video()?.play(); } };
  status();
  prefetch();
  chrome.runtime.sendMessage({ id, want: want() }, r => {
    if (cur !== s) return;
    if (!r || r.error) s.error = r?.error || "нет ответа";
    else {
      s.clip = r;
      s.audio = r.audio.map(a => a && `data:audio/mpeg;base64,${a}`);
      if (dubbing(s) && video()) video().currentTime = 0; // перевод готов — смотрим с начала уже с дубляжом
    }
    status();
  });
}

function renderBar() {
  const btn = (text, on, onclick) => {
    const b = Object.assign(document.createElement("button"), { textContent: text, onclick });
    if (on !== null) b.setAttribute("aria-pressed", on);
    return b;
  };
  bar.replaceChildren(
    ...Object.entries(ACTIONS).map(([key, [label, on, fn]]) => btn(`${label} · ${key.toUpperCase()}`, on(), () => { fn(); renderBar(); })));
}
// клавиша -> [надпись, включено ли (null — просто кнопка), действие]; буквы не заняты плеером YouTube
const ACTIONS = {
  d: ["🇬🇧 Дубляж", () => dubOn, () => { dubOn = !dubOn; localStorage.slDub = dubOn ? "1" : "0"; unduck(cur); status(); }],
  t: ["🇷🇺 Перевод", () => showRu, () => { showRu = !showRu; localStorage.slRu = showRu ? "1" : "0"; }],
  s: ["🐢 0.75×", () => slow, () => { slow = !slow; localStorage.slSlow = slow ? "1" : "0"; }],
  r: ["⟲ Фраза", () => null, () => { // повторить текущую фразу (вместе с дубляжом)
    const v = video(), lines = cur?.clip?.lines;
    if (!v || !lines) return;
    v.currentTime = lines[Math.max(0, lineAt(lines, v.currentTime))]?.start ?? 0;
    cur.dub.pause(); cur.played = -1; cur.waiting = false; cur.last = 0; v.play();
  }],
};
addEventListener("keydown", e => {
  const a = cur && !e.ctrlKey && !e.metaKey && !e.altKey && ACTIONS[e.code.replace("Key", "").toLowerCase()]; // code — работает и в русской раскладке
  if (!a || e.target.closest?.("input, textarea, [contenteditable]")) return;
  e.preventDefault(); e.stopPropagation();
  a[2](); renderBar();
}, true);
renderBar();
sub.onmouseenter = () => { if (!cur) return; cur.hover = true; video()?.pause(); cur.dub.pause(); };
sub.onmouseleave = () => {
  if (!cur) return;
  cur.hover = false;
  if (cur.dub.src && cur.dub.currentTime && !cur.dub.ended) cur.dub.play();
  if (!cur.waiting) video()?.play();
};

function tick() {
  const id = location.pathname.match(/^\/shorts\/([\w-]{11})/)?.[1];
  if (id !== cur?.id) { if (id) load(id); else { unduck(cur); cur = null; status(); } }
  if (!pill.isConnected && document.body) document.body.append(css, pill, sub, bar);
  const s = cur, v = video(), lines = s?.clip?.lines;
  if (s && !s.clip && !s.error) status(); // тикающий счётчик секунд
  sub.classList.add("empty");
  sub.classList.toggle("ru", showRu);
  if (v) {
    const r = v.getBoundingClientRect(), below = r.bottom + 46 < innerHeight; // влезает под видео — под ним, иначе внизу на видео
    Object.assign(bar.style, { left: `${r.left}px`, width: `${r.width}px`, top: `${below ? r.bottom + 8 : r.bottom - 120}px` });
    if (v.playbackRate !== (slow ? 0.75 : 1)) v.playbackRate = slow ? 0.75 : 1; // YouTube сбрасывает скорость на новом ролике
  }
  if (lines && v) {
    const t = v.currentTime;
    if (t < s.last - 0.5) { s.dub.pause(); s.played = -1; s.waiting = false; } // пошло по кругу
    s.last = t;
    const i = lineAt(lines, t), l = lines[i];
    if (l && (t <= l.end + 0.4 || s.hover)) {
      subEn.textContent = l.en; subRu.textContent = l.ru;
      const r = v.getBoundingClientRect();
      Object.assign(sub.style, { left: `${r.left + 12}px`, width: `${r.width - 24}px`, bottom: `${innerHeight - r.bottom + r.height * 0.18}px` });
      sub.classList.remove("empty");
    }
    if (dubbing(s)) {
      if (!s.ducked) { s.vol = v.volume; s.ducked = true; }
      if (v.volume !== DUCK) v.volume = DUCK; // плеер YouTube возвращает свою громкость
      if (i >= 0 && i !== s.played && !v.paused && s.audio[i]) {
        s.played = i; s.dub.src = s.audio[i]; s.dub.play().catch(() => {});
      }
      // английская фраза длиннее оригинала — придерживаем видео, пока диктор не договорит
      const next = lines[s.played + 1];
      if (!s.dub.paused && !s.dub.ended && next && t >= next.start - 0.05 && !v.paused) { s.waiting = true; v.pause(); }
    }
  }
  requestAnimationFrame(tick);
}
requestAnimationFrame(tick);
