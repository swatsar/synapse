(() => {
  'use strict';
  const keyInput = document.getElementById('api-key');
  const keyForm = document.getElementById('api-key-form');
  const keyDialog = document.getElementById('key-dialog');
  // A request that started before a key was saved must not reopen the dialog
  // after the user has just entered a valid key in this tab.
  let keyGeneration = 0;
  if (keyInput) keyInput.value = sessionStorage.getItem('synapse-api-key') || '';
  if (keyForm) keyForm.addEventListener('submit', event => {
    event.preventDefault();
    if (keyInput.value) sessionStorage.setItem('synapse-api-key', keyInput.value);
    else sessionStorage.removeItem('synapse-api-key');
    keyGeneration += 1;
    if (keyDialog && keyDialog.open) keyDialog.close();
    window.dispatchEvent(new Event('synapse-refresh'));
  });
  const cancelKey = document.getElementById('cancel-key');
  if (cancelKey) cancelKey.addEventListener('click', () => keyDialog.close());
  let noticeTimer;

  // Server errors may be structured, e.g. {"detail":{"error":"409: ..."}}.
  // Unwrap them into one readable line without ever inserting HTML.
  function detailMessage(detail) {
    if (Array.isArray(detail)) {
      return detail.map(item => detailMessage(item?.msg || item?.message || item)).filter(Boolean).join('; ');
    }
    if (detail && typeof detail === 'object') {
      const nested = detail.error ?? detail.message ?? detail.detail;
      if (typeof nested === 'string') return nested;
      if (nested && nested !== detail) return detailMessage(nested);
      try { return JSON.stringify(detail); } catch { return ''; }
    }
    return typeof detail === 'string' ? detail : '';
  }

  window.synapse = {
    async api(path, options = {}) {
      const headers = new Headers(options.headers || {});
      const key = sessionStorage.getItem('synapse-api-key');
      if (key) headers.set('X-API-Key', key);
      if (options.body !== undefined) headers.set('Content-Type', 'application/json');
      const requestGeneration = keyGeneration;
      let response;
      try {
        response = await fetch(`/api/v1${path}`, {...options, headers});
      } catch {
        throw new Error('Сервер недоступен. Проверьте, запущен ли Synapse.');
      }
      let data = null;
      try { data = response.status === 204 ? null : await response.json(); }
      catch { if (response.ok) throw new Error('Сервер вернул некорректный JSON.'); }
      if (!response.ok) {
        const detail = data && (data.detail ?? data.message ?? data.error);
        const error = new Error(detailMessage(detail) || `Ошибка запроса (HTTP ${response.status})`);
        error.detail = detail;
        error.status = response.status;
        // Preserve the server's cooldown so a panel can throttle itself
        // instead of guessing (429 responses carry Retry-After: 60).
        error.retryAfter = response.headers.get('Retry-After');
        error.stale = response.status === 401 && requestGeneration !== keyGeneration;
        if (response.status === 401 && !error.stale && keyDialog && !keyDialog.open) keyDialog.showModal();
        throw error;
      }
      return data;
    },
    element(tag, text, className) {
      const node = document.createElement(tag);
      if (text !== undefined) node.textContent = String(text ?? '');
      if (className) node.className = className;
      return node;
    },
    icon(name, className) {
      const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      if (className) svg.setAttribute('class', className);
      svg.setAttribute('aria-hidden', 'true');
      const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
      use.setAttribute('href', `#i-${name}`);
      svg.append(use);
      return svg;
    },
    clear(node) { node.replaceChildren(); return node; },
    notify(message, error = false) {
      const node = document.getElementById('notice');
      if (!node) return;
      clearTimeout(noticeTimer);
      node.textContent = message;
      node.className = `toast ${error ? 'error' : 'success'}`;
      node.hidden = false;
      noticeTimer = setTimeout(() => { node.hidden = true; }, error ? 8000 : 4000);
    },
    json(value) { return JSON.stringify(value, null, 2); },
    date(value) {
      if (!value) return '—';
      const parsed = new Date(value);
      return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString('ru-RU', {dateStyle: 'short', timeStyle: 'short'});
    },
    openConnection() {
      if (keyDialog) {
        keyInput.value = sessionStorage.getItem('synapse-api-key') || '';
        if (!keyDialog.open) keyDialog.showModal();
        keyInput.focus();
      } else if (keyInput) { keyInput.focus(); keyInput.scrollIntoView({behavior: 'smooth', block: 'center'}); }
    },
  };

  // Shared live runtime-status pill for the secondary pages (providers/agents/settings).
  // Any element with [data-runtime-status] is updated in place on an interval.
  (() => {
    const statusNodes = [...document.querySelectorAll('[data-runtime-status]')];
    if (!statusNodes.length) return;
    const update = async () => {
      let ok = false;
      try {
        const res = await fetch('/health', { cache: 'no-store' });
        ok = res.ok;
      } catch { ok = false; }
      for (const node of statusNodes) {
        const dot = node.querySelector('.status-dot');
        const label = node.querySelector('[data-runtime-label]');
        const version = node.querySelector('[data-runtime-version]');
        if (dot) dot.classList.toggle('offline', !ok);
        if (label) label.textContent = ok ? 'Онлайн' : 'Недоступен';
      }
    };
    update();
    window.setInterval(update, 15000);
  })();
})();
