// Cached markup belongs only to this signed document and its current search/filter.
(() => {
  const pager = document.getElementById('search-pages');
  const tracks = document.getElementById('tracks');
  if (!pager || !tracks) return;
  const pages = new Map();
  const pending = new Map();
  const maxPages = 24;
  const maxAge = 5 * 60 * 1000;
  let controller = new AbortController();
  let navigation = 0;
  let current = Number(tracks.dataset.page);

  function capture(scope) {
    const list = scope.querySelector('#tracks');
    const footer = scope.querySelector('#search-pages');
    if (!footer || list?.dataset.owner !== tracks.dataset.owner) throw new Error('Page changed');
    return {
      rows: list.innerHTML, footer: footer.innerHTML,
      ready: JSON.parse(scope.querySelector('#ready-tracks')?.textContent || '{}'),
      loaded: Date.now()
    };
  }

  pages.set(current, capture(document));
  const urlFor = new URL(pager.querySelector('a').href);
  function pageURL(number) {
    const url = new URL(urlFor);
    url.searchParams.set('page', number);
    return url;
  }

  function getPage(number, background) {
    const cached = pages.get(number);
    if (cached && Date.now() - cached.loaded < maxAge) return cached;
    if (pending.has(number)) return pending.get(number);
    const signal = controller.signal;
    const task = fetch(pageURL(number), {
      signal, priority: background ? 'low' : 'high',
      headers: {'X-Muzhik-Pagination':'1', ...(background ? {'X-Muzhik-Prefetch':'1'} : {})}
    }).then(async response => {
      if (!response.ok || response.redirected) throw new Error('Page unavailable');
      const template = document.createElement('template');
      template.innerHTML = await response.text();
      const next = capture(template.content);
      if (Number(template.content.querySelector('#tracks').dataset.page) !== number) throw new Error('Page moved');
      signal.throwIfAborted();
      pages.delete(number);
      pages.set(number, next);
      if (pages.size > maxPages) pages.delete(pages.keys().next().value);
      return next;
    }).finally(() => { if (pending.get(number) === task) pending.delete(number); });
    pending.set(number, task);
    return task;
  }

  let warmGeneration = 0;
  async function warm() {
    const generation = ++warmGeneration;
    const last = Math.min(Number(tracks.dataset.pages), current + maxPages - 1);
    for (let number = current + 1; number <= last; number++) {
      if (controller.signal.aborted || generation !== warmGeneration || document.hidden) return;
      try { await getPage(number, true); } catch { return; }
    }
  }

  async function show(number, url, push) {
    const generation = ++navigation;
    try {
      const next = await getPage(number, false);
      if (generation !== navigation || controller.signal.aborted) return;
      if (push) history.pushState(null, '', url);
      current = number;
      tracks.dataset.page = String(number);
      tracks.innerHTML = next.rows;
      pager.innerHTML = next.footer;
      paintSelection();
      updatePageMedia(next.ready);
      if (push) tracks.scrollIntoView({block:'start',behavior:'instant'});
      warm();
    } catch {
      if (generation === navigation && !controller.signal.aborted) location.assign(url);
    }
  }
  pager.addEventListener('click', event => {
    const link = event.target.closest('a');
    if (!link || event.button || event.ctrlKey || event.shiftKey || event.metaKey || event.altKey) return;
    if (pendingBatch) { event.preventDefault(); return; }
    event.preventDefault();
    const url = new URL(link.href);
    show(Number(url.searchParams.get('page')), url.href, true);
  });
  window.addEventListener('popstate', () => {
    const page = Number(new URL(location.href).searchParams.get('page')) || 1;
    if (page !== current) show(page, location.href, false);
    else ++navigation;
  });
  window.addEventListener('pagehide', () => { ++navigation; controller.abort(); pending.clear(); });
  window.addEventListener('pageshow', event => {
    if (event.persisted) { controller = new AbortController(); warm(); }
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) warm(); });
  requestAnimationFrame(() => requestAnimationFrame(warm));
})();
