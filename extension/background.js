// Ходим к localhost отсюда, а не со страницы YouTube: так нет CORS и запросов «публичный сайт → локальная сеть»
chrome.runtime.onMessage.addListener(({ id, want, prefetch }, _, reply) => {
  const url = `http://localhost:8777/clip?id=${encodeURIComponent(id)}&want=${encodeURIComponent(want)}`;
  if (prefetch) return void fetch(url).catch(() => {}); // сервер просто положит в кэш
  fetch(url, { signal: AbortSignal.timeout(180000) })
    .then(r => r.json())
    .then(reply, e => reply({ error: e.name === "TimeoutError" ? "не дождался 3 мин — смотри лог server.py"
                                                              : "сервер не отвечает — запусти: uv run server.py" }));
  return true; // ответ придёт асинхронно
});
