/* StreamWatch app-wide behavior: the search dialog (⌘K / Ctrl+K / "/") and shared formatters. */
(function () {
  'use strict';

  var MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  /* One date style across the app: "Nov 16, 2025". Accepts "2025-11-16" or a timestamp string. */
  function fmtDate(value) {
    if (value == null || value === '') return '—';
    var m = String(value).match(/^(\d{4})-(\d{2})-(\d{2})/);
    if (!m) return String(value);
    return MONTHS[parseInt(m[2], 10) - 1] + ' ' + parseInt(m[3], 10) + ', ' + m[1];
  }
  function fmtNumber(n) {
    if (n == null || n === '' || !isFinite(Number(n))) return '—';
    return Number(n).toLocaleString('en-US');
  }
  function esc(s) {
    return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  window.SW = { fmtDate: fmtDate, fmtNumber: fmtNumber, esc: esc };

  /* ---------------------------------------------------------------- search */
  var dialog = document.getElementById('search-dialog');
  var input = document.getElementById('search-input');
  var results = document.getElementById('search-results');
  var hint = document.getElementById('search-hint');
  var trigger = document.getElementById('search-trigger');
  if (!dialog || !input || !results) return;

  var isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  if (!isMac) {
    Array.prototype.forEach.call(document.querySelectorAll('.kbd-mod'), function (el) { el.textContent = 'Ctrl '; });
  }

  var items = [];
  var active = -1;
  var timer = null;
  var seq = 0;
  var lastOpener = null;

  function open() {
    if (dialog.open) return;
    lastOpener = document.activeElement;
    if (typeof dialog.showModal === 'function') dialog.showModal(); else dialog.setAttribute('open', '');
    input.select();
    input.focus();
  }
  function close() {
    if (typeof dialog.close === 'function') dialog.close(); else dialog.removeAttribute('open');
  }
  dialog.addEventListener('close', function () {
    if (lastOpener && lastOpener.focus) lastOpener.focus();
  });
  // Click on the dimmed backdrop closes it.
  dialog.addEventListener('click', function (e) { if (e.target === dialog) close(); });

  if (trigger) trigger.addEventListener('click', open);
  document.addEventListener('keydown', function (e) {
    var typing = /^(INPUT|TEXTAREA|SELECT)$/.test((e.target && e.target.tagName) || '') || (e.target && e.target.isContentEditable);
    if ((e.metaKey || e.ctrlKey) && (e.key === 'k' || e.key === 'K')) {
      e.preventDefault();
      dialog.open ? close() : open();
    } else if (e.key === '/' && !typing && !dialog.open) {
      e.preventDefault();
      open();
    }
  });

  function setActive(i) {
    if (!items.length) { active = -1; input.removeAttribute('aria-activedescendant'); return; }
    active = (i + items.length) % items.length;
    items.forEach(function (el, j) { el.classList.toggle('is-active', j === active); el.setAttribute('aria-selected', j === active ? 'true' : 'false'); });
    input.setAttribute('aria-activedescendant', items[active].id);
    items[active].scrollIntoView({ block: 'nearest' });
  }

  function render(data, q) {
    var groups = (data && data.groups) || [];
    var n = 0;
    if (!groups.length) {
      results.innerHTML = '<p class="search-empty">Nothing matches “' + esc(q) + '”. Try a site code, a stream name, or a parameter like nitrate.</p>';
    } else {
      results.innerHTML = groups.map(function (g) {
        return '<div class="search-group" role="group" aria-label="' + esc(g.label) + '"><p class="search-group-label">' + esc(g.label) + '</p>' +
          g.items.map(function (it) {
            return '<a class="search-item" role="option" id="sr-' + (n++) + '" href="' + esc(it.url) + '">' +
              '<span class="search-item-title">' + esc(it.title) + '</span>' +
              '<span class="search-item-detail">' + esc(it.detail || '') + '</span></a>';
          }).join('') + '</div>';
      }).join('');
    }
    items = Array.prototype.slice.call(results.querySelectorAll('.search-item'));
    input.setAttribute('aria-expanded', items.length ? 'true' : 'false');
    if (hint) hint.hidden = true;
    setActive(0);
  }

  function run() {
    var q = input.value.trim();
    var mine = ++seq;
    if (!q) {
      results.innerHTML = '';
      items = [];
      input.setAttribute('aria-expanded', 'false');
      if (hint) hint.hidden = false;
      return;
    }
    fetch('/api/search?q=' + encodeURIComponent(q), { headers: { Accept: 'application/json' } })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (data) { if (mine === seq) render(data, q); })
      .catch(function () {
        if (mine === seq) results.innerHTML = '<p class="search-empty">Search isn’t available right now. Please try again in a moment.</p>';
      });
  }

  input.addEventListener('input', function () {
    clearTimeout(timer);
    timer = setTimeout(run, 120);
  });
  input.addEventListener('keydown', function (e) {
    if (e.key === 'ArrowDown') { e.preventDefault(); setActive(active + 1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(active - 1); }
    else if (e.key === 'Enter') {
      e.preventDefault();
      if (items[active]) window.location.href = items[active].getAttribute('href');
    }
  });
  results.addEventListener('mousemove', function (e) {
    var it = e.target.closest('.search-item');
    if (it) { var i = items.indexOf(it); if (i !== active) setActive(i); }
  });
})();
