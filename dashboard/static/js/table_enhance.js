/* StreamWatch tables: one component for every list in the app.

   Opt in with <table data-enhance="table">. Everything else is optional:

   On the <table>
     data-label="sites"          what a row is, plural ("175 sites", "12 of 175 sites")
     data-label-one="site"       singular, when it isn't the plural minus "s"
     data-panel                  clicking a row opens a side panel with every column
     data-server                 sorting, search and pages are done by the server
                                 (the component adds the column picker, panel and keys)
     data-csv="sites.csv"        CSV of the rows and columns on screen
     data-csv-href="/reports/…"  CSV from the server instead (every matching row)
     data-url-state              keep search, filters and sort in the address bar
     data-toolbar="true|false"   force the toolbar on or off (default: on when the
                                 table has more than 10 rows, filters or a CSV)
     data-search / data-count    use an existing search box / count element
     data-search-help="note-id"  the note that says what the search covers (aria-describedby)
   On a <th>
     data-type="number|date|text"   how to sort (otherwise detected)
     data-sortable="false"          no sort button
     data-filter                    a dropdown of this column's values
     data-hide                      hidden until turned on in Columns
     data-export="false"            left out of the CSV and the panel (action links)
     data-key="status"              name used in the address bar
     data-default-sort="asc|desc"   initial sort
   On a <tr> / <td>
     tr[data-href]               the row's own page: click or Enter opens it
     td[data-sort-value]         value to sort by (ISO date, raw number)
     td[data-value]              value for filters and CSV (falls back to the text)
     [data-swt-toolbar="<table id>"]  put the toolbar in this element

   StreamWatchTables.refresh(table) after rewriting a tbody.
*/
(function (global) {
  'use strict';

  var EMPTY_RE = /^(?:—|-|–|n\/?a|none|not recorded|loading…?|no .+)$/i;
  var MONTHS = { jan: 0, feb: 1, mar: 2, apr: 3, may: 4, jun: 5, jul: 6, aug: 7, sep: 8, oct: 9, nov: 10, dec: 11 };
  var INTERACTIVE = 'a, button, input, select, textarea, label, summary, details, [contenteditable]';
  var seq = 0;

  /* ------------------------------------------------------------ values */
  function textOf(el) {
    return (el && (el.textContent || '') || '').replace(/\s+/g, ' ').trim();
  }
  function isBlank(text) { return !text || EMPTY_RE.test(text); }

  function detectType(text) {
    if (isBlank(text)) return 'blank';
    if (/^\d{4}-\d{2}-\d{2}/.test(text)) return 'date';
    if (/^(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2},\s+\d{4}$/i.test(text)) return 'date';
    var cleaned = text.replace(/,/g, '').replace(/%$/, '');
    if (/^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$/.test(cleaned)) return 'number';
    return 'text';
  }
  function parseDate(text) {
    if (!text) return null;
    var iso = String(text).match(/^(\d{4})-(\d{2})-(\d{2})/);
    if (iso) return Date.UTC(+iso[1], +iso[2] - 1, +iso[3]);
    var named = String(text).match(/^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2}),\s+(\d{4})$/i);
    if (named) return Date.UTC(+named[3], MONTHS[named[1].toLowerCase()], +named[2]);
    var t = Date.parse(text);
    return isNaN(t) ? null : t;
  }
  function parseNumber(text) {
    if (isBlank(text)) return null;
    var n = Number(String(text).replace(/,/g, '').replace(/%$/, ''));
    return isFinite(n) ? n : null;
  }
  function cmp(a, b) { return a < b ? -1 : a > b ? 1 : 0; }

  /* Blank values always sort last, whichever way the column is sorted. */
  function compareValues(aText, bText, type, desc) {
    var aBlank = isBlank(aText), bBlank = isBlank(bText);
    if (aBlank && bBlank) return 0;
    if (aBlank) return 1;
    if (bBlank) return -1;
    var dir = desc ? -1 : 1;
    var kind = type || 'auto';
    if (kind === 'auto') {
      var da = detectType(aText), db = detectType(bText);
      kind = da === db ? da : 'text';
    }
    if (kind === 'number' || kind === 'date') {
      var parse = kind === 'number' ? parseNumber : parseDate;
      var an = parse(aText), bn = parse(bText);
      if (an == null && bn == null) return String(aText).localeCompare(String(bText)) * dir;
      if (an == null) return 1;
      if (bn == null) return -1;
      return cmp(an, bn) * dir;
    }
    return String(aText).localeCompare(String(bText), undefined, { sensitivity: 'base', numeric: true }) * dir;
  }

  function cellValue(cell) {
    if (!cell) return '';
    var v = cell.getAttribute('data-value');
    if (v != null) return v;
    v = cell.getAttribute('data-sort-value');
    return v != null ? v : textOf(cell);
  }
  function sortValue(cell) {
    if (!cell) return '';
    var v = cell.getAttribute('data-sort-value');
    return v != null ? v : textOf(cell);
  }
  function filterValue(cell) {
    if (!cell) return '';
    var v = cell.getAttribute('data-value');
    return v != null ? v : textOf(cell);
  }
  function slug(s) { return String(s).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, ''); }
  function el(tag, attrs, text) {
    var e = document.createElement(tag);
    if (attrs) Object.keys(attrs).forEach(function (k) {
      if (k === 'class') e.className = attrs[k];
      else e.setAttribute(k, attrs[k]);
    });
    if (text != null) e.textContent = text;
    return e;
  }
  var store = {
    get: function (k) { try { return JSON.parse(global.localStorage.getItem(k)); } catch (e) { return null; } },
    set: function (k, v) { try { global.localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* private mode */ } }
  };

  /* -------------------------------------------------------------- rows */
  function dataRows(tbody) {
    return Array.prototype.filter.call(tbody.rows, function (tr) {
      if (tr.getAttribute('data-empty-row') === 'true') return false;
      if (tr.classList.contains('table-empty-row') || tr.classList.contains('swt-nomatch')) return false;
      var cells = tr.cells;
      if (!cells || !cells.length) return false;
      return !(cells.length === 1 && cells[0].colSpan > 1);
    });
  }
  function visibleRows(state) {
    return dataRows(state.tbody).filter(function (tr) { return !tr.hidden; });
  }

  /* ------------------------------------------------------------- state */
  function readColumns(table) {
    return Array.prototype.map.call(table.querySelectorAll('thead tr:last-child th'), function (th, i) {
      var label = th.getAttribute('data-label') || textOf(th).replace(/\s*[↑↓▲▼]$/, '') || ('Column ' + (i + 1));
      return {
        th: th,
        index: i,
        label: label,
        key: th.getAttribute('data-key') || slug(label),
        type: th.getAttribute('data-type') || 'auto',
        sortable: th.getAttribute('data-sortable') !== 'false',
        filter: th.hasAttribute('data-filter'),
        export: th.getAttribute('data-export') !== 'false',
        hidden: th.hasAttribute('data-hide')
      };
    });
  }

  function labels(table) {
    var many = table.getAttribute('data-label') || 'rows';
    var one = table.getAttribute('data-label-one') || (/s$/.test(many) ? many.slice(0, -1) : many);
    return { many: many, one: one };
  }

  /* ------------------------------------------------------ hidden columns */
  function applyColumns(state) {
    var rules = state.cols.filter(function (c) { return c.hidden; }).map(function (c) {
      return 'table[data-swt-id="' + state.id + '"] tr > :nth-child(' + (c.index + 1) + ')';
    });
    state.style.textContent = rules.length ? rules.join(',\n') + ' { display: none; }' : '';
    if (state.colInputs) state.colInputs.forEach(function (inp, i) { inp.checked = !state.cols[i].hidden; });
    if (state.colSummary) {
      var n = state.cols.filter(function (c) { return c.hidden; }).length;
      state.colSummary.textContent = 'Columns';
      state.colSummary.title = n ? n + ' column' + (n === 1 ? ' is' : 's are') + ' hidden' : 'Choose columns to show';
    }
  }
  function saveColumns(state) {
    if (!state.storeKey) return;
    var hidden = {};
    state.cols.forEach(function (c) { hidden[c.key] = c.hidden; });
    store.set(state.storeKey, hidden);
  }

  /* ------------------------------------------------- filtering + count */
  function applyVisibility(state) {
    var rows = dataRows(state.tbody);
    var server = state.server;
    var words = server ? [] : (state.searchInput && state.searchInput.value || '').trim().toLowerCase().split(/\s+/).filter(Boolean);
    var active = server ? [] : Object.keys(state.filters).filter(function (k) { return state.filters[k] !== ''; });
    var visible = 0;
    // Without a search box or filters the page may be hiding rows itself (year chips, "Show all").
    var manage = !server && (state.searchInput || (state.filterSelects || []).length);
    if (!manage) {
      visible = rows.filter(function (tr) { return !tr.hidden; }).length;
      words = []; active = [];
    }
    if (manage) rows.forEach(function (tr) {
      var show = true;
      if (words.length) {
        var hay = textOf(tr).toLowerCase();
        show = words.every(function (w) { return hay.indexOf(w) !== -1; });
      }
      if (show && active.length) {
        show = active.every(function (idx) { return filterValue(tr.cells[idx]) === state.filters[idx]; });
      }
      tr.hidden = !show;
      if (show) visible += 1;
    });
    var total = rows.length;
    var narrowed = (words.length || active.length) && visible !== total;
    if (state.countEl) {
      var lb = state.labels;
      var serverTotal = state.table.getAttribute('data-total');
      if (server && serverTotal != null) {
        var n = Number(serverTotal);
        state.countEl.textContent = n.toLocaleString('en-US') + ' ' + (n === 1 ? lb.one : lb.many);
      } else if (!total) {
        state.countEl.textContent = state.countEl.getAttribute('data-count-empty') || ('0 ' + lb.many);
      } else if (!narrowed) {
        state.countEl.textContent = total.toLocaleString('en-US') + ' ' + (total === 1 ? lb.one : lb.many);
      } else {
        state.countEl.textContent = visible.toLocaleString('en-US') + ' of ' + total.toLocaleString('en-US') + ' ' + lb.many;
      }
    }
    if (state.clearBtn) state.clearBtn.hidden = !(words.length || active.length);
    showNoMatch(state, total > 0 && visible === 0);
    state.table.classList.toggle('swt-tall', visible > 25);
    return visible;
  }

  function showNoMatch(state, on) {
    var row = state.tbody.querySelector('tr.swt-nomatch');
    if (!on) { if (row) row.remove(); return; }
    if (row) return;
    row = el('tr', { class: 'swt-nomatch' });
    var td = el('td', { colspan: String(state.cols.length || 1) });
    td.appendChild(el('span', null, 'No ' + state.labels.many + ' match. '));
    var btn = el('button', { type: 'button', class: 'swt-link' }, 'Clear search and filters');
    btn.addEventListener('click', function () { clearAll(state); });
    td.appendChild(btn);
    row.appendChild(td);
    state.tbody.appendChild(row);
  }

  function clearAll(state) {
    if (state.searchInput) state.searchInput.value = '';
    Object.keys(state.filters).forEach(function (k) { state.filters[k] = ''; });
    (state.filterSelects || []).forEach(function (s) { s.value = ''; });
    applyVisibility(state);
    writeUrl(state);
    if (state.searchInput) state.searchInput.focus();
  }

  function buildFilterOptions(state) {
    (state.filterSelects || []).forEach(function (sel) {
      var idx = +sel.getAttribute('data-col');
      var counts = {};
      dataRows(state.tbody).forEach(function (tr) {
        var v = filterValue(tr.cells[idx]);
        if (v === '') return;
        counts[v] = (counts[v] || 0) + 1;
      });
      var values = Object.keys(counts).sort(function (a, b) { return compareValues(a, b, 'auto', false); });
      var keep = state.filters[idx] || '';
      if (keep && !counts[keep]) values.push(keep);
      sel.textContent = '';
      sel.appendChild(el('option', { value: '' }, 'All'));
      values.forEach(function (v) {
        sel.appendChild(el('option', { value: v }, (isBlank(v) ? 'Not recorded' : v) + (counts[v] ? ' (' + counts[v] + ')' : '')));
      });
      sel.value = keep;
    });
  }

  /* -------------------------------------------------------------- sort */
  function updateSortIndicators(state) {
    state.cols.forEach(function (c) {
      var btn = c.th.querySelector('.table-sort');
      if (!btn) return;
      var active = c.index === state.sortIndex;
      btn.classList.toggle('active', active);
      c.th.setAttribute('aria-sort', active ? (state.sortDesc ? 'descending' : 'ascending') : 'none');
      var mark = btn.querySelector('.sort-mark');
      mark.textContent = active ? (state.sortDesc ? '↓' : '↑') : '';
    });
  }

  function sortDom(state, colIndex, type, desc) {
    var rows = dataRows(state.tbody);
    var keyed = rows.map(function (tr, i) { return { tr: tr, v: sortValue(tr.cells[colIndex]), i: i }; });
    keyed.sort(function (a, b) { return compareValues(a.v, b.v, type, desc) || (a.i - b.i); });
    var frag = document.createDocumentFragment();
    keyed.forEach(function (k) { frag.appendChild(k.tr); });
    state.tbody.insertBefore(frag, state.tbody.querySelector('tr.swt-nomatch'));
    state.sortIndex = colIndex;
    state.sortDesc = !!desc;
    state.sortType = type || 'auto';
    updateSortIndicators(state);
    applyVisibility(state);
  }

  function addSortButton(state, c) {
    var th = c.th;
    if (state.server || !c.sortable || th.querySelector('.table-sort, a')) return;
    var btn = el('button', { type: 'button', class: 'table-sort', 'data-label': c.label });
    while (th.firstChild) btn.appendChild(th.firstChild);
    btn.appendChild(el('span', { class: 'sort-mark', 'aria-hidden': 'true' }));
    th.appendChild(btn);
    th.setAttribute('aria-sort', 'none');
    btn.addEventListener('click', function () {
      var desc = state.sortIndex === c.index ? !state.sortDesc : (c.type === 'date' || c.type === 'number');
      sortDom(state, c.index, c.type, desc);
      writeUrl(state);
    });
  }

  /* --------------------------------------------------------- URL state */
  function readUrl(state) {
    if (!state.urlState) return;
    var p = new URLSearchParams(global.location.search);
    if (state.searchInput && p.get('q')) state.searchInput.value = p.get('q');
    state.cols.forEach(function (c) {
      var v = p.get('f_' + c.key);
      if (c.filter && v) state.filters[c.index] = v;
    });
    var s = p.get('sort');
    if (s) {
      var desc = s.charAt(0) === '-';
      var key = desc ? s.slice(1) : s;
      state.cols.forEach(function (c) { if (c.key === key && c.sortable) state.pendingSort = { c: c, desc: desc }; });
    }
  }
  function writeUrl(state) {
    if (!state.urlState || !global.history.replaceState) return;
    var p = new URLSearchParams(global.location.search);
    var q = state.searchInput ? state.searchInput.value.trim() : '';
    if (q) p.set('q', q); else p.delete('q');
    state.cols.forEach(function (c) {
      if (!c.filter) return;
      var v = state.filters[c.index];
      if (v) p.set('f_' + c.key, v); else p.delete('f_' + c.key);
    });
    if (state.sortIndex != null) p.set('sort', (state.sortDesc ? '-' : '') + state.cols[state.sortIndex].key);
    var qs = p.toString();
    global.history.replaceState(global.history.state, '', global.location.pathname + (qs ? '?' + qs : '') + global.location.hash);
  }

  /* --------------------------------------------------------------- CSV */
  function csvCell(v) {
    v = String(v == null ? '' : v);
    if (/^[=+\-@]/.test(v) && !/^-?\d/.test(v)) v = "'" + v; // keep spreadsheet formulas inert
    return /[",\n\r]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v;
  }
  function downloadCsv(state) {
    var cols = state.cols.filter(function (c) { return c.export && !c.hidden; });
    var lines = [cols.map(function (c) { return csvCell(c.label); }).join(',')];
    visibleRows(state).forEach(function (tr) {
      lines.push(cols.map(function (c) { return csvCell(cellValue(tr.cells[c.index])); }).join(','));
    });
    var blob = new Blob(['﻿' + lines.join('\r\n') + '\r\n'], { type: 'text/csv;charset=utf-8' });
    var a = el('a', { href: URL.createObjectURL(blob), download: state.table.getAttribute('data-csv') || (slug(state.labels.many) + '.csv') });
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 0);
  }

  /* ------------------------------------------------------------ toolbar */
  var DOWNLOAD_SVG = '<svg class="icon" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 4v11m0 0-4-4m4 4 4-4M5 20h14"/></svg>';
  function csvButton(b) {
    b.setAttribute('aria-label', 'Download CSV');
    b.innerHTML = DOWNLOAD_SVG + '<span>CSV</span>';
    return b;
  }
  function wantToolbar(state) {
    var t = state.table.getAttribute('data-toolbar');
    if (t === 'false') return false;
    if (t === 'true' || state.server) return true;
    return dataRows(state.tbody).length > 10 || state.cols.some(function (c) { return c.filter; }) ||
      state.table.hasAttribute('data-csv') || state.table.hasAttribute('data-csv-href') ||
      state.table.hasAttribute('data-url-state');
  }

  function buildToolbar(state) {
    var table = state.table;
    var host = table.id && document.querySelector('[data-swt-toolbar="' + table.id + '"]');
    var bar = el('div', { class: 'swt-toolbar', role: 'toolbar', 'aria-label': 'Table tools' });
    var lb = state.labels;

    if (!state.server && !state.searchInput) {
      var sid = 'swt-q-' + state.id;
      var box = el('div', { class: 'swt-search' });
      box.appendChild(el('label', { for: sid, class: 'sr-only' }, 'Search ' + lb.many));
      state.searchInput = el('input', { type: 'search', id: sid, placeholder: 'Search ' + lb.many + '…', autocomplete: 'off' });
      // A note saying what the search covers (this page only, say) is read out with the box.
      if (table.getAttribute('data-search-help')) state.searchInput.setAttribute('aria-describedby', table.getAttribute('data-search-help'));
      box.appendChild(state.searchInput);
      bar.appendChild(box);
    }

    state.filterSelects = [];
    if (!state.server) state.cols.forEach(function (c) {
      if (!c.filter) return;
      var fid = 'swt-f-' + state.id + '-' + c.index;
      var wrap = el('div', { class: 'swt-filter' });
      wrap.appendChild(el('label', { for: fid }, c.label));
      var sel = el('select', { id: fid, 'data-col': String(c.index) });
      sel.addEventListener('change', function () {
        state.filters[c.index] = sel.value;
        sel.classList.toggle('is-set', !!sel.value);
        applyVisibility(state);
        writeUrl(state);
      });
      state.filterSelects.push(sel);
      wrap.appendChild(sel);
      bar.appendChild(wrap);
    });

    if (!state.server) {
      state.clearBtn = el('button', { type: 'button', class: 'swt-link swt-clear', hidden: '' }, 'Clear');
      state.clearBtn.addEventListener('click', function () { clearAll(state); });
      bar.appendChild(state.clearBtn);
    }

    bar.appendChild(el('span', { class: 'swt-spacer' }));
    if (!state.countEl && !(state.server && !table.hasAttribute('data-total'))) {
      state.countEl = el('span', { class: 'swt-count', 'aria-live': 'polite' });
      bar.appendChild(state.countEl);
    }

    if (state.cols.length > 2) {
      var menu = el('details', { class: 'swt-menu swt-columns' });
      state.colSummary = el('summary', { class: 'btn-secondary btn-small' }, 'Columns');
      menu.appendChild(state.colSummary);
      var list = el('div', { class: 'swt-menu-list', role: 'group', 'aria-label': 'Columns to show' });
      state.colInputs = state.cols.map(function (c, i) {
        var lab = el('label', { class: 'swt-check' });
        var inp = el('input', { type: 'checkbox' });
        inp.checked = !c.hidden;
        inp.disabled = i === 0;
        inp.addEventListener('change', function () {
          c.hidden = !inp.checked;
          applyColumns(state);
          saveColumns(state);
        });
        lab.appendChild(inp);
        lab.appendChild(document.createTextNode(' ' + c.label));
        list.appendChild(lab);
        return inp;
      });
      var reset = el('button', { type: 'button', class: 'swt-link' }, 'Reset columns');
      reset.addEventListener('click', function () {
        state.cols.forEach(function (c) { c.hidden = c.th.hasAttribute('data-hide'); });
        applyColumns(state);
        saveColumns(state);
      });
      list.appendChild(reset);
      menu.appendChild(list);
      bar.appendChild(menu);
      document.addEventListener('click', function (e) { if (menu.open && !menu.contains(e.target)) menu.open = false; });
    }

    var csvHref = table.getAttribute('data-csv-href');
    if (csvHref) {
      bar.appendChild(csvButton(el('a', { class: 'btn-secondary btn-small swt-csv', href: csvHref,
        title: 'Every matching row, as a CSV file' })));
    } else if (table.hasAttribute('data-csv')) {
      var dl = csvButton(el('button', { type: 'button', class: 'btn-secondary btn-small swt-csv',
        title: 'The rows and columns shown, as a CSV file' }));
      dl.addEventListener('click', function () { downloadCsv(state); });
      bar.appendChild(dl);
    }

    if (host) {
      // The page's own controls (a status choice, say) lead the toolbar's row.
      while (host.lastChild) bar.insertBefore(host.lastChild, bar.firstChild);
      host.appendChild(bar);
    }
    else state.wrap.parentNode.insertBefore(bar, state.wrap);
    state.toolbar = bar;
  }

  /* ------------------------------------------------------- side panel */
  var panel = null;
  function ensurePanel() {
    if (panel) return panel;
    var root = el('aside', { class: 'swt-panel', role: 'dialog', 'aria-modal': 'false', 'aria-labelledby': 'swt-panel-title', hidden: '' });
    root.innerHTML =
      '<header class="swt-panel-head"><div class="swt-panel-heading"><p class="swt-panel-kicker"></p><h2 id="swt-panel-title" tabindex="-1"></h2></div>' +
      '<div class="swt-panel-nav"><button type="button" class="icon-btn" data-go="-1" aria-label="Previous row" title="Previous row (↑)">↑</button>' +
      '<button type="button" class="icon-btn" data-go="1" aria-label="Next row" title="Next row (↓)">↓</button>' +
      '<button type="button" class="icon-btn" data-close aria-label="Close" title="Close (Esc)">✕</button></div></header>' +
      '<dl class="swt-panel-body"></dl><footer class="swt-panel-foot"></footer>';
    document.body.appendChild(root);
    panel = { root: root, state: null, row: null,
      kicker: root.querySelector('.swt-panel-kicker'), title: root.querySelector('h2'),
      body: root.querySelector('dl'), foot: root.querySelector('footer') };
    root.addEventListener('click', function (e) {
      var go = e.target.closest('[data-go]');
      if (go) stepPanel(+go.getAttribute('data-go'));
      if (e.target.closest('[data-close]')) closePanel(true);
    });
    root.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { e.preventDefault(); closePanel(true); }
      else if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && !e.target.closest('input, select, textarea')) {
        e.preventDefault();
        stepPanel(e.key === 'ArrowDown' ? 1 : -1);
      }
    });
    // Esc from anywhere closes it, unless a dialog (search) or a menu is handling Esc itself.
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape' || root.hidden || root.contains(e.target)) return;
      if (e.target.closest && e.target.closest('dialog, details[open]')) return;
      closePanel(true);
    });
    return panel;
  }

  function openPanel(state, tr) {
    var p = ensurePanel();
    if (p.row) p.row.classList.remove('swt-selected');
    p.state = state;
    p.row = tr;
    tr.classList.add('swt-selected');
    var titleIdx = 0;
    state.cols.forEach(function (c) { if (c.th.hasAttribute('data-panel-title')) titleIdx = c.index; });
    p.kicker.textContent = state.labels.one.charAt(0).toUpperCase() + state.labels.one.slice(1);
    p.title.textContent = textOf(tr.cells[titleIdx]) || state.labels.one;
    p.body.textContent = '';
    state.cols.forEach(function (c) {
      if (!c.export || c.index === titleIdx) return;
      var cell = tr.cells[c.index];
      if (!cell) return;
      var dd = el('dd');
      if (isBlank(textOf(cell)) && !cell.querySelector('a, img, svg')) {
        dd.appendChild(el('span', { class: 'muted' }, 'Not recorded'));
      } else {
        Array.prototype.forEach.call(cell.childNodes, function (n) { dd.appendChild(n.cloneNode(true)); });
        Array.prototype.forEach.call(dd.querySelectorAll('details'), function (d) { d.open = true; });
        Array.prototype.forEach.call(dd.querySelectorAll('[id]'), function (n) { n.removeAttribute('id'); });
      }
      p.body.appendChild(el('dt', null, c.label));
      p.body.appendChild(dd);
    });
    p.foot.textContent = '';
    var href = tr.getAttribute('data-href');
    if (href) p.foot.appendChild(el('a', { class: 'btn-primary', href: href }, tr.getAttribute('data-href-label') || 'Open full page'));
    var rows = visibleRows(state);
    var pos = rows.indexOf(tr);
    p.root.querySelector('[data-go="-1"]').disabled = pos <= 0;
    p.root.querySelector('[data-go="1"]').disabled = pos < 0 || pos >= rows.length - 1;
    p.foot.appendChild(el('span', { class: 'muted swt-panel-pos' }, (pos + 1) + ' of ' + rows.length));
    var wasHidden = p.root.hidden;
    p.root.hidden = false;
    document.body.classList.add('swt-panel-open');
    if (wasHidden) p.title.focus();
    if (tr.scrollIntoView) tr.scrollIntoView({ block: 'nearest' });
  }

  function stepPanel(dir) {
    if (!panel || !panel.state) return;
    var rows = visibleRows(panel.state);
    var next = rows[rows.indexOf(panel.row) + dir];
    if (next) openPanel(panel.state, next);
  }

  function closePanel(restoreFocus) {
    if (!panel || panel.root.hidden) return;
    panel.root.hidden = true;
    document.body.classList.remove('swt-panel-open');
    var row = panel.row;
    if (row) row.classList.remove('swt-selected');
    panel.row = panel.state = null;
    if (restoreFocus && row && row.isConnected) row.focus();
  }

  /* ------------------------------------------------- row interaction */
  function rowAction(state, tr, e) {
    if (state.panel) { openPanel(state, tr); return; }
    var href = tr.getAttribute('data-href');
    if (!href) return;
    if (e && (e.metaKey || e.ctrlKey || e.button === 1)) global.open(href, '_blank', 'noopener');
    else global.location.href = href;
  }

  function prepareRows(state) {
    var interactive = state.panel || state.hasHref;
    dataRows(state.tbody).forEach(function (tr) {
      if (!(state.panel || tr.hasAttribute('data-href'))) return;
      tr.classList.add('swt-row');
      if (!tr.hasAttribute('tabindex')) tr.tabIndex = 0;
    });
    state.table.classList.toggle('swt-interactive', !!interactive);
  }

  function bindRows(state) {
    var tbody = state.table; // delegate from the table so a replaced tbody keeps working
    tbody.addEventListener('click', function (e) {
      var tr = e.target.closest('tbody tr.swt-row');
      if (!tr || e.target.closest(INTERACTIVE)) return;
      if (String(global.getSelection && global.getSelection()).length) return; // selecting text
      rowAction(state, tr, e);
    });
    tbody.addEventListener('auxclick', function (e) {
      var tr = e.target.closest('tbody tr.swt-row');
      if (tr && e.button === 1 && !e.target.closest(INTERACTIVE) && !state.panel) rowAction(state, tr, e);
    });
    tbody.addEventListener('keydown', function (e) {
      var tr = e.target.closest('tbody tr.swt-row');
      if (!tr || e.target !== tr) return;
      if (e.key === 'Enter') { e.preventDefault(); rowAction(state, tr, e); }
      else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        var rows = visibleRows(state);
        var next = rows[rows.indexOf(tr) + (e.key === 'ArrowDown' ? 1 : -1)];
        if (next) { e.preventDefault(); next.focus(); }
      }
    });
  }

  /* ------------------------------------------------------------ enhance */
  function enhance(table, options) {
    if (!table) return null;
    if (table.getAttribute('data-enhanced') === 'true') { refresh(table); return table._swt; }
    options = options || {};
    var tbody = table.tBodies[0];
    if (!tbody) return null;

    var id = String(++seq);
    table.setAttribute('data-swt-id', id);
    var wrap = table.closest('.table-wrap, .db-table-scroll');
    if (!wrap) {
      wrap = el('div', { class: 'table-wrap' });
      table.parentNode.insertBefore(wrap, table);
      wrap.appendChild(table);
    }
    wrap.classList.add('swt-scroll');

    var state = {
      id: id, table: table, tbody: tbody, wrap: wrap,
      cols: readColumns(table),
      labels: labels(table),
      server: table.hasAttribute('data-server'),
      panel: table.hasAttribute('data-panel'),
      urlState: table.hasAttribute('data-url-state'),
      searchInput: options.searchInput || (table.getAttribute('data-search') ? document.querySelector(table.getAttribute('data-search')) : null),
      countEl: options.countEl || (table.getAttribute('data-count') ? document.querySelector(table.getAttribute('data-count')) : null),
      filters: {}, sortIndex: null, sortDesc: false, sortType: 'auto',
      style: el('style'),
      storeKey: table.id ? 'swt-cols:' + global.location.pathname.split('/')[1] + ':' + table.id : null
    };
    state.hasHref = !!tbody.querySelector('tr[data-href]');
    document.head.appendChild(state.style);

    var saved = state.storeKey && store.get(state.storeKey);
    if (saved) state.cols.forEach(function (c) { if (c.index && typeof saved[c.key] === 'boolean') c.hidden = saved[c.key]; });

    state.cols.forEach(function (c) { addSortButton(state, c); });
    if (wantToolbar(state)) buildToolbar(state);
    if (state.searchInput) {
      state.searchInput.addEventListener('input', function () { applyVisibility(state); writeUrl(state); });
      state.searchInput.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && state.searchInput.value) { e.preventDefault(); clearAll(state); }
        if (e.key === 'ArrowDown') { var r = visibleRows(state)[0]; if (r && r.classList.contains('swt-row')) { e.preventDefault(); r.focus(); } }
      });
    }
    readUrl(state);
    buildFilterOptions(state);
    (state.filterSelects || []).forEach(function (s) { s.classList.toggle('is-set', !!s.value); });
    applyColumns(state);
    prepareRows(state);
    bindRows(state);

    table.setAttribute('data-enhanced', 'true');
    table._swt = state;

    var initial = state.pendingSort;
    if (!initial) state.cols.forEach(function (c) {
      var d = c.th.getAttribute('data-default-sort');
      if (d && !initial) initial = { c: c, desc: d === 'desc' };
    });
    if (initial && !state.server) sortDom(state, initial.c.index, initial.c.type, initial.desc);
    else applyVisibility(state);
    return state;
  }

  function refresh(table) {
    if (!table) return;
    if (table.getAttribute('data-enhanced') !== 'true') { enhance(table); return; }
    var state = table._swt;
    if (!state) return;
    state.tbody = table.tBodies[0];
    state.hasHref = !!state.tbody.querySelector('tr[data-href]');
    if (panel && panel.state === state) closePanel(false);
    buildFilterOptions(state);
    prepareRows(state);
    if (state.sortIndex != null) sortDom(state, state.sortIndex, state.sortType, state.sortDesc);
    else applyVisibility(state);
  }

  function enhanceAll(root) {
    Array.prototype.forEach.call((root || document).querySelectorAll('table[data-enhance="table"]'), function (t) { enhance(t); });
  }

  global.StreamWatchTables = {
    enhance: enhance,
    enhanceAll: enhanceAll,
    refresh: refresh,
    compare: compareValues,
    detectType: detectType,
    closePanel: closePanel
  };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { enhanceAll(document); });
  else enhanceAll(document);
})(window);
