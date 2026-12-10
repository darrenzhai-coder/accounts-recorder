/* ==========================================================================
 * 记账账单系统 · 前端逻辑（原生 JS，零依赖、无 CDN、无构建步骤）
 * --------------------------------------------------------------------------
 * 后端契约：docs/接口契约.md §3（全部走相对路径 fetch，不 mock）
 *   GET  /api/sources            POST /api/ingest
 *   GET  /api/run/{id}?freq=     POST /api/run/{id}/correct
 *   POST /api/run/{id}/export    GET  /api/run/{id}/download?file=
 *   GET/PUT /api/settings        POST /api/settings/reset
 *   GET  /api/runs               GET  /api/health
 *
 * 设计约束
 *   · 动效层（文件末尾 IIFE）只操作 DOM 与 CSS 类，任何异常都不得影响功能；
 *     隐藏态只存在于 CSS 的 prefers-reduced-motion: no-preference 内，
 *     静态 HTML 与 JS 都不写内联 opacity:0，JS 失效时页面依然可读。
 *   · 数字滚动元素的初始文本就是终值（HTML/模板给出），滚动只是视觉插值。
 *   · 隐私：只渲染后端返回的脱敏值；不渲染交易单号/商户单号，不做任何还原尝试。
 * ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 工具 */
function $(sel, root) { return (root || document).querySelector(sel); }
function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

function esc(value) {
  return String(value === null || value === undefined ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

/** 金额格式化：始终两位小数，带千分位。非法值原样转义返回。 */
function money(value) {
  var num = Number(value);
  if (value === null || value === undefined || value === '' || !isFinite(num)) {
    return esc(value === null || value === undefined ? '—' : value);
  }
  return num.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function num(value) {
  var n = Number(value);
  return isFinite(n) ? n.toLocaleString('zh-CN') : esc(value);
}

function pct(value) {
  var n = Number(value);
  if (!isFinite(n)) return '—';
  return (n <= 1 ? n * 100 : n).toFixed(1) + '%';
}

/** 去掉毫秒/多余部分，只保留 YYYY-MM-DD HH:MM:SS。 */
function shortTime(value) {
  var text = String(value === null || value === undefined ? '' : value);
  return text.replace('T', ' ').slice(0, 19);
}

function toast(message, kind) {
  var el = $('#toast');
  if (!el) return;
  el.textContent = String(message);
  el.className = 'toast' + (kind === 'err' ? ' err' : (kind === 'ok' ? ' ok' : ''));
  window.clearTimeout(toast._timer);
  toast._timer = window.setTimeout(function () { el.classList.add('hidden'); }, 4200);
}

/** 后端错误对象 → 人能照着做的一句话。 */
function errDetail(err) {
  var payload = (err && err.payload) || {};
  var parts = [];
  if (Array.isArray(payload.details)) parts = parts.concat(payload.details.filter(Boolean));
  if (Array.isArray(payload.fields)) parts = parts.concat(payload.fields.filter(Boolean));
  if (payload.detail) parts.push(payload.detail);
  if (payload.error) parts.push(payload.error);
  if (payload.hint) parts.push(payload.hint);
  var seen = {};
  var uniq = [];
  parts.forEach(function (part) {
    var text = String(part).trim();
    if (text && !seen[text]) { seen[text] = 1; uniq.push(text); }
  });
  if (!uniq.length && err && err.message) uniq.push(err.message);
  return uniq.length ? '（' + uniq.join('；') + '）' : '';
}

/* ------------------------------------------------------------------ 网络 */
async function api(path, options) {
  var opts = Object.assign({ method: 'GET' }, options || {});
  var res = await fetch(path, opts);
  var type = res.headers.get('Content-Type') || '';
  var data = null;
  if (type.indexOf('application/json') >= 0) {
    try { data = await res.json(); } catch (e) { data = null; }
  } else {
    data = await res.text();
  }
  if (!res.ok) {
    var err = new Error((data && data.error) ? data.error : ('HTTP ' + res.status));
    err.status = res.status;
    err.payload = data;
    throw err;
  }
  return data;
}

function jsonPost(path, body, method) {
  return api(path, {
    method: method || 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {})
  });
}

/* ---------------------------------------------------------------- 状态 */
var THEME_KEY = 'acct.theme';
var state = {
  sources: [],          // GET /api/sources 的 items
  selected: {},         // path -> true（本地探测勾选）
  autoSelected: false,  // 是否已做过「默认勾选可解析文件」
  picked: [],           // 用户通过拖放/选择框拿到的 File 对象
  run: null,            // 当前 RunResult（含 txns）
  runs: [],             // GET /api/runs
  settings: null,
  taxonomy: [],
  busy: false
};

var FLAG_LABELS = {
  duplicate: '疑似重复',
  closed: '交易关闭',
  refund: '已退款',
  low_confidence: '低置信度',
  masked: '含脱敏信息',
  neutral: '不计收支',
  amount_outlier: '金额异常'
};
var FLAG_KIND = {
  duplicate: 'err', closed: 'warn', refund: 'warn',
  low_confidence: 'warn', masked: 'info', neutral: 'info', amount_outlier: 'err'
};

/* ---------------------------------------------------------- 主题三态切换 */
function systemPrefersDark() {
  try {
    return !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
  } catch (e) { return false; }
}

function applyTheme(mode) {
  if (mode !== 'light' && mode !== 'dark' && mode !== 'auto') mode = 'auto';
  var dark = mode === 'dark' || (mode === 'auto' && systemPrefersDark());
  var root = document.documentElement;
  root.setAttribute('data-theme', dark ? 'dark' : 'light');
  root.setAttribute('data-theme-mode', mode);
  $$('#theme-toggle .seg-btn').forEach(function (btn) {
    var on = btn.getAttribute('data-theme-mode') === mode;
    btn.setAttribute('aria-checked', on ? 'true' : 'false');
    btn.classList.toggle('active', on);
  });
  var select = $('#set-theme');
  if (select) select.value = mode;
  try { window.localStorage.setItem(THEME_KEY, mode); } catch (e) { /* 私密模式忽略 */ }
  if (window.__motion && window.__motion.placeSegIndicator) window.__motion.placeSegIndicator();
}

function currentTheme() {
  var fromDom = document.documentElement.getAttribute('data-theme-mode');
  if (fromDom === 'light' || fromDom === 'dark' || fromDom === 'auto') return fromDom;
  try {
    var stored = window.localStorage.getItem(THEME_KEY);
    if (stored === 'light' || stored === 'dark' || stored === 'auto') return stored;
  } catch (e) { /* ignore */ }
  return 'auto';
}

function bindTheme() {
  var group = $('#theme-toggle');
  if (group) {
    group.addEventListener('click', function (event) {
      var node = event.target;
      var btn = node && node.closest ? node.closest('.seg-btn') : null;
      if (!btn) return;
      applyTheme(btn.getAttribute('data-theme-mode'));
    });
    group.addEventListener('keydown', function (event) {
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
      var order = ['light', 'dark', 'auto'];
      var idx = order.indexOf(currentTheme());
      idx = event.key === 'ArrowRight' ? (idx + 1) % order.length : (idx + order.length - 1) % order.length;
      applyTheme(order[idx]);
    });
  }
  var select = $('#set-theme');
  if (select) select.addEventListener('change', function () { applyTheme(select.value); });
  try {
    if (window.matchMedia) {
      var query = window.matchMedia('(prefers-color-scheme: dark)');
      var onChange = function () { if (currentTheme() === 'auto') applyTheme('auto'); };
      if (query.addEventListener) query.addEventListener('change', onChange);
      else if (query.addListener) query.addListener(onChange);
    }
  } catch (e) { /* ignore */ }
}

/* -------------------------------------------------------- ① 源文件选择 */
function bindDropzone() {
  var zone = $('#dropzone');
  var input = $('#file-input');
  if (!zone || !input) return;

  input.addEventListener('change', function () {
    pickFiles(input.files);
    input.value = '';
  });
  ['dragenter', 'dragover'].forEach(function (name) {
    zone.addEventListener(name, function (event) {
      event.preventDefault();
      zone.classList.add('dragover');
    });
  });
  ['dragleave', 'drop'].forEach(function (name) {
    zone.addEventListener(name, function (event) {
      event.preventDefault();
      zone.classList.remove('dragover');
    });
  });
  zone.addEventListener('drop', function (event) {
    pickFiles(event.dataTransfer && event.dataTransfer.files);
  });
}

function pickFiles(fileList) {
  var files = Array.prototype.slice.call(fileList || []);
  if (!files.length) return;
  state.picked = files;
  var total = files.reduce(function (sum, file) { return sum + (file.size || 0); }, 0);
  $('#picked-file').textContent = '已选择 ' + files.length + ' 个文件：'
    + files.map(function (f) { return f.name; }).join('、')
    + '（' + Math.max(1, Math.round(total / 1024)) + ' KB）';
  toast('已选择 ' + files.length + ' 个文件，点「开始解析账单」上传', 'ok');
}

async function loadSources() {
  var list = $('#source-list');
  var dirHint = $('#source-dir-hint');
  var errorBox = $('#source-error');
  if (errorBox) errorBox.textContent = '';
  try {
    var data = await api('/api/sources');
    state.sources = Array.isArray(data && data.items) ? data.items : [];
    // 探测到的可解析文件**默认全选**：用户打开页面就是想直接解析，
    // 不该先猜「要点哪个勾」。曾有缺陷：默认不勾选，点「开始解析账单」只会得到
    // 一句"请先选择本地探测文件…"，用户看到的就是"解析失败"。
    // 只在首次探测时默认勾选，之后保留用户的手动选择/取消。
    if (!state.autoSelected) {
      state.sources.forEach(function (item) {
        var path = String(item.path || '');
        if (path && Number(item.count || 0) > 0) state.selected[path] = true;
      });
      state.autoSelected = true;
    }
    if (dirHint) dirHint.textContent = '本地源目录：' + ((data && data.dir) || '（未配置）')
      + '，共 ' + state.sources.length + ' 个可识别文件'
      + (state.sources.length ? '（可解析文件已默认勾选，直接点「开始解析账单」即可）' : '');
    renderSources();
    var backendErrors = (data && Array.isArray(data.errors)) ? data.errors : [];
    if (backendErrors.length && errorBox) errorBox.textContent = '部分目录读取失败：' + backendErrors.join('；');
    return true;
  } catch (err) {
    state.sources = [];
    renderSources();
    if (dirHint) dirHint.textContent = '本地源目录探测不可用。';
    if (errorBox) errorBox.textContent = '读取 /api/sources 失败' + errDetail(err);
    return false;
  }
}

function declaredText(item) {
  var declared = (item && item.declared) || null;
  if (!declared) return '';
  var parts = [];
  if (declared.total_count !== undefined && declared.total_count !== null) {
    parts.push('自述 ' + num(declared.total_count) + ' 笔');
  }
  var byDirection = declared.by_direction || {};
  Object.keys(byDirection).forEach(function (key) {
    var value = byDirection[key];
    if (Array.isArray(value)) parts.push(key + ' ' + num(value[0]) + ' 笔 ' + money(value[1]));
  });
  if (declared.period_start || declared.period_end) {
    parts.push('期间 ' + (declared.period_start || '?') + ' ~ ' + (declared.period_end || '?'));
  }
  return parts.join(' · ');
}

function renderSources() {
  var list = $('#source-list');
  if (!list) return;
  if (!state.sources.length) {
    list.innerHTML = '<li class="src-item"><span class="src-meta">未探测到可识别的账单文件（把文件拖到上方区域也可以直接解析）。</span></li>';
    return;
  }
  list.innerHTML = state.sources.map(function (item) {
    var path = String(item.path || '');
    var on = !!state.selected[path];
    var warn = (Array.isArray(item.warnings) && item.warnings.length)
      ? '<span class="badge badge-warn">告警 ' + item.warnings.length + '</span>' : '';
    return '<li class="src-item' + (on ? ' is-selected' : '') + '">'
      + '<label class="src-main" style="display:flex;gap:8px;align-items:center;cursor:pointer">'
      + '<input type="checkbox" class="src-check" data-path="' + esc(path) + '"' + (on ? ' checked' : '') + '>'
      + '<span><span class="src-name">' + esc(item.name || path) + '</span>'
      + '<span class="src-meta"> · ' + esc(item.source || '未知来源')
      + ' · ' + num(item.count || 0) + ' 行 · ' + Math.max(1, Math.round(Number(item.size || 0) / 1024)) + ' KB</span></span>'
      + '</label>'
      + '<span class="src-meta">' + esc(declaredText(item)) + '</span>'
      + '<span class="src-right">' + warn + '</span>'
      + '</li>';
  }).join('');
}

function bindSourceList() {
  var list = $('#source-list');
  if (!list) return;
  list.addEventListener('change', function (event) {
    var node = event.target;
    if (!node || !node.classList || !node.classList.contains('src-check')) return;
    var path = node.getAttribute('data-path');
    if (node.checked) state.selected[path] = true;
    else delete state.selected[path];
    var item = node.closest ? node.closest('.src-item') : null;
    if (item) item.classList.toggle('is-selected', !!node.checked);
  });
}

function selectedPaths() {
  return Object.keys(state.selected).filter(function (key) { return state.selected[key]; });
}

/* -------------------------------------------------------------- ② 参数 */
function fillOptions(options) {
  var opts = options || {};
  if (opts.freq && $('#freq')) $('#freq').value = opts.freq;
  if (opts.fmt && $('#fmt')) $('#fmt').value = opts.fmt;
  if (opts.layout && $('#layout')) $('#layout').value = opts.layout;
  if (opts.start !== undefined && $('#start-date')) $('#start-date').value = opts.start || '';
  if (opts.end !== undefined && $('#end-date')) $('#end-date').value = opts.end || '';
}

function currentOptions() {
  return {
    freq: ($('#freq') && $('#freq').value) || 'month',
    start: ($('#start-date') && $('#start-date').value) || '',
    end: ($('#end-date') && $('#end-date').value) || '',
    fmt: ($('#fmt') && $('#fmt').value) || 'xlsx',
    layout: ($('#layout') && $('#layout').value) || 'long'
  };
}

function renderTaxonomy(list) {
  state.taxonomy = Array.isArray(list) ? list.slice() : [];
  var view = $('#taxonomy-view');
  if (view) view.value = state.taxonomy.join('\n');
  var chips = $('#taxonomy-chips');
  if (chips) {
    chips.innerHTML = state.taxonomy.length
      ? state.taxonomy.map(function (name) { return '<span class="flag">' + esc(name) + '</span>'; }).join('')
      : '<span class="flag">分类体系未加载</span>';
  }
  var editor = $('#set-taxonomy');
  if (editor && document.activeElement !== editor) editor.value = state.taxonomy.join('\n');
}

/* ------------------------------------------------------------ ③ 解析流程 */
function setBusy(on, text) {
  state.busy = !!on;
  var bar = $('#busy');
  if (bar) {
    bar.classList.toggle('hidden', !on);
    var label = $('.busy-text', bar);
    if (label && text) label.textContent = text;
  }
  ['#ingest-btn', '#export-btn', '#refresh-sources', '#refresh-runs'].forEach(function (sel) {
    var btn = $(sel);
    if (btn) btn.disabled = !!on;
  });
}

async function doIngest() {
  if (state.busy) return;
  var files = state.picked;
  var paths = selectedPaths();
  if (!files.length && !paths.length) {
    toast('未选择任何账单文件：请在列表里勾选，或把文件拖到上方虚线框', 'err');
    return;
  }
  setBusy(true, files.length ? '正在上传并解析…' : '正在解析本地文件…');
  try {
    var run;
    if (files.length) {
      var form = new FormData();
      files.forEach(function (file) { form.append('files', file, file.name); });
      run = await api('/api/ingest', { method: 'POST', body: form });
    } else {
      run = await jsonPost('/api/ingest', { paths: paths });
    }
    toast(files.length ? '解析完成' : '解析完成（本地文件）', 'ok');
    state.picked = [];
    var picked = $('#picked-file');
    if (picked) picked.textContent = '未选择文件';
    await openRun(run);
    if (run && run.run_id) loadRuns();
  } catch (err) {
    // 不只是转瞬即逝的 toast：把失败原因留在页面上，用户能看清、能复制给我排查
    var reason = '解析失败' + errDetail(err);
    toast(reason, 'err');
    var box = $('#source-error');
    if (box) box.textContent = reason;
  } finally {
    setBusy(false);
  }
}

/** 打开一个 RunResult（来自 ingest 响应或 GET /api/run/{id}）。 */
async function openRun(run) {
  var freq = currentOptions().freq;
  // ingest 响应按当前 freq 聚合；若缺失 txns 或粒度不同，再取一次 run 视图。
  if (!run || !Array.isArray(run.txns)) {
    if (!run || !run.run_id) { toast('后端未返回可用的运行结果', 'err'); return; }
    try {
      run = await api('/api/run/' + encodeURIComponent(run.run_id) + '?freq=' + encodeURIComponent(freq));
    } catch (err) {
      toast('读取运行结果失败' + errDetail(err), 'err');
      return;
    }
  }
  state.run = run;
  renderRun();
}

async function reloadRun() {
  if (!state.run || !state.run.run_id) return;
  try {
    var run = await api('/api/run/' + encodeURIComponent(state.run.run_id)
      + '?freq=' + encodeURIComponent(currentOptions().freq));
    state.run = run;
    renderRun();
  } catch (err) {
    toast('刷新运行结果失败' + errDetail(err), 'err');
  }
}

/* ------------------------------------------------------------ 结果渲染 */
function badge(text, kind) {
  return '<span class="badge' + (kind ? ' badge-' + kind : '') + '">' + esc(text) + '</span>';
}

function flagChips(flags) {
  if (!Array.isArray(flags) || !flags.length) return '<span class="hint">—</span>';
  return '<span class="flags">' + flags.map(function (flag) {
    var key = String(flag).toLowerCase();
    var kind = FLAG_KIND[key] || 'info';
    return '<span class="flag flag-' + kind + '">' + esc(FLAG_LABELS[key] || flag) + '</span>';
  }).join('') + '</span>';
}

function auditOf(run) {
  return (run && run.audit) || {};
}

function findingCount(audit) {
  return Array.isArray(audit.findings) ? audit.findings.length : 0;
}

function problemCount(audit) {
  if (!Array.isArray(audit.findings)) return 0;
  return audit.findings.filter(function (finding) {
    var level = String(finding && finding.level || '').toLowerCase();
    return level === 'error' || level === 'warn' || level === 'warning';
  }).length;
}

function renderAudit(run) {
  var section = $('#audit-section');
  var audit = auditOf(run);
  var summary = $('#audit-summary');
  var reconcile = $('#audit-reconcile');
  var findings = $('#audit-findings');
  if (!section || !summary) return;
  section.classList.remove('hidden');

  var ok = audit.ok === true;
  var items = Array.isArray(audit.reconcile) ? audit.reconcile : [];
  var problems = problemCount(audit);
  var total = findingCount(audit);
  var stat = run && run.summary ? run.summary : {};
  var expense = stat.expense || { count: 0, sum: 0 };
  var income = stat.income || { count: 0, sum: 0 };
  var neutral = stat.neutral || { count: 0, sum: 0 };

  summary.innerHTML = ''
    + '<div class="stat"><span class="stat-label">对账结论</span>'
    + '<strong>' + (ok ? '通过' : '需复核') + '</strong>'
    + '<small>' + badge(ok ? 'audit.ok = true' : 'audit.ok = false', ok ? 'ok' : 'err')
    + ' · 复核项 ' + num(problems) + ' / 发现 ' + num(total) + '</small></div>'
    + '<div class="stat"><span class="stat-label">支出</span>'
    + '<strong><span class="count-up" data-count="' + (Number(expense.sum) || 0) + '" data-decimals="2" data-prefix="¥" data-money="1">'
    + '¥' + money(expense.sum) + '</span></strong>'
    + '<small>' + num(expense.count) + ' 笔</small></div>'
    + '<div class="stat"><span class="stat-label">收入</span>'
    + '<strong><span class="count-up" data-count="' + (Number(income.sum) || 0) + '" data-decimals="2" data-prefix="¥" data-money="1">'
    + '¥' + money(income.sum) + '</span></strong>'
    + '<small>' + num(income.count) + ' 笔</small></div>'
    + '<div class="stat"><span class="stat-label">不计收支</span>'
    + '<strong><span class="count-up" data-count="' + (Number(neutral.sum) || 0) + '" data-decimals="2" data-prefix="¥" data-money="1">'
    + '¥' + money(neutral.sum) + '</span></strong>'
    + '<small>' + num(neutral.count) + ' 笔</small></div>'
    + '<div class="stat"><span class="stat-label">明细行</span>'
    + '<strong><span class="count-up" data-count="' + (Array.isArray(run.txns) ? run.txns.length : 0) + '">'
    + num(Array.isArray(run.txns) ? run.txns.length : 0) + '</span></strong>'
    + '<small>运行 ' + esc(shortTime(run.created_at)) + '</small></div>';

  if (reconcile) {
    if (!items.length) {
      reconcile.innerHTML = '<p class="hint">对账表为空。</p>';
    } else {
      reconcile.innerHTML = '<table class="data-table"><caption class="hint">自述统计 vs 实际解析（逐源逐方向）</caption>'
        + '<thead><tr><th>源</th><th>方向</th><th class="num">自述笔数</th><th class="num">解析笔数</th>'
        + '<th class="num">笔数差额</th><th class="num">自述金额</th><th class="num">解析金额</th>'
        + '<th class="num">金额差额</th><th>是否一致</th></tr></thead><tbody>'
        + items.map(function (row) {
          var good = row && row.ok === true;
          return '<tr class="' + (good ? '' : 'row-err') + '">'
            + '<td>' + esc(row && row.source) + '</td>'
            + '<td>' + esc(row && row.direction) + '</td>'
            + '<td class="num">' + num(row && row.declared_count) + '</td>'
            + '<td class="num">' + num(row && row.parsed_count) + '</td>'
            + '<td class="num">' + num(row && row.count_delta) + '</td>'
            + '<td class="num">' + money(row && row.declared_sum) + '</td>'
            + '<td class="num">' + money(row && row.parsed_sum) + '</td>'
            + '<td class="num">' + money(row && row.sum_delta) + '</td>'
            + '<td>' + badge(good ? '一致' : '不一致', good ? 'ok' : 'err') + '</td></tr>';
        }).join('') + '</tbody></table>';
    }
  }

  if (findings) {
    var list = Array.isArray(audit.findings) ? audit.findings : [];
    if (!list.length) {
      findings.innerHTML = '<p class="hint">审计无发现。</p>';
    } else {
      findings.innerHTML = '<h3>审计发现（' + list.length + '）</h3>'
        + '<div class="table-wrap"><table class="data-table">'
        + '<thead><tr><th>级别</th><th>代码</th><th>说明</th><th>关联交易</th></tr></thead><tbody>'
        + list.map(function (finding) {
          var level = String(finding && finding.level || 'info').toLowerCase();
          var kind = level === 'error' ? 'err' : (level === 'warn' || level === 'warning' ? 'warn' : 'brand');
          var ids = Array.isArray(finding && finding.txn_ids) ? finding.txn_ids : [];
          return '<tr class="' + (level === 'error' ? 'row-err' : (level === 'warn' ? 'row-warn' : '')) + '">'
            + '<td>' + badge(level, kind) + '</td>'
            + '<td class="mono">' + esc(finding && finding.code) + '</td>'
            + '<td>' + esc(finding && finding.message) + '</td>'
            + '<td class="mono">' + (ids.length ? esc(ids.slice(0, 4).join(', ')) : '—')
            + (ids.length > 4 ? ' …' : '') + '</td></tr>';
        }).join('') + '</tbody></table></div>';
    }
  }
}

function renderCategories(run) {
  var section = $('#category-section');
  var bars = $('#category-bars');
  var table = $('#category-table');
  var summary = (run && run.summary) || {};
  var totals = summary.category_totals || {};
  var entries = Object.keys(totals).map(function (key) {
    return { name: key, value: Number(totals[key]) || 0 };
  }).filter(function (entry) { return entry.value !== 0; });
  entries.sort(function (a, b) { return b.value - a.value; });
  if (!section || !bars || !table) return;
  section.classList.remove('hidden');
  if (!entries.length) {
    bars.innerHTML = '<p class="hint">本次没有非零分类合计。</p>';
    table.innerHTML = '';
    return;
  }
  var max = entries.reduce(function (acc, entry) { return Math.max(acc, entry.value); }, 0) || 1;
  bars.innerHTML = entries.map(function (entry) {
    return '<div class="bar-row"><span>' + esc(entry.name) + '</span>'
      + '<span class="bar-track"><span class="bar-fill" data-width="'
      + ((entry.value / max) * 100).toFixed(2) + '"></span></span>'
      + '<span class="num">¥' + money(entry.value) + '</span></div>';
  }).join('');
  table.innerHTML = '<table class="data-table"><thead><tr><th>分类</th><th class="num">支出合计</th><th class="num">占比</th></tr></thead><tbody>'
    + entries.map(function (entry) {
      var sum = entries.reduce(function (acc, e) { return acc + e.value; }, 0) || 1;
      return '<tr><td>' + esc(entry.name) + '</td><td class="num">¥' + money(entry.value) + '</td>'
        + '<td class="num">' + ((entry.value / sum) * 100).toFixed(1) + '%</td></tr>';
    }).join('')
    + '</tbody></table>';
}

function renderPeriods(run) {
  var section = $('#period-section');
  var box = $('#period-table');
  var summary = (run && run.summary) || {};
  var periods = Array.isArray(summary.periods) ? summary.periods : [];
  var categories = state.taxonomy.slice();
  if (!section || !box) return;
  section.classList.remove('hidden');
  if (!periods.length) {
    box.innerHTML = '<p class="hint">期间汇总为空。</p>';
    return;
  }
  var head = '<tr><th>期间</th><th class="num">支出合计</th><th class="num">收入合计</th><th class="num">笔数</th>'
    + categories.map(function (name) { return '<th class="num">' + esc(name) + '</th>'; }).join('') + '</tr>';
  var body = periods.map(function (period) {
    var byCategory = (period && period.by_category) || {};
    return '<tr><td class="mono">' + esc(period && period.period) + '</td>'
      + '<td class="num">¥' + money(period && period.expense) + '</td>'
      + '<td class="num">¥' + money(period && period.income) + '</td>'
      + '<td class="num">' + num(period && period.count) + '</td>'
      + categories.map(function (name) {
        var value = Number(byCategory[name]) || 0;
        return '<td class="num">' + (value ? '¥' + money(value) : '—') + '</td>';
      }).join('') + '</tr>';
  }).join('');
  box.innerHTML = '<table class="data-table"><caption class="hint">粒度：'
    + esc(currentOptions().freq) + ' · 共 ' + periods.length + ' 个期间</caption>'
    + '<thead>' + head + '</thead><tbody>' + body + '</tbody></table>';
}

function renderTxns(run) {
  var section = $('#txn-section');
  var box = $('#txn-table');
  var txns = Array.isArray(run && run.txns) ? run.txns : [];
  if (!section || !box) return;
  section.classList.remove('hidden');
  if (!txns.length) {
    box.innerHTML = '<p class="hint">没有明细行。</p>';
    return;
  }
  var rows = txns.slice(0, 500).map(function (txn, index) {
    var confidence = Number(txn.confidence);
    var low = isFinite(confidence) && confidence < 0.55;
    var flagged = Array.isArray(txn.flags) && txn.flags.length > 0;
    var rowClass = '';
    if (flagged) {
      rowClass = txns.length && Array.isArray(txn.flags)
        && txn.flags.some(function (f) { var k = String(f).toLowerCase(); return k === 'duplicate' || k === 'amount_outlier'; })
        ? 'row-err' : 'row-warn';
    }
    // 分类列只显示分类名。分类依据（规则/候选）不再逐行堆在这里——248 行下来噪音很大。
    // 需要时到「设置 → 分类规则 → 查看分类规则」按需查看；逐笔理由仍保留在导出文件
    // 的「明细」sheet「分类理由」列里，信息没有丢失。
    return '<tr class="' + (rowClass ? rowClass + ' ' : '') + 'row-cascade" style="--row-i:' + (index % 12) + '">'
      + '<td class="mono nowrap">' + esc(shortTime(txn.time)) + '</td>'
      + '<td>' + esc(txn.source) + '</td>'
      + '<td>' + esc(txn.direction) + '</td>'
      + '<td>' + esc(txn.category || '未分类') + '</td>'
      + '<td class="num">¥' + money(txn.amount) + '</td>'
      + '<td>' + esc(txn.counterparty) + '</td>'
      + '<td>' + esc(txn.product) + '</td>'
      + '<td>' + esc(txn.pay_method) + '</td>'
      + '<td>' + esc(txn.status) + '</td>'
      + '<td class="num' + (low ? ' conf-low' : '') + '">' + pct(txn.confidence) + '</td>'
      + '<td>' + flagChips(txn.flags) + '</td>'
      + '<td><button type="button" class="ghost tiny correct-btn" data-txn-id="' + esc(txn.txn_id)
      + '" aria-label="修改该笔交易的分类">改</button></td>'
      + '</tr>';
  }).join('');
  box.innerHTML = '<table class="data-table"><caption class="hint">共 ' + txns.length + ' 行'
    + (txns.length > 500 ? '（表格仅显示前 500 行）' : '') + '；金额与账号均为后端脱敏值</caption>'
    + '<thead><tr><th>时间</th><th>来源</th><th>收/支</th><th>分类</th><th class="num">金额</th>'
    + '<th>交易对方</th><th>商品</th><th>支付方式</th><th>状态</th><th class="num">置信度</th>'
    + '<th>标记</th><th>操作</th></tr></thead><tbody>' + rows + '</tbody></table>';
}

function renderExport(run) {
  var section = $('#export-section');
  if (!section) return;
  section.classList.remove('hidden');
  var status = $('#export-status');
  if (status) status.textContent = '';
  var box = $('#export-downloads');
  if (box) box.textContent = '';
}

function renderRun() {
  var run = state.run;
  var empty = $('#empty-state');
  var runBadge = $('#run-badge');
  if (!run) {
    if (empty) empty.classList.remove('hidden');
    if (runBadge) { runBadge.textContent = '尚未运行'; runBadge.className = 'badge'; }
    return;
  }
  if (empty) empty.classList.add('hidden');
  if (runBadge) {
    var audit = auditOf(run);
    runBadge.textContent = (audit.ok ? '对账通过' : '对账需复核') + ' · ' + shortTime(run.created_at);
    runBadge.className = 'badge ' + (audit.ok ? 'badge-ok' : 'badge-err');
  }
  renderAudit(run);
  renderCategories(run);
  renderPeriods(run);
  renderTxns(run);
  renderExport(run);
  motionInit();
}

/* ----------------------------------------------------------- 纠正分类 */
async function correctTxn(txnId) {
  if (!state.run || !state.run.run_id) return;
  var name = window.prompt('把该笔交易改到哪个分类？', '');
  if (name === null) return;
  var category = String(name).trim();
  if (!category) { toast('分类不能为空', 'err'); return; }
  try {
    var res = await jsonPost('/api/run/' + encodeURIComponent(state.run.run_id) + '/correct', {
      txn_id: txnId,
      category: category
    });
    toast('已更新分类：' + category, 'ok');
    if (res && res.audit) state.run.audit = res.audit;
    if (res && res.txn && Array.isArray(state.run.txns)) {
      state.run.txns = state.run.txns.map(function (txn) {
        return txn.txn_id === txnId ? res.txn : txn;
      });
    }
    renderRun();
    reloadRun();   // 后台对齐汇总（分类合计会随之变化）
  } catch (err) {
    toast('修改分类失败' + errDetail(err), 'err');
  }
}

function bindTxnTable() {
  var box = $('#txn-table');
  if (!box) return;
  box.addEventListener('click', function (event) {
    var node = event.target;
    var btn = node && node.closest ? node.closest('.correct-btn') : null;
    if (!btn) return;
    correctTxn(btn.getAttribute('data-txn-id'));
  });
}

/* ------------------------------------------------------------- 导出 */
async function doExport() {
  if (!state.run || !state.run.run_id) { toast('请先解析账单', 'err'); return; }
  var options = currentOptions();
  var status = $('#export-status');
  setBusy(true, '正在导出…');
  if (status) status.textContent = '导出中…';
  try {
    var result = await jsonPost('/api/run/' + encodeURIComponent(state.run.run_id) + '/export', options);
    var files = [];
    if (result && Array.isArray(result.files)) files = result.files.slice();
    else if (result && result.file) files = [result.file];
    if (result && result.download_url) {
      var box0 = $('#export-downloads');
      if (box0) {
        box0.innerHTML = '<a class="link-btn" href="' + esc(result.download_url) + '" download>下载 '
          + esc(result.filename || result.download_url) + '</a>';
      }
    } else if (files.length) {
      var box = $('#export-downloads');
      if (box) {
        box.innerHTML = files.map(function (file) {
          var name = typeof file === 'string' ? file : (file && (file.name || file.filename)) || '';
          return '<a class="link-btn" href="' + esc(downloadUrl(name)) + '" download>' + esc(name) + '</a>';
        }).join('');
      }
    } else {
      toast('导出完成，但后端未返回文件信息', 'err');
    }
    if (status) {
      status.textContent = '导出完成：' + (result && result.filename ? result.filename : (files.join('、') || '已生成'));
    }
    toast('导出完成', 'ok');
    motionInit();
  } catch (err) {
    if (status) status.textContent = '';
    toast('导出失败' + errDetail(err), 'err');
  } finally {
    setBusy(false);
  }
}

function downloadUrl(name) {
  return '/api/run/' + encodeURIComponent(state.run.run_id) + '/download?file=' + encodeURIComponent(name);
}

/* --------------------------------------------------------- 运行记录 */
async function loadRuns() {
  var box = $('#runs-list');
  var errorBox = $('#runs-error');
  if (errorBox) errorBox.textContent = '';
  try {
    var data = await api('/api/runs');
    state.runs = Array.isArray(data) ? data : (Array.isArray(data && data.items) ? data.items : []);
    if (!box) return;
    if (!state.runs.length) {
      box.innerHTML = '<p class="hint">暂无运行记录。</p>';
      return;
    }
    box.innerHTML = state.runs.map(function (run) {
      var id = run && (run.run_id || run.id) || '';
      var ok = run && run.audit && run.audit.ok === true;
      return '<div class="run-item' + (state.run && state.run.run_id === id ? ' is-selected' : '') + '">'
        + '<span class="mono">' + esc(id) + '</span>'
        + '<span class="badge ' + (ok ? 'badge-ok' : 'badge-warn') + '">' + (ok ? '对账通过' : '需复核') + '</span>'
        + '<span class="hint">' + esc(shortTime(run && run.created_at)) + '</span>'
        + '<span class="run-right"><button type="button" class="ghost small open-run" data-run-id="'
        + esc(id) + '">打开</button></span></div>';
    }).join('');
  } catch (err) {
    if (box) box.innerHTML = '';
    if (errorBox) errorBox.textContent = '读取运行记录失败' + errDetail(err);
  }
}

function bindRuns() {
  var box = $('#runs-list');
  if (!box) return;
  box.addEventListener('click', async function (event) {
    var node = event.target;
    var btn = node && node.closest ? node.closest('.open-run') : null;
    if (!btn) return;
    var id = btn.getAttribute('data-run-id');
    if (!id) return;
    try {
      var run = await api('/api/run/' + encodeURIComponent(id) + '?freq=' + encodeURIComponent(currentOptions().freq));
      state.run = run;
      renderRun();
      loadRuns();
      var root = $('#result-root');
      if (root) root.scrollIntoView({ behavior: prefersReduced() ? 'auto' : 'smooth', block: 'start' });
    } catch (err) {
      toast('打开运行记录失败' + errDetail(err), 'err');
    }
  });
}

/* ------------------------------------------------------------- 设置 */
async function loadSettings() {
  try {
    var data = await api('/api/settings');
    state.settings = data || {};
    var settings = state.settings;
    if ($('#set-freq') && settings.freq) $('#set-freq').value = settings.freq;
    if ($('#set-fmt') && settings.fmt) $('#set-fmt').value = settings.fmt;
    if ($('#set-start')) $('#set-start').value = settings.start || '';
    if (settings.theme) applyTheme(settings.theme);
    if (Array.isArray(settings.taxonomy)) renderTaxonomy(settings.taxonomy);
    // 首次进入：用设置里的默认值填充参数区（用户已改过的输入不覆盖）
    if (!state.run) {
      fillOptions({
        freq: settings.freq, fmt: settings.fmt, layout: settings.layout,
        start: settings.start || '', end: settings.end || ''
      });
    }
  } catch (err) {
    var status = $('#settings-status');
    if (status) status.textContent = '读取设置失败' + errDetail(err);
  }
}

async function loadTaxonomy() {
  try {
    var data = await api('/api/taxonomy');
    var list = Array.isArray(data) ? data : (data && data.taxonomy);
    if (Array.isArray(list) && list.length) renderTaxonomy(list);
  } catch (err) {
    /* 分类体系加载失败不阻断页面；设置里的副本仍是兜底 */
  }
}

async function saveSettings() {
  var taxonomy = String(($('#set-taxonomy') && $('#set-taxonomy').value) || '')
    .split('\n').map(function (line) { return line.trim(); })
    .filter(function (line) { return !!line; });
  var patch = {
    theme: ($('#set-theme') && $('#set-theme').value) || 'auto',
    freq: ($('#set-freq') && $('#set-freq').value) || 'month',
    fmt: ($('#set-fmt') && $('#set-fmt').value) || 'xlsx',
    start: ($('#set-start') && $('#set-start').value) || '',
    taxonomy: taxonomy
  };
  var status = $('#settings-status');
  try {
    var data = await api('/api/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch)
    });
    state.settings = data || patch;
    if (Array.isArray(taxonomy) && taxonomy.length) renderTaxonomy(taxonomy);
    fillOptions({ freq: data && data.freq, fmt: data && data.fmt, start: data && data.start });
    if (data && data.theme) applyTheme(data.theme);
    if (status) status.textContent = '已保存';
    toast('设置已保存', 'ok');
    closeSettings();
  } catch (err) {
    if (status) status.textContent = '保存失败' + errDetail(err);
    toast('保存设置失败' + errDetail(err), 'err');
  }
}

async function resetSettings() {
  var status = $('#settings-status');
  try {
    var data = await api('/api/settings/reset', { method: 'POST' });
    state.settings = data || {};
    if (data && data.theme) applyTheme(data.theme);
    if (data && Array.isArray(data.taxonomy)) renderTaxonomy(data.taxonomy);
    fillOptions({ freq: data && data.freq, fmt: data && data.fmt, start: data && data.start });
    if ($('#set-start')) $('#set-start').value = (data && data.start) || '';
    if (status) status.textContent = '已恢复默认';
    toast('设置已恢复默认', 'ok');
  } catch (err) {
    if (status) status.textContent = '恢复默认失败' + errDetail(err);
  }
}

/* 抽屉开关（Esc 关闭、点遮罩关闭、焦点回到触发按钮） */
function isSettingsOpen() {
  var panel = $('#settings-panel');
  return !!(panel && panel.classList.contains('open'));
}

function openSettings() {
  var panel = $('#settings-panel');
  if (!panel) return;
  panel.classList.add('open');
  panel.setAttribute('aria-hidden', 'false');
  var first = $('#settings-close');
  if (first) first.focus();
  motionInit();
}

function closeSettings() {
  var panel = $('#settings-panel');
  if (!panel) return;
  panel.classList.remove('open');
  panel.setAttribute('aria-hidden', 'true');
  var btn = $('#settings-btn');
  if (btn) btn.focus();
}

function bindSettings() {
  var openBtn = $('#settings-btn');
  var closeBtn = $('#settings-close');
  var panel = $('#settings-panel');
  if (openBtn) openBtn.addEventListener('click', openSettings);
  if (closeBtn) closeBtn.addEventListener('click', closeSettings);
  if (panel) {
    panel.addEventListener('click', function (event) {
      if (event.target === panel) closeSettings();
    });
  }
  var save = $('#settings-save');
  if (save) save.addEventListener('click', saveSettings);
  var reset = $('#settings-reset');
  if (reset) reset.addEventListener('click', resetSettings);
  var rulesBtn = $('#view-rules-btn');
  if (rulesBtn) rulesBtn.addEventListener('click', toggleRulesView);
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape' && isSettingsOpen()) closeSettings();
  });
}

/* ---- 分类规则：设置里按需查看（明细表不再逐行显示分类依据）--------------- */
async function toggleRulesView() {
  var box = $('#rules-view');
  var btn = $('#view-rules-btn');
  if (!box) return;
  if (!box.classList.contains('hidden')) {          // 再点一次收起
    box.classList.add('hidden');
    if (btn) btn.textContent = '查看分类规则';
    return;
  }
  box.classList.remove('hidden');
  if (btn) btn.textContent = '收起分类规则';
  box.textContent = '正在读取分类规则…';
  try {
    var data = await api('/api/rules');
    var rules = (data && Array.isArray(data.rules)) ? data.rules : [];
    if (!rules.length) {
      box.innerHTML = '<p class="hint">没有可显示的规则。</p>';
      return;
    }
    var groups = {};
    rules.forEach(function (rule) {
      var key = String(rule.category || '未分类');
      (groups[key] = groups[key] || []).push(rule);
    });
    var summary = '共 ' + num(data.count || rules.length) + ' 条规则'
      + '（内置 ' + num(data.builtin_count || 0)
      + ' · 已学习 ' + num(data.learned_count || 0) + '）';
    box.innerHTML = '<p class="hint">' + esc(summary) + '</p>'
      + Object.keys(groups).map(function (category) {
        return '<div class="rule-group"><h4>' + esc(category) + '</h4>'
          + groups[category].map(function (rule) {
            var keywords = Array.isArray(rule.keywords) ? rule.keywords : [];
            var types = Array.isArray(rule.types) ? rule.types : [];
            var shown = keywords.slice(0, 20).join('、')
              + (keywords.length > 20 ? ' …（共 ' + keywords.length + ' 个）' : '');
            var parts = [];
            if (shown) parts.push('关键词：' + esc(shown));
            if (types.length) parts.push('交易类型：' + esc(types.join('、')));
            if (rule.direction) parts.push('限定方向：' + esc(rule.direction));
            parts.push('权重 ' + esc(rule.weight));
            return '<div class="rule-item">'
              + '<span class="rule-src">'
              + esc(rule.source === 'learned' ? '已学习' : '内置') + '</span>'
              + '<span class="rule-body">' + parts.join(' · ') + '</span>'
              + '<div class="hint">' + esc(rule.reason || '') + '</div>'
              + '</div>';
          }).join('')
          + '</div>';
      }).join('')
      + '<p class="hint">' + esc(data.note || '') + '</p>';
  } catch (err) {
    box.innerHTML = '<p class="hint">读取分类规则失败' + esc(errDetail(err)) + '</p>';
  }
}

/* ------------------------------------------------------------- 健康检查 */
async function checkHealth() {
  var badgeEl = $('#health-badge');
  try {
    var health = await api('/api/health');
    if (badgeEl) {
      badgeEl.textContent = '服务正常 · v' + (health.version || '?')
        + ' · ' + (health.mode || 'offline');
      badgeEl.className = 'badge badge-ok';
    }
  } catch (err) {
    if (badgeEl) {
      badgeEl.textContent = '后端不可用';
      badgeEl.className = 'badge badge-err';
    }
  }
}

/* --------------------------------------------------------------- 绑定 */
function prefersReduced() {
  try {
    return !!(window.__motion && window.__motion.prefersReduced && window.__motion.prefersReduced());
  } catch (e) { return false; }
}

function motionInit() {
  try {
    if (window.__motion && typeof window.__motion.init === 'function') window.__motion.init();
  } catch (e) { /* 动效失败绝不影响功能 */ }
}

function bootstrap() {
  bindTheme();
  bindDropzone();
  bindSourceList();
  bindTxnTable();
  bindRuns();
  bindSettings();
  var ingest = $('#ingest-btn');
  if (ingest) ingest.addEventListener('click', doIngest);
  var exportBtn = $('#export-btn');
  if (exportBtn) exportBtn.addEventListener('click', doExport);
  var refreshSources = $('#refresh-sources');
  if (refreshSources) refreshSources.addEventListener('click', loadSources);
  var refreshRuns = $('#refresh-runs');
  if (refreshRuns) refreshRuns.addEventListener('click', loadRuns);
  var freq = $('#freq');
  if (freq) freq.addEventListener('change', function () { if (state.run) reloadRun(); });
  applyTheme(currentTheme());
  motionInit();
  checkHealth();
  loadSources();
  loadSettings();
  loadTaxonomy();
  loadRuns();
}

document.addEventListener('DOMContentLoaded', bootstrap);

/* ==========================================================================
 * 动效层
 * --------------------------------------------------------------------------
 * 动效哲学：服务于信息传递，不服务于炫技。
 *   · 时长 150–400ms（唯一例外是"加载中"的无限扫动）；
 *   · 位移 ≤8px；缓动统一 cubic-bezier(.16, 1, .3, 1)；
 *   · 级联只错峰 40ms，最多 12 级；
 *   · prefers-reduced-motion: reduce 时全部关闭，且内容立即可见
 *     （隐藏态只写在 CSS 的 no-preference 内，JS 侧不写内联 opacity:0）。
 * 13 条：启动遮罩淡出 / 卡片 fade-up 级联 / 数字滚动 / ripple / tactile rebound /
 *        blur-in / 滚动进度条 / busy bar / 表格行级联 / 汇总条形增长 /
 *        hover-lift / toast / 分段指示器滑动。
 * ========================================================================== */
(function () {
  var REDUCED_QUERY = '(prefers-reduced-motion: reduce)';
  var COUNT_DURATION = 350;     // 150–400ms 带内
  var observer = null;
  var countedNodes = [];
  var bound = {};

  function prefersReduced() {
    try {
      return typeof window !== 'undefined' && typeof window.matchMedia === 'function'
        && !!window.matchMedia(REDUCED_QUERY).matches;
    } catch (e) { return false; }
  }

  /* ---- 启动遮罩（① 淡出）-------------------------------------------------
   * 时序：页面 load 且至少展示 MIN_MS → 淡出（内联 opacity 过渡）→ display:none。
   * 兜底：MAX_MS 硬上限；CSS 另有 5s 的 display:none 兜底（JS 完全失效也揭幕）。
   * reduce 模式不淡出，立即移除。 */
  function initSplash() {
    var el = document.getElementById('splash');
    if (!el) return false;
    var reduce = prefersReduced();
    var MIN_MS = reduce ? 300 : 700;
    var MAX_MS = reduce ? 900 : 2600;
    var started = Date.now();
    var dismissed = false;
    function dismiss() {
      if (dismissed) return;
      dismissed = true;
      el.style.pointerEvents = 'none';
      el.setAttribute('aria-hidden', 'true');
      if (prefersReduced()) { el.style.display = 'none'; return; }
      el.style.transition = 'opacity .3s cubic-bezier(.16, 1, .3, 1)';
      el.style.opacity = '0';
      window.setTimeout(function () { el.style.display = 'none'; }, 320);
    }
    function schedule() {
      window.setTimeout(dismiss, Math.max(0, MIN_MS - (Date.now() - started)));
    }
    if (document.readyState === 'complete') schedule();
    else window.addEventListener('load', schedule, { once: true });
    window.setTimeout(dismiss, MAX_MS);
    return true;
  }

  /* ---- 滚动进度条（⑦）-------------------------------------------------- */
  function ensureProgressBar() {
    var bar = document.querySelector('.scroll-progress');
    if (!bar) {
      bar = document.createElement('div');
      bar.className = 'scroll-progress';
      bar.setAttribute('aria-hidden', 'true');
      var fill = document.createElement('div');
      fill.className = 'scroll-progress-fill';
      bar.appendChild(fill);
      document.body.appendChild(bar);
    }
    return bar.querySelector('.scroll-progress-fill');
  }

  function ensureHoverLift() {
    $$('main .card').forEach(function (card) {
      if (card.classList) card.classList.add('hover-lift');
    });
  }

  function bindScroll() {
    if (bound.scroll) return;
    bound.scroll = true;
    var fill = ensureProgressBar();
    var topbar = document.querySelector('.topbar');
    function onScroll() {
      var doc = document.documentElement || {};
      var top = Number(window.scrollY || window.pageYOffset || 0);
      var span = Number(doc.scrollHeight || 0) - Number(window.innerHeight || 0);
      var ratio = span > 0 ? Math.min(1, Math.max(0, top / span)) : 0;
      if (fill) fill.style.width = (ratio * 100).toFixed(2) + '%';
      if (topbar) topbar.classList.toggle('is-scrolled', top > 10);
    }
    window.addEventListener('scroll', onScroll, { passive: true });
    window.addEventListener('resize', onScroll, { passive: true });
    onScroll();
  }

  /* ---- 分段指示器滑动（⑬）--------------------------------------------- */
  function placeSegIndicator() {
    var group = document.querySelector('#theme-toggle.seg');
    if (!group) return;
    var pill = group.querySelector('.seg-indicator');
    var active = group.querySelector('.seg-btn[aria-checked="true"]');
    if (!pill || !active) return;
    var width = Number(active.offsetWidth || 0);
    var left = Number(active.offsetLeft || 0);
    if (!width) return;
    pill.style.width = width + 'px';
    pill.style.transform = 'translateX(' + (left - 2) + 'px)';
  }

  function bindSegments() {
    var group = document.querySelector('#theme-toggle.seg');
    if (!group || bound.seg) return;
    bound.seg = true;
    group.addEventListener('click', function () {
      if (typeof window.requestAnimationFrame === 'function') requestAnimationFrame(placeSegIndicator);
      else window.setTimeout(placeSegIndicator, 0);
    });
    window.addEventListener('resize', placeSegIndicator, { passive: true });
  }

  /* ---- 按钮 ripple（④）+ tactile rebound（⑤）--------------------------- */
  function bindRipple() {
    if (bound.ripple) return;
    bound.ripple = true;
    document.addEventListener('click', function (event) {
      if (prefersReduced()) return;
      var node = event.target;
      if (!node || typeof node.closest !== 'function') return;
      var target = node.closest('button, .link-btn');
      if (!target || target.disabled) return;
      if (target.classList && target.classList.contains('seg-btn')) return;   // 分段控件已有指示器
      var rect = target.getBoundingClientRect ? target.getBoundingClientRect() : { width: 0, height: 0, left: 0, top: 0 };
      if (!rect.width && !rect.height) return;
      var ripple = document.createElement('span');
      ripple.className = 'ripple';
      var size = Math.max(8, Math.max(rect.width, rect.height) / 3.5);
      ripple.style.width = size + 'px';
      ripple.style.height = size + 'px';
      ripple.style.left = String((Number(event.clientX || 0) - rect.left) || rect.width / 2) + 'px';
      ripple.style.top = String((Number(event.clientY || 0) - rect.top) || rect.height / 2) + 'px';
      target.appendChild(ripple);
      window.setTimeout(function () {
        if (ripple.parentNode) ripple.parentNode.removeChild(ripple);
      }, 420);
    });
  }

  /* ---- 数字滚动（③）---------------------------------------------------
   * 元素初始文本就是终值（JS 失效时数字依然正确可见），滚动只是插值覆盖。 */
  function formatCount(value, decimals, money) {
    if (money) return Number(value).toLocaleString('zh-CN', {
      minimumFractionDigits: decimals, maximumFractionDigits: decimals
    });
    return Number(value).toFixed(decimals);
  }

  function finishCounter(node) {
    var target = parseFloat(node.getAttribute('data-count'));
    if (!isFinite(target)) return;
    var decimals = parseInt(node.getAttribute('data-decimals') || '0', 10) || 0;
    var prefix = node.getAttribute('data-prefix') || '';
    node.textContent = prefix + formatCount(target, decimals, node.hasAttribute('data-money'));
  }

  function animateCounters() {
    var nodes = $$('.count-up');
    nodes.forEach(function (node) {
      if (countedNodes.indexOf(node) >= 0) return;
      countedNodes.push(node);
      var target = parseFloat(node.getAttribute('data-count'));
      if (!isFinite(target)) return;
      var decimals = parseInt(node.getAttribute('data-decimals') || '0', 10) || 0;
      var prefix = node.getAttribute('data-prefix') || '';
      var money = node.hasAttribute('data-money');
      if (prefersReduced() || typeof window.requestAnimationFrame !== 'function') {
        finishCounter(node);
        return;
      }
      var start = (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
      function step(now) {
        var elapsed = (now || Date.now()) - start;
        var progress = Math.min(elapsed / COUNT_DURATION, 1);
        var eased = 1 - Math.pow(1 - progress, 3);
        node.textContent = prefix + formatCount(target * eased, decimals, money);
        if (progress < 1) {
          window.requestAnimationFrame(step);
        } else {
          finishCounter(node);
          if (node.classList) {
            node.classList.add('is-bumping');
            window.setTimeout(function () { node.classList.remove('is-bumping'); }, 320);
          }
        }
      }
      window.requestAnimationFrame(step);
    });
  }

  /* ---- 汇总条形增长（⑩）+ blur-in（⑥）+ toast（⑫）-------------------- */
  function growBars() {
    $$('.bar-fill').forEach(function (bar) {
      var width = bar.getAttribute('data-width') || '0';
      if (prefersReduced() || typeof window.requestAnimationFrame !== 'function') {
        bar.style.width = width + '%';
        return;
      }
      window.requestAnimationFrame(function () { bar.style.width = width + '%'; });
    });
  }

  function blurIn() {
    $$('.rev-block, #runs-list').forEach(function (block) {
      if (!block.classList) return;
      if (prefersReduced()) { block.classList.remove('blur-in'); return; }
      var filled = String(block.textContent || '').trim().length > 0;
      block.classList.remove('blur-in');
      if (!filled) return;
      // 读一次 offsetWidth 强制回流，保证同一个类能重放动画（remove → reflow → add）。
      void block.offsetWidth;
      block.classList.add('blur-in');
    });
  }

  /* ---- 滚动显现（② 的续）---------------------------------------------- */
  function observeReveals() {
    var nodes = $$('.reveal:not(.is-revealed)');
    if (!nodes.length) return 0;
    if (prefersReduced() || typeof IntersectionObserver !== 'function') {
      nodes.forEach(function (node) { node.classList.add('is-revealed'); });
      return nodes.length;
    }
    if (!observer) {
      observer = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            entry.target.classList.add('is-revealed');
            observer.unobserve(entry.target);
          }
        });
      }, { threshold: 0.12, rootMargin: '0px 0px -32px 0px' });
    }
    nodes.forEach(function (node) { observer.observe(node); });
    return nodes.length;
  }

  /** 幂等初始化：每次渲染后调用即可接管新节点。 */
  function init() {
    try { ensureProgressBar(); } catch (e) { /* noop */ }
    try { ensureHoverLift(); } catch (e) { /* noop */ }
    try { bindScroll(); } catch (e) { /* noop */ }
    try { bindSegments(); placeSegIndicator(); } catch (e) { /* noop */ }
    try { bindRipple(); } catch (e) { /* noop */ }
    try { observeReveals(); } catch (e) { /* noop */ }
    try { animateCounters(); } catch (e) { /* noop */ }
    try { growBars(); } catch (e) { /* noop */ }
    try { blurIn(); } catch (e) { /* noop */ }
    return true;
  }

  window.__motion = {
    init: init,
    prefersReduced: prefersReduced,
    placeSegIndicator: placeSegIndicator,
    revealAll: function () {
      $$('.reveal').forEach(function (node) { node.classList.add('is-revealed'); });
      if (observer && observer.disconnect) observer.disconnect();
      $$('.count-up').forEach(finishCounter);
      $$('.bar-fill').forEach(function (bar) { bar.style.width = (bar.getAttribute('data-width') || '0') + '%'; });
      return true;
    }
  };

  initSplash();
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
  // 字体/布局稳定后重新校准分段指示器（首次测量可能拿到 0 宽）。
  window.addEventListener('load', function () {
    if (typeof window.requestAnimationFrame === 'function') requestAnimationFrame(placeSegIndicator);
    else window.setTimeout(placeSegIndicator, 0);
  });
})();
