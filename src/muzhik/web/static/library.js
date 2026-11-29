const selected = new Map();
const playlistDialog = el('playlist-dialog');
const currentParams = () => new URLSearchParams(location.search);
let pendingBatch;
let pickerTracks = [];
let pickerBusy = false;
let toastTimer;

function statusText(node, text) {
  node.textContent = text;
  node.hidden = !text;
}
function notify(text) {
  clearTimeout(toastTimer);
  statusText(el('notice'), text);
  toastTimer = setTimeout(() => statusText(el('notice'), ''), 4000);
}
async function libraryRequest(url, body, signal) {
  const options = {signal, cache: 'no-store'};
  if (body !== undefined) {
    options.method = 'POST';
    options.headers = {'Content-Type':'application/json'};
    options.body = JSON.stringify(body);
  }
  const response = await fetch(url, options);
  if (!response.ok) {
    const problem = await response.json().catch(() => ({}));
    throw new Error(problem.error || 'Не удалось выполнить запрос. Попробуйте ещё раз.');
  }
  return response;
}

// Only a summary lives in this tab. PostgreSQL owns playlist contents and counts.
const playlistOwner = document.body.dataset.telegramUser;
const summaryKey = 'musicdl.playlists.v1';
let summary = null;
let summaryTime = 0;
let summaryRequest = null;
let summaryGeneration = 0;
if (playlistOwner) {
  try {
    const saved = JSON.parse(sessionStorage.getItem(summaryKey));
    if (saved?.owner === playlistOwner && Array.isArray(saved.items)) summary = saved.items;
  } catch { /* Storage may be disabled in a WebView. */ }
}

function loadSummary() {
  if (summaryRequest) return summaryRequest;
  if (summary && Date.now() - summaryTime < 15000) return Promise.resolve(summary);
  const generation = summaryGeneration;
  summaryRequest = libraryRequest('/api/playlists').then(response => response.json()).then(data => {
    if (generation !== summaryGeneration) return loadSummary();
    summary = data.playlists;
    summaryTime = Date.now();
    if (playlistOwner) {
      try { sessionStorage.setItem(summaryKey, JSON.stringify({owner:playlistOwner, items:summary})); }
      catch { /* The in-memory copy still works. */ }
    }
    return summary;
  }).finally(() => { if (generation === summaryGeneration) summaryRequest = null; });
  return summaryRequest;
}

function libraryChanged(refresh = true) {
  clearPlaylistPages();
  ++summaryGeneration;
  summaryRequest = null;
  summaryTime = 0;
  summary = null;
  try { sessionStorage.removeItem(summaryKey); } catch {}
  if (playlistOwner && refresh) loadSummary().catch(() => {});
}

function trackData(row) {
  return {
    region: row.dataset.region, id: Number(row.dataset.id), title: row.querySelector('.name b').textContent,
    artist: row.querySelector('.artist')?.textContent || '', album: row.querySelector('.album')?.textContent || '',
    artwork: row.querySelector('.track-art img')?.getAttribute('src') || ''
  };
}
const trackKey = row => row.dataset.region + '/' + row.dataset.id;
const lookupPath = track => '/api/variants/' + encodeURIComponent(track.region) + '/' + encodeURIComponent(track.id);

function paintSelection() {
  document.body.classList.toggle('selecting', selected.size > 0);
  for (const row of document.querySelectorAll('.track')) {
    const checked = selected.has(trackKey(row));
    row.classList.toggle('is-selected', checked);
    row.querySelector('.select-track').setAttribute('aria-pressed', String(checked));
  }
  el('selection-bar').hidden = !selected.size;
  el('selection-count').textContent = 'Выбрано: ' + selected.size;
  el('batch-download').disabled = el('add-selected').disabled = Boolean(pendingBatch);
}
function toggleTrack(row) {
  if (pendingBatch) return;
  const key = trackKey(row);
  if (selected.has(key)) selected.delete(key);
  else if (selected.size < 100) selected.set(key, trackData(row));
  else { statusText(el('selection-status'), 'Можно выбрать до 100 треков.'); return; }
  statusText(el('selection-status'), '');
  paintSelection();
}
function clearSelection() {
  pendingBatch?.abort();
  selected.clear();
  statusText(el('selection-status'), '');
  paintSelection();
}
el('cancel-selection').onclick = clearSelection;

let press, heldRow;
function cancelHold() {
  if (press) clearTimeout(press.timer);
  press = null;
}
document.addEventListener('pointerdown', event => {
  cancelHold();
  heldRow = null;
  const row = event.target.closest('.track');
  if (!row || event.button !== 0 || !event.isPrimary || pendingBatch) return;
  const timer = setTimeout(() => {
    heldRow = row;
    toggleTrack(row);
    cancelHold();
  }, 470);
  press = {timer, id:event.pointerId, x:event.clientX, y:event.clientY};
});
document.addEventListener('pointermove', event => {
  if (press?.id === event.pointerId && Math.hypot(event.clientX-press.x, event.clientY-press.y) > 9) cancelHold();
});
for (const type of ['pointerup','pointercancel','scroll']) document.addEventListener(type, cancelHold, true);
window.addEventListener('pagehide', () => { cancelHold(); pendingBatch?.abort(); });
document.addEventListener('contextmenu', event => {
  if (event.target.closest('.track') && (press || heldRow)) event.preventDefault();
});
document.addEventListener('click', event => {
  const row = event.target.closest('.track');
  if (!row) return;
  if (heldRow === row || selected.size || event.target.closest('.select-track')) {
    event.preventDefault();
    event.stopImmediatePropagation();
    if (heldRow !== row) toggleTrack(row);
    heldRow = null;
  }
}, true);
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !document.querySelector('dialog[open]') && selected.size) clearSelection();
});

function fillRow(track) {
  const row = el('track-template').content.firstElementChild.cloneNode(true);
  row.dataset.region = track.region;
  row.dataset.id = String(track.id);
  row.querySelector('.name b').textContent = track.title;
  row.querySelector('.artist').textContent = track.artist || '';
  if (track.album) {
    const album = document.createElement('span');
    album.className = 'album';
    album.textContent = track.album;
    row.querySelector('.name small').append(album);
  }
  if (track.artwork) {
    const image = document.createElement('img');
    image.loading = 'lazy';
    image.alt = '';
    image.src = track.artwork;
    row.querySelector('.track-art').replaceChildren(image);
  }
  const play = row.querySelector('.play');
  Object.assign(play.dataset, {id:track.id, region:track.region, title:track.title});
  const variants = row.querySelector('.variants');
  Object.assign(variants.dataset, {url:lookupPath(track), title:track.title, applePreview:'/preview/'+track.region+'/'+track.id});
  const download = row.querySelector('.download-first');
  download.dataset.url = lookupPath(track);
  labelTrackDownload(download, track.title);
  for (const [button, label] of [[play,'Слушать '+track.title+' в Apple Music'], [variants,'Варианты YouTube для '+track.title],
    [row.querySelector('.select-track'),'Выбрать '+track.title],
    [row.querySelector('.add-track'),'Добавить '+track.title+' в плейлист']]) button.setAttribute('aria-label', label);
  return row;
}
function detailURL(id, page=1) {
  const query = new URLSearchParams({id});
  if (page > 1) query.set('page', page);
  return '/playlists?' + query;
}
function playlistItem(item, asLink) {
  const node = document.createElement(asLink ? 'a' : 'button');
  node.className = 'playlist-item';
  node.dataset.playlistId = item.id;
  if (asLink) node.href = detailURL(item.id);
  else node.type = 'button';
  const name = document.createElement('b');
  name.textContent = item.name;
  const count = document.createElement('small');
  count.textContent = 'Треков: ' + item.count;
  node.append(name, count);
  return node;
}
// Keep a bounded set of private pages within this library document.
const playlistPages = new Map();
const playlistReads = new Map();
let playlistController = new AbortController();
let libraryNavigation = 0;
let warming = 0;
function clearPlaylistPages() {
  ++warming;
  playlistController.abort();
  playlistController = new AbortController();
  playlistReads.clear();
  playlistPages.clear();
}
function rememberPlaylistPage(data) {
  const key = detailURL(data.id, data.page);
  playlistPages.delete(key);
  playlistPages.set(key, {data, saved:Date.now()});
  if (playlistPages.size > 24) playlistPages.delete(playlistPages.keys().next().value);
}
function readPlaylistPage(id, page) {
  const key = detailURL(id, page);
  const entry = playlistPages.get(key);
  if (entry && Date.now() - entry.saved < 60000) return Promise.resolve(entry.data);
  if (playlistReads.has(key)) return playlistReads.get(key);
  const signal = playlistController.signal;
  const request = libraryRequest('/api/playlists/' + encodeURIComponent(id) + '?page=' + page, undefined, signal)
    .then(response => response.json()).then(data => {
      signal.throwIfAborted();
      rememberPlaylistPage(data);
      return data;
    }).finally(() => { if (playlistReads.get(key) === request) playlistReads.delete(key); });
  playlistReads.set(key, request);
  return request;
}
function warmPlaylistPages(data) {
  const generation = ++warming;
  if (data.page >= data.pages) return;
  requestAnimationFrame(() => setTimeout(async () => {
    for (let n = data.page + 1; n <= Math.min(data.pages, data.page + 23); n++) {
      if (generation !== warming || document.hidden) return;
      try { await readPlaylistPage(data.id, n); } catch { return; }
    }
  }, 0));
}
async function showLibrary(initial) {
  const generation = ++libraryNavigation;
  const id = currentParams().get('id');
  const status = el('library-status');
  el('new-playlist').hidden = Boolean(id);
  el('playlist-list').hidden = Boolean(id);
  el('all-playlists').hidden = !id;
  el('search-songs').hidden = !id || id === 'downloads';
  try {
    if (!id) {
      el('tracks').replaceChildren();
      el('playlist-pages').hidden = true;
      el('library-title').textContent = 'Плейлисты';
      document.title = 'Плейлисты · musicdl';
      function paint(items) {
        if (generation !== libraryNavigation) return;
        el('playlist-list').replaceChildren(...items.map(item => playlistItem(item, true)));
        statusText(status, '');
      }
      const cached = summary;
      if (cached) paint(cached);
      const items = await loadSummary();
      if (!cached || JSON.stringify(cached) !== JSON.stringify(items)) paint(items);
      requestAnimationFrame(() => setTimeout(async () => {
        for (const item of items.slice(0, 3)) {
          if (generation !== libraryNavigation || document.hidden) break;
          try { await readPlaylistPage(item.id, 1); } catch { break; }
        }
      }, 0));
      return;
    }
    el('all-playlists').hidden = false;
    const data = initial || await readPlaylistPage(id, Math.max(1, Number(currentParams().get('page')) || 1));
    if (generation !== libraryNavigation) return;
    if (data.error) throw new Error(data.error);
    rememberPlaylistPage(data);
    el('library-title').textContent = data.name;
    document.title = data.name + ' · musicdl';
    if (id !== 'downloads') {
      el('search-songs').href = '/?' + new URLSearchParams({add_to:id});
      el('search-songs').hidden = false;
    }
    statusText(status, data.tracks.length ? '' : (id === 'downloads' ? 'Здесь появятся скачанные вами треки.' : 'Пока нет треков.'));
    const pages = data.pages || Math.max(1, Math.ceil(data.tracks.length / 12));
    const page = data.page || Math.min(pages, Math.max(1, parseInt(currentParams().get('page'),10) || 1));
    const visible = data.page ? data.tracks : data.tracks.slice((page-1)*12, page*12);
    el('tracks').replaceChildren(...visible.map(fillRow));
    const footer = el('playlist-pages');
    footer.replaceChildren();
    footer.hidden = pages === 1;
    if (pages > 1) {
      for (const [number, label] of [[page-1,'← Назад'], [page, page+' / '+pages], [page+1,'Дальше →']]) {
        if (number < 1 || number > pages) continue;
        const node = document.createElement(number === page ? 'span' : 'a');
        if (number !== page) node.href = detailURL(id, number);
        node.textContent = label;
        footer.append(node);
      }
    }
    if (!initial) updatePageMedia(data.ready || {});
    else preparePage(pageRequests.signal);
    warmPlaylistPages(data);
  } catch (error) {
    if (generation === libraryNavigation && error.name !== 'AbortError') statusText(status, error.message);
  }
}
if (document.body.dataset.view === 'playlists') {
  const initial = el('initial-contents');
  showLibrary(initial ? JSON.parse(initial.textContent) : null);
  document.addEventListener('click', event => {
    const link = event.target.closest('#playlist-pages a, #playlist-list a, #all-playlists');
    if (!link || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || pendingBatch) return;
    event.preventDefault();
    ++warming;
    history.pushState(null, '', link.href);
    clearSelection();
    showLibrary();
    el('library-title').scrollIntoView({block:'start'});
  });
  window.addEventListener('popstate', () => { ++warming; clearSelection(); showLibrary(); });
  window.addEventListener('pagehide', clearPlaylistPages);
}
if (playlistOwner) loadSummary().catch(() => {});
window.addEventListener('pageshow', event => {
  if (!event.persisted) return;
  summaryTime = 0;
  if (document.body.dataset.view === 'playlists') showLibrary();
  else if (playlistOwner) loadSummary().catch(() => {});
});

let pickerGeneration = 0;
function busyPicker(busy) {
  pickerBusy = busy;
  for (const node of playlistDialog.querySelectorAll('button,input')) node.disabled = busy;
}
async function openPicker(tracks) {
  const generation = ++pickerGeneration;
  pickerTracks = [...tracks];
  el('playlist-dialog-title').textContent = tracks.length ? 'Добавить в плейлист' : 'Создать плейлист';
  el('playlist-name').value = '';
  el('playlist-options').replaceChildren();
  statusText(el('playlist-feedback'), tracks.length ? 'Загружаем плейлисты…' : '');
  playlistDialog.showModal();
  if (!tracks.length) { el('playlist-name').focus(); return; }
  try {
    function paint(items) {
      if (!playlistDialog.open || generation !== pickerGeneration) return;
      const options = items.filter(item => item.id !== 'downloads');
      el('playlist-options').replaceChildren(...options.map(item => playlistItem(item,false)));
      statusText(el('playlist-feedback'), '');
    }
    const cached = summary;
    if (cached) paint(cached);
    const items = await loadSummary();
    if (!cached || JSON.stringify(cached) !== JSON.stringify(items)) paint(items);
  } catch (error) {
    if (generation === pickerGeneration) statusText(el('playlist-feedback'), error.message);
  }
}
playlistDialog.querySelector('.close').onclick = () => playlistDialog.close();
playlistDialog.addEventListener('cancel', event => { if (pickerBusy) event.preventDefault(); });
el('new-playlist')?.addEventListener('click', () => openPicker([]));
el('add-selected').onclick = () => openPicker([...selected.values()]);
async function savePlaylist(id, name) {
  if (pickerBusy) return;
  busyPicker(true);
  statusText(el('playlist-feedback'), 'Сохраняем…');
  try {
    const path = id ? '/api/playlists/'+encodeURIComponent(id)+'/tracks' : '/api/playlists';
    await libraryRequest(path, id ? {tracks:pickerTracks} : {name, tracks:pickerTracks});
    libraryChanged();
    playlistDialog.close();
    clearSelection();
    if (document.body.dataset.view === 'playlists' && !currentParams().get('id')) await showLibrary();
    notify(id ? 'Треки добавлены в плейлист.' : 'Плейлист создан.');
  } catch (error) { statusText(el('playlist-feedback'), error.message); }
  finally { busyPicker(false); }
}
el('playlist-options').onclick = event => {
  const button = event.target.closest('button[data-playlist-id]');
  if (button) savePlaylist(button.dataset.playlistId);
};
el('create-form').onsubmit = event => {
  event.preventDefault();
  const name = el('playlist-name').value.trim();
  if (name) savePlaylist(null, name);
  else { statusText(el('playlist-feedback'), 'Введите название плейлиста.'); el('playlist-name').focus(); }
};
document.addEventListener('click', async event => {
  const button = event.target.closest('.add-track');
  if (!button) return;
  const track = trackData(button.closest('.track'));
  const destination = currentParams().get('add_to');
  if (!destination) { openPicker([track]); return; }
  button.disabled = true;
  try {
    await libraryRequest('/api/playlists/'+encodeURIComponent(destination)+'/tracks', {tracks:[track]});
    libraryChanged();
    notify('Трек добавлен в плейлист.');
  } catch (error) { notify(error.message); }
  finally { button.disabled = false; }
});

el('batch-download').onclick = async () => {
  if (pendingBatch || !selected.size) return;
  const controller = new AbortController();
  pendingBatch = controller;
  paintSelection();
  try {
    const tracks = [];
    for (const item of selected.values()) {
      statusText(el('selection-status'), 'Готовим ' + (tracks.length+1) + ' из ' + selected.size + ' · ' + item.title);
      const match = await firstVariant(lookupPath(item), controller.signal);
      tracks.push({region:item.region, id:item.id, video:match.id});
    }
    statusText(el('selection-status'), 'Собираем ZIP…');
    const response = await libraryRequest('/api/downloads/batch', {tracks}, controller.signal);
    const {url} = await response.json();
    controller.signal.throwIfAborted();
    if (!url || new URL(url, location.href).origin !== location.origin) {
      throw new Error('Не удалось получить ссылку на архив.');
    }
    if (chatDelivery) {
      el('cancel-selection').disabled = true;
      statusText(el('selection-status'), 'Отправляем архив в чат…');
    }
    await downloadFile(url, 'muzhik-tracks.zip');
    if (chatDelivery) notify('Архив отправлен в чат с ботом.');
    clearSelection();
  } catch (error) {
    if (!controller.signal.aborted) statusText(el('selection-status'), error.message);
  } finally {
    el('cancel-selection').disabled = false;
    pendingBatch = null;
    paintSelection();
  }
};

