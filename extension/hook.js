// Работает в мире страницы: читаем очередь шортсов, которую YouTube уже загрузил, и отдаём ID в content.js для предзагрузки.
// ponytail: внутреннее поле Polymer-компонента YouTube — переименуют, и предзагрузка молча выключится (остальное работает).
setInterval(() => {
  const seq = document.querySelector("ytd-shorts")?.__data?.shortsProcessedSequence;
  if (!Array.isArray(seq)) return;
  const ids = seq.map(x => JSON.stringify(x).match(/"videoId":"([\w-]{11})"/)?.[1]).filter(Boolean);
  window.postMessage({ slSeq: ids }, location.origin);
}, 2000);
