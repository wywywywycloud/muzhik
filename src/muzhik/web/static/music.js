const el = id => document.getElementById(id);
const chatDelivery = document.body.hasAttribute('data-telegram-user') && (
  window.self !== window.top || document.body.hasAttribute('data-telegram-client') ||
  Boolean(window.TelegramWebviewProxy?.postEvent)
);
const trackDownloadLabel = chatDelivery ? 'Получить в Telegram' : 'Скачать';
function labelTrackDownload(button, title) {
  button.textContent = trackDownloadLabel;
  button.title = trackDownloadLabel;
  button.setAttribute('aria-label', trackDownloadLabel + ' ' + title);
}
if (chatDelivery) {
  for (const row of document.querySelectorAll('article.track')) {
    labelTrackDownload(row.querySelector('.download-first'), row.querySelector('.name b').textContent);
  }
  el('batch-download').textContent = 'Получить ZIP в Telegram';
  el('apple-preview').textContent = 'Получить превью Apple Music в Telegram';
}
el('stop').onclick = () => {
  el('audio').replaceChildren();
  el('player').hidden = true;
};
document.addEventListener('click', event => {
  const button = event.target.closest('.play');
  if (!button) return;
  const {id, region, kind, title} = button.dataset;
  const frame = document.createElement('iframe');
  frame.title = title;
  frame.allow = 'autoplay; encrypted-media';
  frame.src = 'https://embed.music.apple.com/' + encodeURIComponent(region) + '/' +
    (kind === 'song' ? 'song/' : 'music-video/') + encodeURIComponent(id);
  el('audio').replaceChildren(frame);
  el('player').hidden = false;
});

const choices = el('choices');
let lookup;
function stopPreviews() {
  for (const audio of choices.querySelectorAll('audio')) audio.pause();
}
choices.addEventListener('close', () => {
  if (choices.open) return;
  lookup?.abort();
  stopPreviews();
  el('choice-list').replaceChildren();
});
el('close-choices').onclick = () => choices.close();
const progressText = {
  searching: 'Ищем записи на YouTube…',
  checking: 'Проверяем совпадения…',
  preparing: 'Готовим аудио…',
  preview_ready: 'Можно слушать. Готовим MP3…',
  first_ready: 'Превью и MP3 готовы.'
};
const finalText = [
  'Для этого трека не удалось подготовить записи YouTube.',
  'Превью · 10 секунд',
  '2 варианта · по 10 секунд'
];
function showVariant(variant) {
  const section = document.createElement('section');
  section.className = 'choice';
  section.dataset.video = variant.id;
  const heading = document.createElement('h3');
  heading.textContent = variant.title;
  const credit = document.createElement('small');
  const labels = {metadata: 'совпали метаданные', audio: 'совпало аудиопревью', review: 'сверьте на слух'};
  credit.textContent = variant.channel + ' · ' + labels[variant.confidence];
  const player = document.createElement('audio');
  player.controls = true;
  player.preload = 'metadata';
  player.src = variant.preview;
  player.addEventListener('play', () => {
    for (const other of choices.querySelectorAll('audio')) if (other !== player) other.pause();
  });
  player.addEventListener('error', () => { credit.textContent = 'Превью недоступно. Откройте варианты заново.'; });
  section.append(heading, credit, player);
  el('choice-list').append(section);
  return section;
}
async function requestLookup(url, signal) {
  while (!signal.aborted) {
    const response = await fetch(url, {signal, cache: 'no-store'});
    if (response.status === 429) {
      await new Promise(resolve => setTimeout(resolve, 2000));
      continue;
    }
    if (!response.ok) {
      const problem = await response.json().catch(() => ({}));
      throw new Error(problem.error || 'Подбор временно недоступен.');
    }
    return response.json();
  }
  signal.throwIfAborted();
}

const mediaOwner = document.body.dataset.telegramUser;
const mediaCacheKey = 'musicdl.ready.v1';
const readyTracks = new Map();
if (mediaOwner) {
  try {
    const saved = JSON.parse(sessionStorage.getItem(mediaCacheKey));
    if (saved?.owner === mediaOwner) for (const [path, choices] of saved.entries) readyTracks.set(path, choices);
  } catch { /* Telegram may disable tab storage. */ }
}
function rememberReady(path, choices) {
  readyTracks.delete(path);
  readyTracks.set(path, choices);
  if (readyTracks.size > 200) readyTracks.delete(readyTracks.keys().next().value);
}
function persistReady() {
  if (mediaOwner) {
    try { sessionStorage.setItem(mediaCacheKey, JSON.stringify({owner:mediaOwner, entries:[...readyTracks]})); }
    catch { /* In-memory caching still works. */ }
  }
}
for (const [path, choices] of Object.entries(JSON.parse(el('ready-tracks')?.textContent || '{}'))) {
  rememberReady(path, choices);
}
persistReady();

async function* lookupProgress(path, signal) {
  if (readyTracks.has(path)) {
    yield {stage:'done', variants:readyTracks.get(path)};
    return;
  }
  const url = new URL(path, location.href);
  url.searchParams.set('progress', '1');
  while (!signal.aborted) {
    const result = await requestLookup(url, signal);
    if (result.stage === 'done' && result.variants.length) { rememberReady(path, result.variants); persistReady(); }
    yield result;
    if (result.stage === 'done') return;
    url.searchParams.set('after', result.stage);
    url.searchParams.set('after_video', result.variants[0]?.id || '');
  }
}

function updateVariant(section, variant, index) {
  section.querySelector('audio').setAttribute('aria-label', 'Превью варианта ' + index);
  let download = section.querySelector('.download');
  if (!variant.download) {
    download?.remove();
    return;
  }
  if (!download) {
    download = document.createElement('a');
    download.className = 'download';
    download.download = '';
    download.textContent = chatDelivery ? trackDownloadLabel : 'Скачать MP3';
    section.append(download);
  }
  download.href = variant.download;
  download.setAttribute('aria-label', chatDelivery ? trackDownloadLabel + ' · вариант ' + index : 'Скачать вариант ' + index);
}
document.addEventListener('click', async event => {
  const button = event.target.closest('.variants');
  if (!button) return;
  lookup?.abort();
  const controller = new AbortController();
  lookup = controller;
  el('stop').click();
  el('choice-title').textContent = button.dataset.title;
  el('delivery-status').textContent = '';
  el('apple-preview').href = button.dataset.applePreview;
  el('choice-list').replaceChildren();
  const status = el('choice-status');
  status.textContent = progressText.searching;
  status.dataset.stage = 'searching';
  choices.showModal();
  const shown = new Map();
  try {
    for await (const {stage, variants} of lookupProgress(button.dataset.url, controller.signal)) {
      if (!choices.open || controller.signal.aborted) return;
      for (const [id, section] of shown) {
        if (!variants.some(variant => variant.id === id)) {
          section.querySelector('audio').pause();
          section.remove();
          shown.delete(id);
        }
      }
      variants.forEach((variant, index) => {
        if (!shown.has(variant.id)) shown.set(variant.id, showVariant(variant));
        updateVariant(shown.get(variant.id), variant, index + 1);
      });
      const pending = stage !== 'done';
      const nextText = pending ? progressText[stage] : finalText[shown.size];
      if (status.textContent !== nextText) status.textContent = nextText;
      status.dataset.stage = pending ? stage : 'done';
      if (!pending) return;
    }
  } catch (error) {
    if (choices.open && !controller.signal.aborted) {
      status.textContent = error.message;
      status.dataset.stage = 'error';
    }
  }
});
const firstDownloads = new Map(Array.from(readyTracks, ([path, choices]) => [path, choices[0]]));
let pageRequests = new AbortController();

function updatePageMedia(ready = {}) {
  pageRequests.abort();
  pageRequests = new AbortController();
  for (const [path, choices] of Object.entries(ready)) {
    rememberReady(path, choices);
    firstDownloads.set(path, choices[0]);
  }
  if (Object.keys(ready).length) persistReady();
  if (chatDelivery) {
    for (const row of document.querySelectorAll('article.track')) {
      labelTrackDownload(row.querySelector('.download-first'), row.querySelector('.name b').textContent);
    }
  }
  preparePage(pageRequests.signal);
}

async function preparePage(signal) {
  const paths = new Set([...document.querySelectorAll('.download-first')].map(button => button.dataset.url));
  for (const path of paths) {
    if (signal.aborted) return;
    if (firstDownloads.has(path)) continue;
    const url = new URL(path, location.href);
    url.searchParams.set('background', '1');
    try {
      const {variants, stage} = await requestLookup(url, signal);
      if (stage === 'done' && variants.length) { rememberReady(path, variants); persistReady(); }
      if (variants[0]?.download) firstDownloads.set(path, variants[0]);
    } catch {
      // Continue with the other songs. An explicit click can retry this one.
    }
  }
}

async function firstVariant(path, signal) {
  if (firstDownloads.has(path)) return firstDownloads.get(path);
  for await (const {variants} of lookupProgress(path, signal)) {
    if (variants[0]?.download) {
      firstDownloads.set(path, variants[0]);
      return variants[0];
    }
  }
  throw new Error('Для этого трека не удалось подготовить MP3.');
}

async function downloadFile(href, name = '') {
  if (chatDelivery) {
    const response = await fetch(href, {
      method: 'POST', mode: 'same-origin', headers: {'X-Muzhik-Delivery': 'telegram'}
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok || result.ok !== true) {
      throw new Error(result.error || 'Не удалось отправить файл в Telegram.');
    }
    if (!new URL(href, location.href).pathname.startsWith('/preview/')) libraryChanged();
    return;
  }
  libraryChanged(false);
  const link = document.createElement('a');
  link.href = href;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
}

choices.addEventListener('click', async event => {
  const link = event.target.closest('a[download]');
  if (!link) return;
  if (!chatDelivery) {
    if (link.classList.contains('download')) libraryChanged(false);
    return;
  }
  event.preventDefault();
  if (link.getAttribute('aria-busy') === 'true') return;
  link.setAttribute('aria-busy', 'true');
  const status = el('delivery-status');
  const opened = lookup;
  status.textContent = 'Отправляем в чат…';
  try {
    await downloadFile(link.href);
    if (choices.open && lookup === opened) status.textContent = 'Файл отправлен в чат с ботом.';
  } catch (error) {
    if (choices.open && lookup === opened) status.textContent = error.message;
  } finally {
    link.removeAttribute('aria-busy');
  }
});

document.addEventListener('click', async event => {
  const button = event.target.closest('.download-first');
  if (!button) return;
  const path = button.dataset.url;
  const signal = pageRequests.signal;
  const row = button.closest('article');
  let message = row.querySelector('.download-status');
  if (!message) {
    message = document.createElement('small');
    message.className = 'download-status';
    message.setAttribute('role', 'status');
    row.append(message);
  }
  message.classList.remove('download-error');
  message.textContent = 'Готовим MP3…';
  button.disabled = true;
  try {
    button.setAttribute('aria-busy', 'true');
    if (!firstDownloads.has(path)) button.title = 'Готовим MP3…';
    const variant = await firstVariant(path, signal);
    signal.throwIfAborted();
    if (chatDelivery) message.textContent = 'Отправляем в Telegram…';
    await downloadFile(variant.download);
    message.textContent = chatDelivery ? 'Отправлено в чат с ботом' : 'Загрузка началась';
    if (chatDelivery) notify('Файл отправлен в чат с ботом.');
  } catch (error) {
    if (!signal.aborted) {
      message.classList.add('download-error');
      message.textContent = error.message;

    }
  } finally {
    button.disabled = false;
    button.removeAttribute('aria-busy');
    button.title = trackDownloadLabel;
  }
});

preparePage(pageRequests.signal);
window.addEventListener('pagehide', () => {
  pageRequests.abort();
  lookup?.abort();
  if (choices.open) choices.close();
});
window.addEventListener('pageshow', event => {
  if (event.persisted) {
    pageRequests = new AbortController();
    if (document.body.dataset.view === 'search') preparePage(pageRequests.signal);
  }
});
