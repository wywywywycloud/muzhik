const config = JSON.parse(document.querySelector('#config').textContent);
const el = id => document.getElementById(id);
let kit, sdk;
const savedToken = config.developerToken || sessionStorage.getItem('musicdl-app-token');
if (savedToken && el('token')) el('token').value = savedToken;
el('settings').onclick = () => el('prefs').showModal();

function loadSDK() {
  if (window.MusicKit) return Promise.resolve();
  if (!sdk) sdk = new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = 'https://js-cdn.music.apple.com/musickit/v3/musickit.js';
    document.addEventListener('musickitloaded', resolve, {once:true});
    script.onerror = () => { sdk = null; reject(new Error('Не удалось загрузить MusicKit.')); };
    document.head.append(script);
  });
  return sdk;
}
function accountState() {
  const active = Boolean(kit?.isAuthorized);
  el('status').textContent = active ? 'Apple Music подключён' : 'Гостевой режим';
  el('login').hidden = active;
  el('logout').hidden = !active;
}
async function configure(token) {
  await loadSDK();
  await MusicKit.configure({developerToken:token, app:{name:'musicdl', build:'1.0'}});
  kit = MusicKit.getInstance();
}
el('login').onclick = async () => {
  const token = config.developerToken || el('token').value.trim();
  if (!token) { el('status').textContent = 'Для входа нужен Developer Token приложения.'; return; }
  el('login').disabled = true;
  try {
    if (!kit) await configure(token);
    await kit.authorize();
    if (!config.developerToken) sessionStorage.setItem('musicdl-app-token', token);
    accountState();
  } catch { el('status').textContent = 'Вход не завершён. Проверьте токен приложения и разрешение на всплывающее окно.'; }
  finally { el('login').disabled = false; }
};
el('logout').onclick = async () => {
  try { await kit.stop(); await kit.unauthorize(); accountState(); }
  catch { el('status').textContent = 'Не удалось завершить выход.'; }
};
if (savedToken) configure(savedToken).then(accountState).catch(() => {
  el('status').textContent = 'Не удалось настроить MusicKit.';
});
el('stop').onclick = () => {
  if (kit?.isAuthorized) kit.stop();
  el('audio').replaceChildren(); el('player').hidden = true;
};
for (const button of document.querySelectorAll('.play')) button.onclick = async () => {
  const {id, kind, title} = button.dataset;
  el('audio').replaceChildren(); el('player').hidden = false;
  if (kit?.isAuthorized) {
    try { await kit.setQueue({[kind === 'song' ? 'song' : 'musicVideo']:id}); await kit.play(); el('audio').textContent = title; }
    catch { el('audio').textContent = 'Воспроизведение недоступно.'; }
  } else {
    const frame = document.createElement('iframe');
    frame.title = title;
    frame.allow = 'autoplay; encrypted-media';
    frame.src = 'https://embed.music.apple.com/' + encodeURIComponent(config.region) + '/' +
      (kind === 'song' ? 'song/' : 'music-video/') + encodeURIComponent(id);
    el('audio').append(frame);
  }
};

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
  preparing: 'Готовим аудио для превью и скачивания…',
  preview_ready: 'Можно слушать. Готовим MP3…',
  first_ready: 'Превью и MP3 готовы.'
};
const finalText = [
  'Для этого трека не удалось подготовить записи YouTube.',
  'Доступен один вариант. Превью — 10 секунд.',
  'Два варианта. Превью каждого — 10 секунд.'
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

async function* lookupProgress(path, signal) {
  const url = new URL(path, location.href);
  url.searchParams.set('progress', '1');
  while (!signal.aborted) {
    const result = await requestLookup(url, signal);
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
    download.textContent = 'Скачать MP3';
    section.append(download);
  }
  download.href = variant.download;
  download.setAttribute('aria-label', 'Скачать вариант ' + index);
}
for (const button of document.querySelectorAll('.variants')) button.onclick = async () => {
  lookup?.abort();
  const controller = new AbortController();
  lookup = controller;
  el('stop').click();
  el('choice-title').textContent = button.dataset.title;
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
};

const downloadButtons = [...document.querySelectorAll('.download-first')];
const firstDownloads = new Map();
let pageRequests = new AbortController();

async function preparePage(signal) {
  const paths = new Set(downloadButtons.map(button => button.dataset.url));
  for (const path of paths) {
    if (signal.aborted) return;
    if (firstDownloads.has(path)) continue;
    const url = new URL(path, location.href);
    url.searchParams.set('background', '1');
    try {
      const {variants} = await requestLookup(url, signal);
      if (variants[0]?.download) firstDownloads.set(path, variants[0].download);
    } catch {
      // Continue with the other songs. An explicit click can retry this one.
    }
  }
}

for (const button of downloadButtons) button.onclick = async () => {
  const path = button.dataset.url;
  const signal = pageRequests.signal;
  const name = button.closest('article').querySelector('.name');
  name.querySelector('.download-error')?.remove();
  button.disabled = true;
  try {
    let href = firstDownloads.get(path);
    if (!href) {
      button.textContent = 'Готовим…';
      for await (const {variants} of lookupProgress(path, signal)) {
        href = variants[0]?.download;
        if (href) break;
      }
    }
    if (signal.aborted) return;
    if (!href) throw new Error('Для этого трека не удалось подготовить MP3.');
    firstDownloads.set(path, href);
    const link = document.createElement('a');
    link.href = href;
    link.download = '';
    document.body.append(link);
    link.click();
    link.remove();
  } catch (error) {
    if (!signal.aborted) {
      const message = document.createElement('small');
      message.className = 'download-error';
      message.setAttribute('role', 'status');
      message.textContent = error.message;
      name.append(message);
    }
  } finally {
    button.disabled = false;
    button.textContent = 'Скачать';
  }
};

preparePage(pageRequests.signal);
window.addEventListener('pagehide', () => {
  pageRequests.abort();
  lookup?.abort();
  if (choices.open) choices.close();
});
window.addEventListener('pageshow', event => {
  if (event.persisted) {
    pageRequests = new AbortController();
    preparePage(pageRequests.signal);
  }
});
