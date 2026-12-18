/* 履约监控系统 · 前端 */
let signingIn = false;
function resumeSignIn() {
  if (signingIn) return;
  signingIn = true;
  location.replace('/login');
}

const $ = s => document.querySelector(s);
const el = (t, c, h) => { const e = document.createElement(t); if (c) e.className = c; if (h != null) e.innerHTML = h; return e; };
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
const icon = name => `<svg class="ui-icon" aria-hidden="true" focusable="false"><use href="#i-${name}"></use></svg>`;
const sectionIcon = (name, tone) => `<span class="section-icon tone-${tone}">${icon(name)}</span>`;
const metricCard = (label, value, detail, name, tone) =>
  `<div class="kpi metric-card tone-${tone}"><div class="kpi-label"><span class="lbl">${label}</span>${sectionIcon(name,tone)}</div><div class="val">${value}</div>${detail ? `<div class="fl">${detail}</div>` : ''}</div>`;
const fmt = n => (n == null || isNaN(n)) ? '—' : Math.round(n).toLocaleString('zh-CN');
const fmt1 = n => (n == null || isNaN(n)) ? '—' : (Math.round(n * 10) / 10).toFixed(1);
const dt = s => s && s !== 'NaT' ? String(s).replace('T', ' ').slice(0, 16) : '—';
const trackTime = (local, utc) => local ||
  (utc && utc !== 'NaT' ? `${String(utc).replace('T', ' ').slice(0, 19)} UTC` : '时间未提供');
const measure = (value, unit = '') => value == null ? '—' : fmt1(value) + unit;
const DELIVERY_WINDOWS = [2, 3, 4, 5, 6, 7];
const ATTAINMENT_CURVE_WINDOWS = [...DELIVERY_WINDOWS, 8, 9, 10];
const deliveryRate = (row, days) => row.deliveryRates?.[days];
const durationText = value => {
  if (value == null || !Number.isFinite(value) || value < 0) return '—';
  const minutes = Math.floor(value);
  if (minutes < 60) return `${minutes} 分钟`;
  const hours = Math.floor(minutes / 60);
  return hours < 24 ? `${hours} 小时 ${minutes % 60} 分钟` :
    `${Math.floor(hours / 24)} 天 ${hours % 24} 小时`;
};
const platformName = code => META?.platformNames?.[code] || code || '—';
const levelTone = level => level === '紧急' ? 'e' : level === '高' ? 'h' : 'm';
const states = { open: ['gray', '待处理'], claimed: ['blue', '已认领'], handling: ['purple', '处理中'],
  resolved: ['ok', '已解决'], recovered: ['ok', '已不再命中'], archived: ['m', '已归档'] };
const actions = { resolve: '标记解决', archive: '归档' };
const allowedActions = () => Object.entries(actions).filter(([key]) =>
  ME.can_edit && (key !== 'archive' || can('archive')));
const stateBadge = state => {
  const [tone, label] = states[state] || ['gray', state];
  return `<span class="badge ${tone}">${esc(label)}</span>`;
};
const jsonPost = (path, body) => api(path, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
});

let ME = null, META = null, RULES = null;
const can = capability => ME?.capabilities?.[capability] === true;
let lastImportAt = null;
let snapshotAt = null;
let metaFetch = null, metaFetchRevision = '';
let chartsFetch = null;
const charts = {};
const pendingRequests = new Map();
const pageResponses = new Map();
const cachedPages = new Set(['activity', 'dash', 'health', 'track', 'trackSummary', 'drawer', 'channels', 'us', 'regionSegments', 'rules', 'trackExceptions']);
let readGeneration = 0;
let dataRevision = '', revisionCheckedAt = -Infinity;
const reportMemory = new Map();
const reportInflight = new Map();
const reportCacheBase = 'fulfillment-report-v2:';
const reportTtl = 120_000;
const metaPath = '/api/meta';
const reportTimers = new Map();
let resizeFrame = 0;
let toastTimer;
const themeStyle = getComputedStyle(document.documentElement);
const themeColor = token => themeStyle.getPropertyValue(token).trim();
const chartTheme = {
  ink: '#181818', paper: '#fff', text: '#181818', muted: '#6a6a6a',
  grid: '#e4e4e4',
  get accent() { return themeColor('--brand'); },
  get volume() { return themeColor('--volume'); },
  get volumeHover() { return themeColor('--volume-hover'); },
  font: 'Geist, "Microsoft YaHei", "PingFang SC", sans-serif',
};
const chartMotion = !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
const chartTip = { backgroundColor: chartTheme.ink, borderWidth: 0, confine: true,
  padding: [8, 12], textStyle: { color: chartTheme.paper, fontFamily: chartTheme.font, fontSize: 14 } };
const compactCount = value => value >= 10000 ? `${Number((value / 10000).toFixed(1))} 万` : fmt(value);

// Use the original note nodes so changing filters updates the open explanation too.
function setupReportNotes() {
  let currentNote = null;
  const opened = '[data-note-for]:popover-open';
  function position(panel) {
    const button = document.getElementById(panel.dataset.noteFor).querySelector('.report-note-trigger');
    const box = button.getBoundingClientRect();
    const width = document.documentElement.clientWidth;
    const height = window.innerHeight;
    if (!box.width || box.bottom < 0 || box.top > height) return panel.hidePopover();
    const left = Math.min(box.left - 12, width - panel.offsetWidth - 12);
    const below = height - box.bottom - 18;
    const above = box.top - 18;
    const flip = panel.scrollHeight > below && above > below;
    panel.style.maxHeight = Math.max(80, flip ? above : below) + 'px';
    panel.style.left = Math.max(12, left) + 'px';
    panel.style.top = (flip ? box.top - panel.offsetHeight - 6 : box.bottom + 6) + 'px';
  }
  for (const panel of document.querySelectorAll('[data-note-for]')) {
    const heading = document.getElementById(panel.dataset.noteFor);
    const button = el('button', 'report-note-trigger', '<span aria-hidden="true">!</span>');
    button.type = 'button';
    button.setAttribute('aria-label', panel.getAttribute('aria-label') + '说明');
    button.setAttribute('aria-expanded', 'false');
    button.setAttribute('aria-controls', panel.id);
    button.popoverTargetElement = panel;
    heading.append(button);
    document.body.append(panel);
    let preview = false, timer;
    const sync = () => {
      button.hidden = panel.hidden || !panel.textContent.trim();
      if (panel.matches(opened)) position(panel);
    };
    sync();
    new MutationObserver(sync).observe(panel, {childList:true, attributes:true, attributeFilter:['hidden']});
    panel.addEventListener('toggle', () => {
      const visible = panel.matches(opened);
      button.setAttribute('aria-expanded', String(visible));
      if (visible) {
        currentNote = panel;
        position(panel);
      } else {
        if (currentNote === panel) currentNote = null;
        preview = false;
      }
    });
    button.onpointerenter = event => {
      clearTimeout(timer);
      if (event.pointerType !== 'mouse') return;
      timer = setTimeout(() => {
        if (!button.matches(':hover') || !button.offsetWidth || $(':popover-open, dialog[open], .multi-filter[open]')) return;
        panel.showPopover({source:button});
        preview = true;
        position(panel);
      }, 180);
    };
    button.onclick = event => {
      clearTimeout(timer);
      // First click pins a hover preview. Further clicks use native light dismissal.
      if (preview && panel.matches(opened)) {
        event.preventDefault();
        preview = false;
      }
    };
    panel.onpointerenter = () => clearTimeout(timer);
    button.onpointerleave = panel.onpointerleave = () => {
      clearTimeout(timer);
      if (preview) timer = setTimeout(() => {
        if (preview && !panel.matches(':focus-within')) panel.hidePopover();
      }, 160);
    };
  }
  const reposition = () => {
    if (currentNote?.matches(opened)) position(currentNote);
  };
  window.addEventListener('resize', reposition);
  window.addEventListener('scroll', reposition, {passive:true});
  document.addEventListener('densitychange', reposition);
}

function setTopMeta(createdThrough) {
  const parts = [createdThrough ? `建单截止 ${createdThrough}` : '履约数据'];
  if (snapshotAt) {
    const snapshot = new Date(snapshotAt).toLocaleString('zh-CN', {timeZone: 'Asia/Shanghai', hour12: false});
    parts.push(`云端快照 ${snapshot}（北京时间）`);
  }
  $('#topMeta').textContent = parts.join(' · ');
}

function toast(msg, undo) {
  const t = $('#toast'); t.textContent = msg; t.classList.add('on');
  if (undo) {
    const button = el('button', 'toast-undo', '撤销');
    button.type = 'button';
    button.onclick = () => {
      button.disabled = true;
      run(undo);
    };
    t.appendChild(button);
  }
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    t.classList.remove('on');
    t.replaceChildren();
  }, undo ? 10000 : 2200);
}

async function api(path, opts = {}) {
  const headers = new Headers(opts.headers);
  if (ME?.csrf && !['GET', 'HEAD'].includes((opts.method || 'GET').toUpperCase())) {
    headers.set('X-CSRF-Token', ME.csrf);
  }
  const r = await fetch(path, { credentials: 'same-origin', ...opts, headers });
  return readApiResponse(r);
}

async function readApiResponse(r) {
  if (r.status === 401) { resumeSignIn(); throw new Error('未登录'); }
  if (r.status === 204) return {};
  let d;
  try { d = await r.json(); }
  catch (error) {
    if (error.name === 'AbortError' || error.name === 'TimeoutError') throw error;
    if (r.ok) throw new Error('服务器返回的数据不完整，请重新加载。', {cause:error});
  }
  if (d == null && r.ok) throw new Error('没有收到有效数据，请重新加载。');
  if (!r.ok) {
    d ??= {};
    const error = new Error(Array.isArray(d.detail) ? d.detail.map(item => item.msg).join('；') :
      d.detail || d.message || ('HTTP ' + r.status));
    error.status = r.status;
    error.detail = d.detail;
    throw error;
  }
  if (d.snapshotAt && d.snapshotAt !== snapshotAt) {
    snapshotAt = d.snapshotAt;
    setTopMeta(META?.range.end || d.asof);
  }
  return d;
}

function reportPath(path) {
  const url = new URL(path, location.origin);
  for (const [key, value] of url.searchParams) {
    if (value.startsWith('[')) {
      try { const parsed = JSON.parse(value); if (Array.isArray(parsed)) url.searchParams.set(key, JSON.stringify([...parsed].sort())); }
      catch { /* Keep an unrecognized parameter unchanged. */ }
    }
  }
  url.searchParams.sort();
  return url.pathname + url.search;
}

function reportStorageKey(path) {
  if (/^\/api\/sku-analysis(?:\?|$)/.test(path)) return 'fulfillment-sku-report-v7:' + (ME?.username || 'preview') + ':' + path;
  if (/^\/api\/sku-analysis\/trends(?:\?|$)/.test(path)) return 'fulfillment-sku-comparison-v4:' + (ME?.username || 'preview') + ':' + path;
  const version = path.startsWith('/api/fulfillment-costs?') ? 'fee-filter-v3:' :
    path === metaPath ? 'quick-dates:' :
    path.startsWith('/api/regional-analysis?') && /[?&]detail=attainment(?:&|$)/.test(path) ? 'attainment-local-v4:' :
    /^\/api\/(?:channels|channel-members|channel-trends)(?:\?|$)/.test(path) ? 'channel-local-v6:' :
    /^\/api\/(?:overview(?:\/timing)?|regional-analysis|regional-segments|sku-analysis|rules|track|orders(?:\/[^?]+)?)(?:\?|$)/.test(path) ? 'dispatch-date-v4:' : '';
  return reportCacheBase + encodeURIComponent(`${ME?.username || 'preview'}:${ME?.role || 'preview'}:${ME?.rights?.join(',') || ''}:${ME?.preview ? 'preview' : 'full'}`) + ':' + version + path;
}

function usableReport(path, data) {
  if (!data || typeof data !== 'object') return false;
  const url = new URL(path, location.origin);
  if (url.pathname === '/api/meta') return Number.isFinite(data.range?.orders) && !!data.filterOptions;
  if (url.pathname === '/api/overview') return Number.isFinite(data.kpi?.orders) &&
    ['byCarrier','byLastMile','byTrackingStatus','byWarehouse','byCountry','byStatus','monthly'].every(k => Array.isArray(data[k]));
  if (url.pathname === '/api/regional-analysis') {
    const detail = url.searchParams.get('detail');
    if (detail === 'attainment') return Number.isFinite(data.overall?.orders);
    if (!detail) return Number.isFinite(data.national?.orders);
  }
  return true;
}

function reportRecord(path) {
  const memory = reportMemory.get(path);
  if (memory && usableReport(path, memory.data)) return memory;
  reportMemory.delete(path);
  try {
    const raw = localStorage.getItem(reportStorageKey(path));
    if (raw) {
      const record = JSON.parse(raw);
      if (usableReport(path, record?.data) && Number.isFinite(record.at)) { reportMemory.set(path, record); return record; }
      localStorage.removeItem(reportStorageKey(path));
    }
  } catch { /* The memory cache remains available when storage is disabled. */ }
  return null;
}

function persistReport(path, record) {
  reportMemory.set(path, record);
  if (reportMemory.size > 40) reportMemory.delete(reportMemory.keys().next().value);
  const save = () => {
    try {
      const key = reportStorageKey(path);
      const prefix = reportCacheBase;
      const keys = Object.keys(localStorage).filter(item => item.startsWith(prefix) && item !== key);
      // Keep the most recent aggregate reports within the browser's storage budget.
      const sorted = keys.map(item => [item, (() => { try { return JSON.parse(localStorage.getItem(item)).at || 0; } catch { return 0; } })()])
        .sort((a,b) => a[1] - b[1]);
      while (sorted.length >= 24) localStorage.removeItem(sorted.shift()[0]);
      const value = JSON.stringify(record);
      while (true) {
        try { localStorage.setItem(key, value); break; }
        catch { if (!sorted.length) break; localStorage.removeItem(sorted.shift()[0]); }
      }
    } catch { /* No storage: use in-memory data. */ }
  };
  if ('requestIdleCallback' in window) requestIdleCallback(save, {timeout: 1000});
  else setTimeout(save, 0);
}

function reportFresh(record, maxAge = reportTtl) {
  return record && dataRevision && record.revision === dataRevision &&
    performance.now() - revisionCheckedAt < 40_000 && Date.now() - record.at < maxAge;
}

async function readReportData(path, options) {
  const retryable = ['/api/meta', '/api/overview', '/api/regional-analysis'].includes(new URL(path, location.origin).pathname);
  for (let attempt = 0; ; attempt++) {
    try {
      const opts = {signal:AbortSignal.timeout(22000), ...options};
      if (attempt) { opts.cache = 'no-store'; opts.signal = AbortSignal.timeout(30000); }
      const data = await api(path, opts);
      if (!usableReport(path, data)) throw new Error('报表数据不完整，请重试。');
      return data;
    } catch (error) {
      if (!retryable || attempt || error.name === 'AbortError' ||
          (error.status && ![502,503,504].includes(error.status))) throw error;
      await new Promise(resolve => setTimeout(resolve, 650));
    }
  }
}

function fetchReport(path, options = {}, force = false) {
  const saved = reportRecord(path);
  if (!force && reportFresh(saved, path === metaPath ? Infinity : reportTtl)) return Promise.resolve(saved);
  const revision = dataRevision;
  const pending = reportInflight.get(path);
  if (pending?.revision === revision) return pending.promise;
  const promise = readReportData(path, options).then(data => {
    // Preserve chart and table identity when the calculated data did not change.
    const previous = reportRecord(path);
    if (previous && JSON.stringify(previous.data) === JSON.stringify(data)) data = previous.data;
    const record = {data, at: Date.now(), revision};
    if (reportInflight.get(path)?.promise === promise) persistReport(path, record);
    return record;
  }).finally(() => { if (reportInflight.get(path)?.promise === promise) reportInflight.delete(path); });
  reportInflight.set(path, {revision, promise});
  return promise;
}

const cacheKeyView = {dash: 'dash', channels: 'channels', us: 'us', sku: 'sku', skuCompare: 'sku', health: 'rules', rules: 'rules',
  trackSync: 'rules', channelGroups: 'rules', trackExceptions: 'track'};
function reportStatus(key, text) {
  if (cacheKeyView[key] !== VIEW) return;
  if (key === 'trackExceptions' && trackMode !== 'special-tracking') return;
  if (VIEW === 'rules') {
    const pane = {health:'data', trackSync:'sync', channelGroups:'channel-groups'}[key];
    if ((pane && $('#rules-' + pane).hidden) || (key === 'rules' && $('#rules-sla').hidden && $('#rules-business').hidden)) return;
  }
  const status = $('#reportCacheStatus');
  status.hidden = !text;
  status.textContent = text || '';
}

function cacheClock(at) {
  return new Date(at).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai', month:'2-digit', day:'2-digit',
    hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false});
}

async function presentReport(key, path, render, options = {}, {force = false, oldVisible = false, requireCurrentRevision = false, read = fetchReport} = {}) {
  path = reportPath(path);
  const id = Symbol(), generation = readGeneration, revision = dataRevision;
  pendingRequests.set(key, id);
  const current = () => pendingRequests.get(key) === id && generation === readGeneration &&
    (!requireCurrentRevision || revision === dataRevision);
  const saved = reportRecord(path);
  let cached = !requireCurrentRevision || (revision && saved?.revision === revision) ? saved : null;
  if (cached) {
    try { render(cached.data); }
    catch {
      reportMemory.delete(path);
      try { localStorage.removeItem(reportStorageKey(path)); } catch {}
      cached = null;
    }
    if (cached) reportStatus(key, reportFresh(cached) && !force ? `更新于 ${cacheClock(cached.at)}` : `更新于 ${cacheClock(cached.at)} · 正在同步`);
  } else reportStatus(key, oldVisible ? '正在更新筛选 · 下方为上次结果' : '正在读取数据');
  try {
    const record = await read(path, options, force, current);
    if (!current()) return null;
    if (!cached || cached.data !== record.data) render(record.data);
    reportStatus(key, `更新于 ${cacheClock(record.at)}`);
    return record.data;
  } catch (error) {
    if (!current()) return null;
    if (!cached) {
      reportStatus(key, oldVisible ? '上次结果 · 更新失败' : '数据读取失败');
      throw error;
    }
    reportStatus(key, `缓存 ${cacheClock(cached.at)} · 暂未更新`);
    if (key === 'regionSegments' && VIEW === 'us') $('#regionalSegmentStatus').textContent += ' · 缓存结果，暂未更新';
    return cached.data;
  }
}

function scheduleReport(key, refresh) {
  pendingRequests.delete(key);
  clearTimeout(reportTimers.get(key));
  reportTimers.set(key, setTimeout(() => {
    if (cacheKeyView[key] === VIEW) run(refresh);
  }, 180));
}

function applyMeta(data) {
  if (META === data) return data;
  META = data;
  setTopMeta(META.range.end);
  const alerts = Object.values(alertFiltersByMode);
  const regions = Object.values(regionFiltersByMarket);
  for (const filters of [DF, TF, CF, skuFilters, winitFeeFilters, ...alerts, ...regions]) {
    if (!filters) continue;
    for (const [key, options] of Object.entries(META.filterOptions)) {
      if (!filters[key]?.setOptions || ['month','week'].includes(key)) continue;
      const values = regions.includes(filters) && key === 'cn' ? options.filter(option =>
        !['us','usa','united states','united states of america'].includes(option.v.toLowerCase().trim())) :
        alerts.includes(filters) && key === 'channel' ? (META.alertChannels || []) : options;
      filters[key].setOptions(values, values.reduce((sum,row) => sum + row.n, 0),
        key !== 'channel_group' || filterPresetWidgets.has(filters));
    }
    if (filters.date_basis) updateDateOptions(filters, filters.date_basis.value);
  }
  slaGroupFilter?.setOptions(META.filterOptions.channel_group || [], META.range.orders);
  if (VIEW === 'dash' && renderedDash) renderPlatformDistribution(renderedDash, overviewTimingFilters);
  return data;
}

function revalidateMeta(force = false) {
  if (!metaFetch || metaFetchRevision !== dataRevision) {
    const revision = dataRevision;
    const request = fetchReport(metaPath, {signal: AbortSignal.timeout(12_000)}, force)
      .then(record => metaFetch === request ? applyMeta(record.data) : META || record.data)
      .finally(() => { if (metaFetch === request) metaFetch = null; });
    metaFetch = request;
    metaFetchRevision = revision;
  }
  return metaFetch;
}

function loadMeta() {
  const saved = reportRecord(metaPath);
  if (saved) {
    applyMeta(saved.data);
    if (!reportFresh(saved, Infinity)) revalidateMeta().catch(() => {});
    return Promise.resolve(META);
  }
  return revalidateMeta();
}

function loadChartLibrary() {
  if (window.echarts) return Promise.resolve();
  if (!chartsFetch) chartsFetch = new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = '/static/echarts.min.js?v=1';
    const fail = () => {
      clearTimeout(deadline);
      chartsFetch = null;
      script.remove();
      reject(new Error('图表组件加载失败，请稍后重试'));
    };
    const deadline = setTimeout(fail, 10_000);
    script.onload = () => {
      clearTimeout(deadline);
      resolve();
    };
    script.onerror = fail;
    document.head.append(script);
  });
  return chartsFetch;
}

function readPage(path, options) {
  const current = pageResponses.get(path);
  const now = performance.now();
  const revisionFresh = dataRevision && now - revisionCheckedAt < 40_000;
  if (current && (!current.until || (current.until > now &&
      (now - current.receivedAt < 25_000 || (revisionFresh && current.revision === dataRevision))))) return current.result;
  const entry = { until: 0 };
  entry.result = api(path, options).then(data => {
    entry.receivedAt = performance.now();
    entry.revision = dataRevision;
    entry.until = entry.receivedAt + (revisionFresh ? 120_000 : 25_000);
    return data;
  }, error => {
    if (pageResponses.get(path) === entry) pageResponses.delete(path);
    throw error;
  });
  pageResponses.delete(path);
  pageResponses.set(path, entry);
  if (pageResponses.size > 32) pageResponses.delete(pageResponses.keys().next().value);
  return entry.result;
}

let pendingRevision = '';
function acceptUpdate() {
  if (!pendingRevision) return;
  dataRevision = pendingRevision;
  pendingRevision = '';
  pageResponses.clear();
  trackSummaryUntil = 0;
  const button = $('#updateReport');
  button.textContent = '刷新数据';
  button.classList.remove('has-update');
}

async function refreshDataRevision() {
  try {
    const {revision, accessRevision} = await api('/api/data-revision', {cache: 'no-store', signal: AbortSignal.timeout(10_000)});
    if (ME?.accessRevision && accessRevision && accessRevision !== ME.accessRevision) return location.reload();
    if (!revision) return;
    if (!dataRevision) dataRevision = revision;
    revisionCheckedAt = performance.now();
    if (revision === dataRevision) return;
    // Keep the displayed snapshot, filters, batch selection and in-flight reads intact.
    pendingRevision = revision;
    const button = $('#updateReport');
    if (!button.classList.contains('has-update')) {
      button.textContent = '有新数据';
      button.classList.add('has-update');
    }
  } catch {
    revisionCheckedAt = -Infinity;
  }
}

async function updateReport() {
  const button = $('#updateReport');
  if (button.disabled) return;
  if (VIEW === 'track' && ['alerts','archive'].includes(trackMode) &&
      $('#alertBody').querySelector('[data-alert-index]:checked')) {
    return toast('请先处理或取消勾选，再刷新预警清单');
  }
  button.disabled = true;
  try {
    acceptUpdate();
    invalidatePages();
    const tracking = {tracking: () => loadTrack(trackPage), alerts: () => loadAlerts(alertPage),
      archive: () => loadAlerts(alertPage), 'special-tracking': () => loadTrackExceptions(exceptionPage)};
    if (usesFilterMeta()) revalidateMeta(true).catch(() => {});
    const load = {dash:loadDash, track:tracking[trackMode], channels:loadChannels,
      us:loadUs, sku:loadSku, complaints:loadComplaints, inventory:refreshWinitInventory,
      fees:loadWinitFeesReport, rules:loadRules}[VIEW];
    if (load) await load();
    if (VIEW === 'us') loadVisibleRegionSegments();
    run(loadActivity);
  } finally { button.disabled = false; }
}

function invalidatePages() {
  pageResponses.clear();
  reportInflight.clear();
  metaFetch = null;
  revisionCheckedAt = -Infinity;
  readGeneration++;
}

async function latest(key, path, options) {
  const id = Symbol();
  const generation = readGeneration;
  pendingRequests.set(key, id);
  const cached = cachedPages.has(key);
  const stillCurrent = () => pendingRequests.get(key) === id && (!cached || key === 'drawer' || generation === readGeneration);
  try {
    const result = await (cached ? readPage(path, options) : api(path, options));
    return stillCurrent() ? result : null;
  } catch (error) {
    if (stillCurrent()) throw error;
    return null;
  }
}

function run(work) {
  return Promise.resolve().then(work).catch(error => toast(error.message));
}

async function downloadReport(button, kind, params = '') {
  if (!can('export')) return;
  button.disabled = true;
  try {
    const response = await fetch('/api/exports/' + kind + (params ? '?' + params : ''), {
      method: 'POST', credentials: 'same-origin', cache: 'no-store',
      headers: {'X-CSRF-Token': ME.csrf}, signal: AbortSignal.timeout(30_000),
    });
    if (response.status === 401) { resumeSignIn(); return; }
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(typeof error.detail === 'string' ? error.detail : '导出失败，请检查筛选条件后重试');
    }
    const disposition = response.headers.get('Content-Disposition') || '';
    const filename = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
    if (!filename) throw new Error('未收到导出文件');
    const link = document.createElement('a');
    link.download = decodeURIComponent(filename);
    link.href = URL.createObjectURL(await response.blob());
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  } finally {
    button.disabled = false;
  }
}

const VIEW_META = { dash: '数据总览', track: '轨迹监控', channels: '渠道时效', us: '区域分析', sku: '拆单分析', inventory: '库存与库龄', fees:'履约费用', complaints:'客诉分析', rules: '数据与规则' };
let VIEW = 'dash';
let trackMode = 'tracking';

function routeView(route) {
  if (['patrol', 'alerts', 'archive', 'detailed', 'special-tracking', 'channel-exceptions'].includes(route)) return 'track';
  if (['regions', 'regions-other'].includes(route)) return 'us';
  if (['channels-lastmile','channels-group'].includes(route)) return 'channels';
  if (route === 'inventory-age') return 'inventory';
  if (route === 'complaints-mom') return 'complaints';
  if (route === 'rules-winit-sync') return 'rules';
  return Object.hasOwn(VIEW_META, route) ? route : 'dash';
}

function usesFilterMeta() {
  return ['dash','track','us','channels','sku','fees'].includes(VIEW) ||
    (VIEW === 'rules' && !$('#rules-sla').hidden);
}

function displayView(v) {
  $('[data-note-for]:popover-open')?.hidePopover();
  if (VIEW === 'us' && v !== 'us') segmentPath = '';
  VIEW = v;
  $('#reportCacheStatus').hidden = true;
  document.querySelectorAll('.view').forEach(s => s.classList.toggle('on', s.id === 'v-' + v));
  document.querySelectorAll('#nav button').forEach(b => {
    b.classList.toggle('on', b.dataset.v === v);
    if (b.dataset.v === v) b.setAttribute('aria-current', 'page');
    else b.removeAttribute('aria-current');
  });
  $('#crumb').textContent = VIEW_META[v];
  setTopMeta(META?.range.end);
}

function allowedView(view) {
  if (!ME?.rights) return true;
  return ME.rights.includes(view) && (!['inventory','fees','complaints'].includes(view) || ME.businessReports?.[view] === true);
}

function showView(v) {
  acceptUpdate();
  if (!allowedView(v)) {
    if (v !== 'dash') return toast('当前账号未开通此模块');
    v = Object.keys(VIEW_META).find(allowedView);
    if (!v) return location.replace('/my-access');
  }
  if (ME.preview && ['rules', 'us', 'sku', 'inventory', 'fees', 'complaints'].includes(v)) v = 'dash';
  displayView(v);
  const route = v === 'track' && trackMode !== 'tracking' ? trackMode :
      v === 'channels' ? 'channels-' + channelDimension :
      v === 'inventory' && winitMode === 'age' ? 'inventory-age' :
      v === 'complaints' && complaintMode === 'mom' ? 'complaints-mom' :
      v === 'rules' && !$('#rules-winit-sync').hidden ? 'rules-winit-sync' :
      v === 'us' ? (usView.market === 'us' ? 'regions' : 'regions-other') : v;
  history.replaceState(null, '', '#' + route);
  window.scrollTo({ top: 0 });
  refreshThemedCharts();
  resizeVisibleCharts();
  if (META && usesFilterMeta()) loadMeta().catch(() => {});
  const tracking = {tracking: loadTrack, alerts: loadAlerts, archive: loadAlerts, 'special-tracking': loadTrackExceptions};
  run({dash: loadDash, track: tracking[trackMode], channels: loadChannels, us: loadUs, sku: loadSku,
    inventory: refreshWinitInventory, fees: loadWinitFeesReport, complaints: loadComplaints, rules: loadRules}[v]);
  if (!ME.preview) run(loadActivity);
}


function initChart(id) {
  if (!charts[id]) {
    if (!Object.keys(charts).length) echarts.registerTheme('workspace', {textStyle:{fontFamily:chartTheme.font}});
    charts[id] = echarts.init(document.getElementById(id), 'workspace', { renderer: 'canvas' });
  }
  return charts[id];
}

function resizeVisibleCharts() {
  cancelAnimationFrame(resizeFrame);
  resizeFrame = requestAnimationFrame(() => {
    for (const chart of Object.values(charts)) {
      const host = chart.getDom();
      if (host.clientWidth && host.clientHeight &&
          (host.clientWidth !== chart.getWidth() || host.clientHeight !== chart.getHeight())) {
        chart.resize();
        if (chart === charts.usMap) drawUsMap();
      }
    }
  });
}

/* ---------------- 筛选条 ---------------- */
const FILTER_VISUALS = {
  q:['search','blue'], date_basis:['clock','blue'], month:['calendar','blue'], week:['week','blue'],
  wh:['warehouse','sand'], pf:['store','violet'], cr:['truck','cyan'], channel:['route','cyan'],
  channel_group:['layers','green'], lastmile:['box','green'], cn:['globe','blue'],
  product_line:['layers','violet'],
  tstat:['scan','cyan'], sub:['list','cyan'], rule:['bell','warn'], level:['alert','warn'],
  state:['check','green'], status:['check','green'], resolved_only:['check','green'],
  source:['layers','green'], charge:['list','blue'], coverage:['layers','violet'], sort:['sort','blue'], main_only:['sliders','warn'], min_n:['chart','violet'],
};
const filterVisual = key => FILTER_VISUALS[key] || ['sliders','blue'];
function filterGlyph(key) {
  return el('span','filter-icon',icon(filterVisual(key)[0]));
}

function positionFilterPopover(root, panel) {
  document.querySelectorAll('.multi-filter[open]').forEach(other => {
    if (other !== root) other.open = false;
  });
  panel.style.left = '0';
  const overflow = panel.getBoundingClientRect().right - window.innerWidth + 12;
  if (overflow > 0) panel.style.left = `-${overflow}px`;
}

const normalizeLookup = value => value.normalize('NFKC').trim().toLowerCase();
const normalizeCountryName = value => normalizeLookup(value).normalize('NFD').replace(/[\p{M}\p{P}\p{Z}\s]/gu, '');
let countryCodes;

function countryCode(value, label = '') {
  if (!countryCodes) {
    countryCodes = new Map();
    const names = ['en', 'zh-Hans'].map(locale => new Intl.DisplayNames(locale, {type:'region', fallback:'none'}));
    const letters = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ';
    for (const a of letters) for (const b of letters) {
      const code = a + b;
      if (code === 'ZZ' || new Intl.Locale(`und-${code}`).region !== code) continue;
      for (const name of names.map(locale => locale.of(code)).filter(Boolean)) {
        countryCodes.set(normalizeCountryName(name), code);
        countryCodes.set(code.toLowerCase(), code);
      }
    }
    for (const [name, code] of [
      ['Congo', 'CG'], ['Congo, The Democratic Republic Of The', 'CD'],
      ['Czech Republic', 'CZ'], ['China,Hong Kong', 'HK'], ['UK', 'GB'],
    ]) countryCodes.set(normalizeCountryName(name), code);
  }
  return countryCodes.get(normalizeCountryName(value)) || countryCodes.get(normalizeCountryName(label)) || '';
}

function multiFilter(def, onChange) {
  const root = el('details', 'multi-filter tone-' + filterVisual(def.key)[1]);
  root.dataset.filter = def.key;
  const trigger = el('summary', 'multi-trigger');
  const name = el('strong', 'filter-name');
  name.textContent = def.label;
  name.title = def.label;
  const badge = el('span', 'filter-value');
  trigger.append(filterGlyph(def.key), name, badge, el('span', 'multi-caret'));
  const panel = el('div', 'multi-popover');
  const search = el('input');
  search.type = 'search';
  search.placeholder = def.key === 'cn' ? '搜索国家或代码，如 US' : `搜索${def.label}…`;
  search.setAttribute('aria-label', `搜索${def.label}`);
  const all = el('input');
  all.type = 'checkbox';
  const allLabel = el('label', 'multi-row multi-all', '<span>全选</span>');
  allLabel.prepend(all);
  const total = el('small', '', fmt(def.total ?? META?.range.orders));
  allLabel.append(total);
  const list = el('div', 'multi-options');
  const choices = el('div', 'multi-choices');
  const actions = el('div','multi-actions');
  const invert = el('button', 'multi-invert', '反选');
  invert.type = 'button';
  invert.title = '反转当前可见选项的勾选状态';
  actions.append(allLabel, invert);
  choices.append(actions,list);
  let visible = [];
  panel.append(searchField(search), choices);
  root.append(trigger, panel);
  const selected = new Set();
  let optionsSource = def.options;

  function update() {
    badge.textContent = selected.size ? `已选 ${selected.size}` : '全部';
    root.classList.toggle('has-selection', selected.size > 0);
    const n = visible.filter(v => selected.has(v)).length;
    all.indeterminate = n > 0 && n < visible.length;
    all.checked = n > 0 && n === visible.length;
    all.disabled = invert.disabled = !visible.length;
  }

  function renderOptions() {
    const query = normalizeLookup(search.value);
    const byCountry = def.key === 'cn';
    const queryCode = byCountry && /^[a-z]{2}$/.test(query) ? countryCode(query) : '';
    const matches = def.options.map(option => ({option, code: byCountry ? countryCode(option.v, option.t) : ''}))
      .filter(({option, code}) => queryCode ? code === queryCode : normalizeLookup(`${option.t} ${option.v}`).includes(query));
    visible = matches.map(({option}) => option.v);
    allLabel.querySelector('span').textContent = query ? '全选匹配项' : '全选';
    total.textContent = fmt(visible.length);
    update();
    list.replaceChildren(...matches.map(({option, code}) => {
      const row = el('label', 'multi-row');
      const box = el('input');
      box.type = 'checkbox';
      box.checked = selected.has(option.v);
      box.onchange = () => {
        if (box.checked) selected.add(option.v);
        else selected.delete(option.v);
        update();
        onChange(1);
      };
      const text = el('span');
      text.textContent = option.t;
      if (code) text.append(el('span', 'country-option-code', code));
      row.append(box, text, el('small', '', fmt(option.n)));
      return row;
    }));
    if (!list.children.length) list.append(el('p', 'empty', '没有匹配的选项'));
  }

  function bulk(mode) {
    for (const value of visible) {
      if (mode === 'remove' || (mode === 'invert' && selected.has(value))) selected.delete(value);
      else selected.add(value);
    }
    renderOptions();
    onChange(1);
  }
  all.onchange = () => bulk(all.checked ? 'add' : 'remove');
  invert.onclick = () => bulk('invert');
  search.oninput = renderOptions;
  root.addEventListener('toggle', () => {
    if (!root.open) return;
    positionFilterPopover(root, panel);
    search.focus();
  });
  update();
  renderOptions();
  return {
    root,
    setOptions(options, count, keepMissing = true) {
      if (optionsSource === options) return;
      optionsSource = options;
      const seen = new Set(options.map(option => option.v));
      const missing = def.options.filter(option => selected.has(option.v) && !seen.has(option.v));
      if (!keepMissing) missing.forEach(option => selected.delete(option.v));
      def.options = [...options, ...(keepMissing ? missing.map(option => ({...option, n: 0})) : [])]
        .sort((a, b) => ['month', 'week'].includes(def.key)
        ? a.v.localeCompare(b.v, undefined, {numeric: true}) : 0);
      total.textContent = fmt(count);
      update();
      renderOptions();
    },
    labelFor(code) { return def.options.find(option => option.v === code)?.t; },
    get value() { return [...selected]; },
    set value(value) { this.setValue(value); },
    setValue(value, preserveMissing = false) {
      selected.clear();
      for (const code of Array.isArray(value) ? value : [value]) {
        if (typeof code !== 'string' || !code) continue;
        if (!def.options.some(option => option.v === code)) {
          if (!preserveMissing) continue;
          def.options = [...def.options, {v:code, t:code, n:0}];
        }
        selected.add(code);
      }
      update();
      renderOptions();
    },
  };
}

function searchField(input) {
  const field = el('span', 'search-field', icon('search'));
  field.append(input);
  return field;
}

function setupChannelSearch(root, label, onChange) {
  const trigger = el('button', 'btn ghost channel-search-trigger');
  const caption = el('span');
  const panel = el('div', 'channel-search-popover');
  const input = el('input');
  const list = el('div', 'channel-search-list');
  let options = [], matches = [], value = '', active = -1;

  root.classList.add('channel-search');
  trigger.id = root.id + 'Trigger';
  trigger.type = 'button';
  trigger.append(caption, el('span', 'select-chevron'));
  trigger.lastElementChild.setAttribute('aria-hidden', 'true');
  panel.id = root.id + 'Popover';
  panel.setAttribute('popover', 'auto');
  panel.setAttribute('role', 'dialog');
  panel.setAttribute('aria-label', label);
  trigger.setAttribute('popovertarget', panel.id);
  trigger.setAttribute('aria-controls', panel.id);
  trigger.setAttribute('aria-haspopup', 'dialog');
  trigger.setAttribute('aria-expanded', 'false');
  input.type = 'search';
  input.placeholder = '搜索渠道…';
  input.setAttribute('aria-label', `搜索${label}`);
  input.setAttribute('role', 'combobox');
  input.setAttribute('aria-autocomplete', 'list');
  input.setAttribute('aria-expanded', 'false');
  list.id = root.id + 'Options';
  list.setAttribute('role', 'listbox');
  list.setAttribute('aria-label', label);
  input.setAttribute('aria-controls', list.id);
  const empty = el('p', 'empty', '没有匹配的渠道');
  empty.setAttribute('role', 'status');
  panel.append(searchField(input), list, empty);
  root.append(trigger, panel);

  function updateCaption() {
    const selected = options.find(option => option.value === value);
    caption.textContent = selected?.label || '选择渠道';
    root.classList.toggle('has-selection', Boolean(selected && value));
    trigger.title = caption.textContent;
    trigger.setAttribute('aria-label', `${label}：${caption.textContent}`);
    trigger.disabled = !options.length;
  }

  function highlight(index, scroll = false) {
    list.children[active]?.removeAttribute('data-active');
    active = index;
    const option = list.children[active];
    if (option) {
      option.setAttribute('data-active', '');
      input.setAttribute('aria-activedescendant', option.id);
      if (scroll) option.scrollIntoView({block:'nearest'});
    } else input.removeAttribute('aria-activedescendant');
  }

  function renderOptions() {
    const query = normalizeLookup(input.value);
    matches = options.filter(option => normalizeLookup(option.label).includes(query));
    list.replaceChildren(...matches.map((option, index) => {
      const item = el('div', 'channel-search-option');
      item.id = `${list.id}-${index}`;
      item.dataset.index = index;
      item.setAttribute('role', 'option');
      item.setAttribute('aria-selected', String(value === option.value));
      item.textContent = option.label;
      return item;
    }));
    list.hidden = !matches.length;
    empty.hidden = Boolean(matches.length);
    highlight(matches.length ? Math.max(0, matches.findIndex(option => option.value === value)) : -1);
    list.scrollTop = 0;
    positionControlPopover(panel, trigger, 'end');
  }

  function commit(index) {
    const option = matches[index];
    if (!option) return;
    panel.hidePopover();
    trigger.focus({preventScroll:true});
    if (option.value === value) return;
    value = option.value;
    updateCaption();
    onChange(value);
  }

  panel.addEventListener('beforetoggle', event => {
    const open = event.newState === 'open';
    trigger.setAttribute('aria-expanded', String(open));
    input.setAttribute('aria-expanded', String(open));
    if (open) {
      input.value = '';
      renderOptions();
    }
  });
  panel.addEventListener('toggle', () => {
    if (!panel.matches(':popover-open')) return;
    positionControlPopover(panel, trigger, 'end');
    input.focus({preventScroll:true});
    highlight(active, true);
  });
  panel.addEventListener('focusout', event => {
    if (event.relatedTarget && !root.contains(event.relatedTarget)) panel.hidePopover();
  });
  input.oninput = renderOptions;
  input.onkeydown = event => {
    if (event.isComposing) return;
    const {key} = event;
    if (key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      panel.hidePopover();
      trigger.focus({preventScroll:true});
    } else if (['ArrowDown','ArrowUp'].includes(key) && matches.length) {
      event.preventDefault();
      const direction = key === 'ArrowDown' ? 1 : -1;
      highlight((active + direction + matches.length) % matches.length, true);
    } else if (key === 'Enter' && active >= 0) {
      event.preventDefault();
      commit(active);
    }
  };
  list.onclick = event => {
    const item = event.target.closest('[data-index]');
    if (item) commit(Number(item.dataset.index));
  };
  for (const event of ['scroll', 'resize']) {
    window.addEventListener(event, e => {
      if (!(e.target instanceof Node) || !panel.contains(e.target)) {
        positionControlPopover(panel, trigger, 'end');
      }
    }, true);
  }
  updateCaption();
  return {
    get value() { return value; },
    setOptions(items, selected = value) {
      options = items;
      this.value = selected;
      if (panel.matches(':popover-open')) {
        if (!items.length) panel.hidePopover();
        else renderOptions();
      }
    },
    set value(selected) {
      value = options.some(option => option.value === selected) ? selected : options[0]?.value ?? '';
      updateCaption();
    },
  };
}

let channelTrendPicker, mapChannelPicker;
const filterCalendar = createDateCalendar();

function keepFocusInside(event, container) {
  if (event.key !== 'Tab') return;
  const focusable = [...container.querySelectorAll('a[href], button, input, select, textarea, [tabindex]')]
    .filter(node => node.tabIndex >= 0 && !node.disabled && node.getClientRects().length);
  const first = focusable[0], last = focusable.at(-1);
  if (event.shiftKey ? document.activeElement === first : document.activeElement === last) {
    event.preventDefault();
    (event.shiftKey ? last : first)?.focus();
  }
}

function positionControlPopover(panel, trigger, align = 'start') {
  if (!panel.matches(':popover-open')) return;
  const anchor = trigger.getBoundingClientRect();
  if (!anchor.width || anchor.bottom < 0 || anchor.top > innerHeight) {
    panel.hidePopover();
    return;
  }
  const {offsetWidth:width, offsetHeight:height} = panel;
  const left = align === 'end' ? anchor.right - width : anchor.left;
  const below = anchor.bottom + 8;
  panel.style.left = `${Math.max(8, Math.min(left, innerWidth - width - 8))}px`;
  panel.style.top = `${below + height <= innerHeight - 8 ? below : Math.max(8, anchor.top - height - 8)}px`;
}

function setSwitchChoice(button, selected) {
  button.setAttribute('aria-checked', String(selected));
  button.tabIndex = selected ? 0 : -1;
}

function setupSegmentedSwitches() {
  document.querySelectorAll('.segmented-switch').forEach(group => {
    group.addEventListener('keydown', event => {
      const buttons = [...group.querySelectorAll('button[role="radio"]:not(:disabled):not([hidden])')];
      const index = buttons.indexOf(event.target);
      if (index < 0) return;
      const movement = {ArrowLeft:-1, ArrowUp:-1, ArrowRight:1, ArrowDown:1}[event.key];
      let next;
      if (movement) next = buttons[(index + movement + buttons.length) % buttons.length];
      else if (event.key === 'Home') next = buttons[0];
      else if (event.key === 'End') next = buttons.at(-1);
      if (!next) return;
      event.preventDefault();
      next.focus();
      next.click();
    });
  });
}

function makeTimeRange(onChange, dateOnly = false) {
  const root = el('div', 'filter-time-range tone-blue');
  root.setAttribute('role', 'group');
  root.setAttribute('aria-label', '时间范围（北京时间）');
  const fields = {};
  const days = {start:'', end:''};
  const inputs = [];
  const error = el('span', 'filter-time-error');
  error.setAttribute('role', 'status');
  error.hidden = true;
  for (const [key, label, defaultTime] of [['start', '开始', '00:00'], ['end', '结束', '23:59']]) {
    const date = el('button', 'calendar-trigger', `<span></span>${icon('calendar')}`);
    date.type = 'button';
    date.setAttribute('aria-haspopup', 'dialog');
    date.setAttribute('aria-expanded', 'false');
    date.setAttribute('aria-controls', 'filterCalendar');
    date.setAttribute('popovertarget', 'filterCalendar');
    const time = el('input');
    time.type = 'time';
    time.step = '60';
    time.disabled = true;
    time.setAttribute('aria-label', `${label}时分（北京时间）`);
    time.title = `未填写时默认 ${defaultTime}`;
    const updateTime = () => {
      const day = days[key];
      time.disabled = !day;
      time.value = day ? time.value || defaultTime : '';
      field.classList.toggle('has-date', Boolean(day));
      date.firstElementChild.textContent = day || '选择日期';
      date.setAttribute('aria-label', `${label}日期（北京时间）${day ? '，' + day : ''}`);
    };
    const changed = () => { updateTime(); onChange(1); };
    date.onclick = event => {
      event.preventDefault();
      filterCalendar.open({
        trigger:date, value:days[key], other:days[key === 'start' ? 'end' : 'start'],
        range:() => [days.start, days.end],
        commit:day => { days[key] = day; changed(); },
      });
    };
    time.onchange = changed;
    const field = el('div', 'date-filter');
    const dayLabel = el('div', 'date-filter-label');
    dayLabel.append(el('span', '', label), date);
    field.append(dayLabel);
    if (!dateOnly) field.append(time);
    root.appendChild(field);
    if (!dateOnly) inputs.push(time);
    updateTime();
    fields[key] = {
      get value() {
        if (dateOnly || !days[key] || !time.value || time.value === defaultTime) return days[key];
        return `${days[key]}T${time.value}`;
      },
      set value(value) {
        const parts = (value || '').split(/[T ]/);
        days[key] = isCalendarDate(parts[0]) ? parts[0] : '';
        time.value = parts[1] || '';
        updateTime();
      },
    };
  }
  const timezone = el('span', 'filter-timezone', icon('clock'));
  timezone.title = '北京时间（UTC+8）';
  timezone.setAttribute('aria-hidden', 'true'); // The time range and inputs already name the timezone.
  root.append(timezone, error);
  return {root, fields, validate() {
    const {start, end} = fields;
    const invalidInput = inputs.some(input => !input.validity.valid);
    const minute = (value, fallback) => value.length === 10 ? `${value}T${fallback}` : value;
    const reversed = Boolean(start.value && end.value && minute(start.value, '00:00') > minute(end.value, '23:59'));
    error.hidden = !invalidInput && !reversed;
    error.textContent = invalidInput ? '请填写有效的日期和分钟' : reversed ? '开始时间不能晚于结束时间' : '';
    return error.hidden;
  }};
}

function makeFilters(host, defs, onChange) {
  host.innerHTML = '';
  const refs = {};
  const defaults = new Map();
  const cancelSearches = [];
  let timeRange, datePreset;
  const syncDatePreset = () => {
    if (!datePreset) return;
    const explicit = Boolean(refs.start.value || refs.end.value || refs.month?.value.length || refs.week?.value.length);
    const custom = datePreset.querySelector('option[value="custom"]');
    custom.hidden = !explicit;
    if (explicit) datePreset.value = 'custom';
    else if (datePreset.value === 'custom') datePreset.value = defaults.get(datePreset.dataset.key);
  };
  const change = (...args) => {
    syncDatePreset();
    if (!timeRange || timeRange.validate()) {
      onChange(...args);
      syncFilterPreset(refs);
    }
  };
  defs.forEach(d => {
    if (d.type === 'text') {
      const i = el('input'); i.type = 'search'; i.placeholder = d.placeholder || d.label; i.dataset.key = d.key; i.style.width = (d.w || 210) + 'px';
      i.setAttribute('aria-label', d.label);
      let timer;
      cancelSearches.push(() => clearTimeout(timer));
      const submit = () => { clearTimeout(timer); change(1, 'search'); };
      const schedule = () => { clearTimeout(timer); timer = setTimeout(submit, 350); };
      if (d.auto !== false) {
        i.oninput = event => { if (!event.isComposing) schedule(); };
        i.oncompositionend = schedule;
      }
      i.onkeydown = event => {
        if (event.key === 'Enter' && !event.isComposing) {
          event.preventDefault();
          submit();
        }
      };
      const field = searchField(i);
      if (d.submit) {
        const group = el('div', 'filter-search');
        const button = el('button', 'btn sm', '搜索');
        button.type = 'button';
        button.onclick = submit;
        group.append(field, button);
        host.appendChild(group);
      } else {
        host.appendChild(field);
      }
      refs[d.key] = i;
    } else if (d.type === 'time-range') {
      timeRange = makeTimeRange(change, d.dateOnly);
      Object.assign(refs, timeRange.fields);
      host.appendChild(timeRange.root);
    } else if (d.type === 'multi') {
      const control = multiFilter(d, change);
      host.appendChild(control.root);
      refs[d.key] = control;
    } else {
      const s = el('select'); s.dataset.key = d.key;
      s.setAttribute('aria-label', d.label);
      s.innerHTML = (d.defaultValue == null ? `<option value="">${d.defaultLabel || d.label + '：全部'}</option>` : '') +
        (d.options || []).filter(o => o != null && o !== '').map(o => {
          const v = (o && typeof o === 'object') ? o.v : o;
          const t = (o && typeof o === 'object') ? (o.t != null ? o.t : o.v) : o;
          return `<option value="${esc(v)}">${esc(t)}</option>`;
        }).join('');
      s.onchange = () => {
        if (s === datePreset && s.value !== 'custom') {
          refs.start.value = refs.end.value = '';
          if (refs.month) refs.month.value = [];
          if (refs.week) refs.week.value = [];
        }
        change(1);
      };
      if (d.type === 'date-preset') datePreset = s;
      if (d.defaultValue != null) {
        s.value = d.defaultValue;
        defaults.set(d.key, d.defaultValue);
        s.selectedOptions[0]?.setAttribute('data-filter-default', '');
      }
      const control = el('span','filter-select tone-' + filterVisual(d.key)[1]);
      control.dataset.filterKey = d.key;
      if (d.type === 'date-preset') control.classList.add('date-preset-filter');
      control.append(filterGlyph(d.key),s);
      host.appendChild(control); refs[d.key] = s;
    }
  });
  const btn = el('button', 'btn sm filter-reset', icon('sync') + '重置');
  btn.type = 'button';
  btn.onclick = () => {
    cancelSearches.forEach(cancel => cancel());
    Object.entries(refs).forEach(([key, control]) => {
      if ('value' in control) control.value = defaults.get(key) ?? '';
    });
    change(1, 'reset');
  };
  host.appendChild(btn);
  const sp = el('span', 'grow'); sp.style.flex = '1';
  host.appendChild(sp);
  const info = el('span', 'tip', '');
  host.appendChild(info);
  refs._info = info;
  Object.defineProperties(refs, {
    validate: {value: () => !timeRange || timeRange.validate()},
    cancelSearch: {value: () => cancelSearches.forEach(cancel => cancel())},
    syncDatePreset: {value: syncDatePreset},
  });
  syncDatePreset();
  return refs;
}

function readF(refs) {
  const o = {};
  for (const [key, control] of Object.entries(refs)) {
    const value = control?.value;
    if (key === '_info' || (key === 'range_days' && value === 'custom')) continue;
    if (Array.isArray(value) ? value.length > 0 : value) o[key] = value;
  }
  return o;
}

// Resolve relative periods when querying, keeping saved presets relative across days.
function readDateFilters(refs) {
  const filters = readF(refs);
  if (filters.range_days === 'yesterday' || filters.days === 'yesterday') {
    const beijing = new Date(Date.now() + 8 * 3600000);
    beijing.setUTCDate(beijing.getUTCDate() - 1);
    filters.start = filters.end = beijing.toISOString().slice(0,10);
    delete filters.range_days;
    if (filters.days === 'yesterday') filters.days = '0';
  }
  return filters;
}

function readTimedFilters(refs) {
  const {range_days, ...filters} = readDateFilters(refs);
  if (!range_days) return filters;
  const latest = META.dateOptions?.[filters.date_basis]?.latest || META.range.end;
  if (!isCalendarDate(latest)) return filters;
  const start = new Date(latest + 'T00:00:00Z');
  start.setUTCDate(start.getUTCDate() - Number(range_days) + 1);
  return {...filters, start:start.toISOString().slice(0,10), end:latest};
}

function qs(o, page, size) {
  const p = new URLSearchParams();
  Object.entries(o).forEach(([k, v]) => {
    if (Array.isArray(v)) {
      if (v.length) p.set(k, JSON.stringify(v));
    } else if (v !== '' && v != null) p.set(k, v);
  });
  if (page) p.set('page', page);
  if (size) p.set('size', size);
  return p.toString();
}

function pager(host, total, page, size, go, {sizes, changeSize, unit = '条'} = {}) {
  const pages = Math.max(1, Math.ceil(total / size));
  host.innerHTML = `<span>第 ${page} / ${pages} 页 · 共 ${fmt(total)} ${unit}</span><span class="sp"></span>`;
  const mk = (t, p, dis) => { const b = el('button', '', t); b.type = 'button'; b.disabled = dis; b.onclick = () => go(p); return b; };
  if (sizes) {
    const perPage = el('label', 'pager-field', '每页');
    const select = el('select');
    select.setAttribute('aria-label', '每页显示数量');
    select.replaceChildren(...sizes.map(n => new Option(`${n} ${unit}`, n)));
    select.value = String(size);
    select.onchange = () => changeSize(Number(select.value));
    perPage.append(select);
    host.append(perPage);
    host.append(mk('首页', 1, page <= 1));
  }
  host.appendChild(mk('‹ 上一页', page - 1, page <= 1));
  host.appendChild(mk('下一页 ›', page + 1, page >= pages));
  if (sizes) {
    host.append(mk('末页', pages, page >= pages));
    const jump = el('form', 'pager-field');
    const field = el('input');
    field.type = 'number';
    field.min = 1;
    field.max = pages;
    field.required = true;
    field.placeholder = '页码';
    field.setAttribute('aria-label', '跳转页码');
    field.disabled = pages === 1;
    const submit = el('button', '', '跳转');
    submit.type = 'submit';
    submit.disabled = field.disabled;
    jump.append(field, submit);
    jump.onsubmit = event => {
      event.preventDefault();
      if (field.valueAsNumber !== page) go(field.valueAsNumber);
    };
    host.append(jump);
  }
}

/* ================= 客诉分析 ================= */
let complaintFilters, complaintRead, complaintReport;
let complaintSortKey = 'consultations', complaintSortAscending = false;
let complaintMode = 'summary', complaintMomAscending = false, jumpToComplaintMom = false;
const complaintRate = value => value == null ? '—' : value.toFixed(2) + '%';

function setComplaintMode(mode) {
  complaintMode = mode;
  $('#complaintChannelMode').querySelectorAll('[data-mode]').forEach(button =>
    setSwitchChoice(button, button.dataset.mode === mode));
  $('#complaintChannelSummary').hidden = mode === 'mom';
  $('#complaintMomHelp').hidden = mode !== 'mom';
  $('#complaintMom').hidden = mode !== 'mom';
  if (mode === 'mom') void drawComplaintMom();
}

function selectComplaintChannel(value) {
  complaintFilters.channel.value = value ? [value] : [];
  $('#complaintTag').value = '';
  run(loadComplaints);
}

function setupComplaintControls() {
  const tag = $('#complaintTag');
  complaintFilters = makeFilters($('#complaintFilters'), [
    {type:'multi', key:'month', label:'所属期', options:[], total:0},
    {type:'multi', key:'channel', label:'最终渠道', options:[], total:0},
  ], (_, action) => {
    if (action === 'reset') tag.value = '';
    run(loadComplaints);
  });
  complaintFilters._info.hidden = true;
  tag.onchange = () => run(loadComplaints);
  $('#complaintClearChannel').onclick = () => selectComplaintChannel('');
  $('#complaintChannelPanel').onclick = event => {
    const button = event.target.closest('[data-channel]');
    if (button) selectComplaintChannel(button.dataset.channel);
  };
  $('#complaintChannelMode').onclick = event => {
    const button = event.target.closest('[data-mode]');
    if (!button) return;
    setComplaintMode(button.dataset.mode);
    history.replaceState(null, '', complaintMode === 'mom' ? '#complaints-mom' : '#complaints');
  };
  $('#complaintMomSort').onclick = () => {
    if (!complaintReport) return;
    complaintMomAscending = !complaintMomAscending;
    renderComplaintMom(complaintReport.negativeComparison);
  };
  setComplaintMode(complaintMode);
  $('#complaintTagRows').onclick = event => {
    const button = event.target.closest('[data-tag]');
    if (button) {
      tag.value = button.dataset.tag;
      run(loadComplaints);
    }
  };
  $('#complaintFrequent').onclick = event => {
    const button = event.target.closest('[data-tag]');
    if (!button) return;
    tag.value = button.dataset.tag;
    run(loadComplaints);
    tag.focus();
  };
  $('#complaintSort').onclick = event => {
    const button = event.target.closest('[data-sort]');
    if (!button || !complaintReport) return;
    const key = button.dataset.sort;
    complaintSortAscending = complaintSortKey === key && !complaintSortAscending;
    complaintSortKey = key;
    renderComplaintChannels(complaintReport.byChannel);
  };
}

async function loadComplaints() {
  acceptUpdate();
  if (!complaintFilters) setupComplaintControls();
  complaintRead?.abort();
  const read = complaintRead = new AbortController();
  const tag = $('#complaintTag').value;
  const status = $('#complaintStatus');
  const results = $('#complaintResults');
  status.hidden = false;
  status.textContent = complaintReport ? '正在更新筛选结果…' : '正在读取物流咨询数据…';
  results.setAttribute('aria-busy','true');
  try {
    const report = await api('/api/complaints?' + qs({...readF(complaintFilters),tag}), {signal:read.signal, cache:'no-store'});
    if (read.signal.aborted || VIEW !== 'complaints') return;
    complaintReport = report.status === 'ready' ? report : null;
    results.hidden = !complaintReport || (!report.monthly.length && !report.negativeComparison?.rows.length);
    if (!complaintReport) {
      $('#complaintSource').textContent = '';
      status.textContent = '暂未导入物流咨询数据。';
      return;
    }
    renderComplaints(report, tag);
    status.hidden = report.monthly.length > 0;
    status.textContent = status.hidden ? '' : '当前所属期和渠道没有匹配记录。';
    if (jumpToComplaintMom && !results.hidden) {
      jumpToComplaintMom = false;
      const panel = $('#complaintChannelPanel');
      panel.style.scrollMarginTop = $('.masthead').offsetHeight + 12 + 'px';
      panel.scrollIntoView({block:'start'});
    }
  } catch {
    if (read.signal.aborted || VIEW !== 'complaints') return;
    results.hidden = true;
    const retry = el('button','btn ghost sm','重试');
    retry.onclick = () => run(loadComplaints);
    status.replaceChildren('物流咨询数据暂时无法读取。 ', retry);
  } finally {
    if (complaintRead === read) results.removeAttribute('aria-busy');
  }
}

function complaintCells(row) {
  return [fmt(row.shipped), fmt(row.consultations), complaintRate(row.consultationsRate),
    fmt(row.negative), complaintRate(row.negativeRate)].map(value => '<td>' + value + '</td>').join('');
}

function renderComplaints(report, selectedTag) {
  const total = report.totalConsultations;
  complaintFilters.month.setOptions(report.months.map(row => ({...row,t:row.v + (row.partial ? '（非完整月）' : '')})), total);
  complaintFilters.channel.setOptions(report.channels.map(row => ({...row,t:row.v})), total);
  $('#complaintSource').textContent = '数据至 ' + report.through + ' · 导入 ' + syncTime(report.importedAt);
  $('#complaintClearChannel').hidden = !complaintFilters.channel.value.length;
  const {summary, monthly, comparison} = report;
  const comparisonNote = field => {
    const delta = comparison?.[field];
    return delta == null ? '' : `${comparison.month} 环比 ${delta > 0 ? '+' : ''}${delta.toFixed(2)} 个百分点`;
  };
  $('#complaintKpis').innerHTML = [
    ['发货单量',fmt(summary.shipped),'','box','blue'],
    ['咨询量',fmt(summary.consultations),'','list','blue'],
    ['咨询率',complaintRate(summary.consultationsRate),comparisonNote('consultationsRate'),'chart','green'],
    ['负向反馈量',fmt(summary.negative),'','alert','warn'],
    ['负向反馈率',complaintRate(summary.negativeRate),comparisonNote('negativeRate'),'chart','warn'],
  ].map(row => metricCard(...row)).join('');
  const unfinished = monthly.filter(row => row.partial).map(row => row.key);
  $('#complaintMonthlyPanel').hidden = !monthly.length;
  $('#complaintPartialNote').hidden = !unfinished.length;
  $('#complaintPartialNote').textContent = unfinished.join('、') + ' 非完整月';
  const frequent = $('#complaintFrequent');
  frequent.hidden = !report.problems.top.length;
  frequent.innerHTML = '<strong>高频问题</strong>' + report.problems.top.map(row =>
    `<button type="button" class="order-link" data-tag="${esc(row.label)}">${esc(row.label)}
      <span class="tip">${fmt(row.consultations)} 条 · ${complaintRate(100 * row.consultations / report.problems.total)}</span></button>`).join('');
  $('#complaintMonthRows').innerHTML = monthly.map(row =>
    `<tr><th scope="row">${esc(row.key)}${row.partial ? '（非完整月）' : ''}</th>${complaintCells(row)}</tr>`).join('');
  renderComplaintChannels(report.byChannel);
  renderComplaintMom(report.negativeComparison);
  renderComplaintTags(report.problems, selectedTag);
  void drawComplaintCharts();
}

function renderComplaintChannels(rows) {
  const key = complaintSortKey;
  const ordered = [...rows].sort((a,b) => {
    const missing = Number(a[key] == null) - Number(b[key] == null);
    return missing || ((a[key] ?? 0) - (b[key] ?? 0)) * (complaintSortAscending ? 1 : -1) ||
      a.key.localeCompare(b.key, 'zh-CN');
  });
  $('#complaintSort').querySelectorAll('[data-sort]').forEach(button => {
    const th = button.closest('th');
    if (button.dataset.sort === key) th.setAttribute('aria-sort', complaintSortAscending ? 'ascending' : 'descending');
    else th.removeAttribute('aria-sort');
  });
  $('#complaintChannelRows').innerHTML = ordered.map(row =>
    `<tr><td><button type="button" class="order-link" data-channel="${esc(row.key)}">${esc(row.key)}</button></td>${complaintCells(row)}</tr>`).join('');
}

function renderComplaintMom(comparison) {
  const note = $('#complaintMomNote');
  const table = $('#complaintMomTable');
  const {month, previousMonth, previousReady, rows = []} = comparison || {};
  table.hidden = !month || !rows.length;
  if (table.hidden) $('#complaintMomFigure').hidden = true;
  if (!month) {
    note.textContent = '所选所属期没有完整月可比较。';
    return;
  }
  if (!rows.length) {
    note.textContent = '当前渠道在比较月份没有可用记录。';
    return;
  }
  note.textContent = previousReady ? month + ' 对比 ' + previousMonth :
    previousMonth + ' 暂无完整数据，先显示 ' + month + ' 的结果。';
  $('#complaintMomBefore').textContent = previousMonth;
  $('#complaintMomAfter').textContent = month;
  $('#complaintMomSortHeader').setAttribute('aria-sort', complaintMomAscending ? 'ascending' : 'descending');
  const metric = ({rate,negative,shipped}) => '<td>' + complaintRate(rate) +
    (shipped != null || negative != null ? `<small class="cell-sub">${fmt(negative)} / ${fmt(shipped)}</small>` : '') + '</td>';
  $('#complaintMomRows').innerHTML = sortComplaintMom(rows).map(row => {
    const tone = row.change > 0 ? 'mom-up' : row.change < 0 ? 'mom-down' : '';
    return `<tr><td><button type="button" class="order-link" data-channel="${esc(row.channel)}">${esc(row.channel)}</button></td>
      ${metric(row.before)}${metric(row.after)}<td class="${tone}">${complaintMomChange(row.change)}</td></tr>`;
  }).join('');
  void drawComplaintMom();
}

function sortComplaintMom(rows) {
  return [...rows].sort((a,b) =>
    Number(a.change == null) - Number(b.change == null) ||
    ((a.change ?? 0) - (b.change ?? 0)) * (complaintMomAscending ? 1 : -1) ||
    a.channel.localeCompare(b.channel, 'zh-CN'));
}

function complaintMomChange(value) {
  if (value == null) return '—';
  const rounded = Number(value.toFixed(2));
  return (rounded > 0 ? '+' : '') + rounded.toFixed(2);
}

async function drawComplaintMom() {
  if (VIEW !== 'complaints' || complaintMode !== 'mom') return;
  const figure = $('#complaintMomFigure');
  const data = complaintReport?.negativeComparison;
  const values = data?.rows.filter(row => row.change != null) || [];
  if (!values.length) {
    figure.hidden = true;
    return;
  }
  try { await loadChartLibrary(); } catch { figure.hidden = true; return; }
  if (data !== complaintReport?.negativeComparison || VIEW !== 'complaints' || complaintMode !== 'mom') return;
  const rows = sortComplaintMom(values);
  const limit = Math.max(...rows.map(row => Math.abs(row.change))) * 1.2 || 1;
  const host = $('#complaintMomChart');
  host.style.height = Math.max(156, rows.length * 24 + 68) + 'px';
  figure.hidden = false;
  const chart = initChart('complaintMomChart');
  chart.resize();
  const formatPeriod = (month, sample) =>
    `${month}：${complaintRate(sample.rate)}（${fmt(sample.negative)} / ${fmt(sample.shipped)}）`;
  chart.setOption({
    animation: chartMotion, animationDuration: 220,
    grid: {left: 8, right: 25, top: 8, bottom: 42, containLabel: true},
    tooltip: {...chartTip, trigger: 'item', formatter: ({dataIndex}) => {
      const row = rows[dataIndex];
      if (!row) return '';
      return `<strong>${esc(row.channel)}</strong><br>
        ${formatPeriod(data.previousMonth, row.before)}<br>${formatPeriod(data.month, row.after)}<br>
        环比 ${complaintMomChange(row.change)} 个百分点`;
    }},
    xAxis: {type: 'value', min: -limit, max: limit, name: '百分点', nameLocation: 'middle', nameGap: 28,
      nameTextStyle: {color: chartTheme.muted},
      axisLabel: {color: chartTheme.muted, showMinLabel: false, showMaxLabel: false},
      splitLine: {lineStyle: {color: chartTheme.grid}}},
    yAxis: {type: 'category', inverse: true, data: rows.map(row => row.channel),
      axisTick: {show: false}, axisLine: {show: false},
      axisLabel: {color: chartTheme.ink, width: 148, overflow: 'truncate', interval: 0}},
    series: [{type: 'bar', barMaxWidth: 13, data: rows.map(row => ({
      value: row.change,
      itemStyle: {color: row.change > 0 ? themeColor('--signal-rose') : chartTheme.accent},
      label: {show: true, position: row.change < 0 ? 'left' : 'right', color: chartTheme.ink,
        formatter: complaintMomChange(row.change)},
    })), markLine: {silent: true, symbol: 'none', label: {show: false},
      lineStyle: {color: chartTheme.muted, type: 'solid'}, data: [{xAxis: 0}]}}],
  }, true);
  chart.off('click');
  chart.on('click', 'series.bar', ({dataIndex}) => selectComplaintChannel(rows[dataIndex].channel));
}

function renderComplaintTags(problems, selectedTag) {
  const select = $('#complaintTag');
  const options = [...problems.options];
  if (selectedTag && !options.includes(selectedTag)) options.push(selectedTag);
  select.replaceChildren(new Option('全部问题标签',''), ...options.map(tag => new Option(tag, tag)));
  select.value = selectedTag;
  const hasOther = problems.rows.some(row => row.other > 0);
  const columns = ['问题标签','咨询量','占全部咨询', ...problems.channels, ...(hasOther ? ['其他渠道'] : [])];
  $('#complaintTagColumns').innerHTML = '<tr>' + columns.map(value =>
    `<th scope="col">${esc(value)}</th>`).join('') + '</tr>';
  $('#complaintTagRows').innerHTML = problems.rows.map(row =>
    `<tr><td><button type="button" class="order-link" data-tag="${esc(row.label)}">${esc(row.label)}</button></td>
      <td>${fmt(row.consultations)}</td><td>${complaintRate(row.share)}</td>${row.channels.map(value => '<td>' + fmt(value) + '</td>').join('')}
      ${hasOther ? '<td>' + fmt(row.other) + '</td>' : ''}</tr>`).join('') ||
    blankRow(columns.length, '当前筛选没有匹配的问题标签');
  $('#complaintTagScope').textContent = '占比以当前所属期和渠道的全部咨询为分母' +
    (hasOther ? ' · 单列展示咨询量最多的 5 个渠道' : '');
  $('#complaintTagPlot').hidden = !problems.trend.length;
}

async function drawComplaintCharts() {
  const data = complaintReport;
  if (!data?.monthly.length || VIEW !== 'complaints') return;
  try { await loadChartLibrary(); } catch { return; }
  if (data !== complaintReport || VIEW !== 'complaints' || $('#complaintResults').hidden) return;
  const series = [{name:'咨询',color:chartTheme.accent}, {name:'负向反馈',color:chartTheme.volume}];
  const draw = (id, rows, stats, type, formatter) => {
    const chart = initChart(id);
    const base = winitTrendOptions(rows, 'month', formatter);
    chart.setOption({...base, xAxis:{...base.xAxis, axisLabel:{...base.xAxis.axisLabel,showMaxLabel:true}},
      legend:{...base.legend, show:stats.length > 1},
      tooltip:{...base.tooltip, valueFormatter:formatter},
      series:stats.map(item => ({name:item.name,type,data:rows.map(row => row[item.field]),
        itemStyle:{color:item.color}, barMaxWidth:24, symbolSize:6, connectNulls:false,
        ...(type === 'line' ? {lineStyle:{width:2,type:item.dash ? 'dashed' : 'solid'}} : {}),
        ...(item.showValues ? {
          label:{show:true, position:'bottom', distance:5, color:chartTheme.ink, fontSize:11,
            formatter:({value}) => value == null ? '' : formatter(value)},
          labelLayout:({dataIndex, rect, labelRect}) => {
            const stagger = chart.getWidth() < rows.length * 40 && dataIndex % 2 ? 18 : 0;
            const baseline = chart.convertToPixel({yAxisIndex:0}, 0);
            const dy = labelRect.y + labelRect.height + stagger > baseline
              ? rect.y - labelRect.y - labelRect.height - 5 - stagger
              : stagger;
            return {dy, hideOverlap:true};
          },
        } : {})})),
    }, true);
  };
  const months = data.monthly.map(row => ({...row,start:row.key}));
  draw('complaintVolume', months, [
    {...series[0],name:'咨询量',field:'consultations'}, {...series[1],name:'负向反馈量',field:'negative'},
  ], 'bar', fmt);
  draw('complaintRate', months, [
    {...series[0],name:'咨询率',field:'consultationsRate'},
    {...series[1],name:'负向反馈率',field:'negativeRate',dash:true,color:chartTheme.muted,showValues:true},
  ], 'line', complaintRate);
  if (data.problems.trend.length) {
    const rows = data.problems.trend.map(row => ({...row,start:row.month}));
    draw('complaintTagPlot', rows, [{...series[0],name:'咨询量',field:'consultations'}], 'bar', fmt);
  }
  resizeVisibleCharts();
}

/* ================= 库存与库龄 ================= */
let winitMode = 'stock';
let winitPage = 1;
let winitPageSize = 40;
let winitRead;
let winitAgeRead;
let winitInventoryFilters;
let winitFeeFilters;
let winitAgeReport;
let winitAgePaintedQuery;
let winitFeeReport;
let winitFeeScope = '';
let winitFeeRead;
let initialFeeRead;
let winitFeePage = 1;
let winitFeePageSize = 40;
let winitAgePeriod = 'week';
let winitFeePeriod = 'week';
let feeChannelKey = '';
let feeChannelPicker;
const feeSummaryTtl = 12 * 60 * 60 * 1000;
const feeChannelDimensions = {lastmile:'C 端渠道', channel:'当前渠道', group:'自定义渠道', provider:'后台物流商'};
const winitAgeLabels = ['0–30 天', '31–60 天', '61–90 天', '91–180 天', '181 天及以上'];
const winitStatusText = {
  restricted: '请在登录模式下查看万邑通数据',
  unconfigured: '等待配置万邑通授权',
  waiting: '等待首次同步万邑通数据',
  unmatched: '暂未匹配到万邑通出库单',
  ambiguous: '运单匹配到多个记录，待核对',
  unbilled: '已匹配万邑通出库单，等待可归属的结算明细',
  shared: '存在待拆分的费用，暂未计入本单',
  not_applicable: '暂无已关联的履约费用',
};

function setWinitMode(mode) {
  winitMode = mode;
  winitPage = 1;
  const age = mode === 'age';
  $('#winitModes').querySelectorAll('button').forEach(button =>
    button.setAttribute('aria-pressed', String(button.dataset.mode === mode)));
  for (const key of ['bucket', 'currency', 'returns']) {
    winitInventoryFilters[key].closest('.filter-select').hidden = key === 'returns' ? age : !age;
  }
  const search = winitInventoryFilters.q;
  search.placeholder = age ? '搜索 SKU、商品或条码' : '搜索 SKU 或商品';
  search.setAttribute('aria-label', search.placeholder);
  if (!age) $('#winitAgeTrends').hidden = true;
  $('#winitDataTitle > span:last-child').textContent = age ? '万邑通计费库龄明细' : '万邑通库存明细';
}

function setupWinitControls(route) {
  winitInventoryFilters = makeFilters($('#winitFilters'), [
    quickDateFilter('days'), {type:'time-range', dateOnly:true},
    {type:'multi', key:'warehouse', label:'仓库', options:[], total:0},
    {key:'bucket', label:'库龄', defaultLabel:'全部库龄', options:winitAgeLabels.map((t,i) => ({v:String(i),t}))},
    {key:'currency', label:'原币币种', defaultLabel:'自动币种'},
    {key:'returns', label:'库存类型', defaultLabel:'全部库存类型', options:[{v:'N',t:'正常库存'},{v:'Y',t:'退货库存'}]},
    {type:'text', key:'q', label:'搜索 SKU 或商品', w:192},
  ], () => run(refreshWinitInventory));
  winitInventoryFilters.q.maxLength = 120;
  setWinitMode(route === 'inventory-age' ? 'age' : 'stock');
  $('#winitRefresh').onclick = () => run(() => Promise.all([loadWinitInventory(), loadWinitAgeTrend()]));
  const drillChannel = key => {
    feeChannelKey = key;
    winitFeePage = 1;
    run(loadWinitFeesReport);
  };
  feeChannelPicker = setupChannelSearch($('#feeTrendChannel'), '费用趋势渠道', drillChannel);
  $('#feeChannelRows').onclick = event => {
    const button = event.target.closest('[data-fee-channel]');
    if (button) {
      drillChannel(button.dataset.feeChannel);
      $('#winitFeeReport').scrollIntoView({block:'start'});
    }
  };
  $('#feeChannelClear').onclick = () => drillChannel('');
  $('#winitFeeLedger').onclick = event => {
    const button = event.target.closest('[data-fee-order]');
    if (button) run(() => openOrder(button.dataset.feeOrder, button));
  };
  $('#winitModes').onclick = event => {
    const button = event.target.closest('[data-mode]');
    if (!button || button.dataset.mode === winitMode) return;
    setWinitMode(button.dataset.mode);
    history.replaceState(null, '', winitMode === 'age' ? '#inventory-age' : '#inventory');
    run(refreshWinitInventory);
  };
  for (const [id, select] of [
    ['winitAgePeriod', period => { winitAgePeriod = period; renderWinitAgeTrends(); }],
    ['winitFeePeriod', period => { winitFeePeriod = period; renderWinitFeeTrends(); }],
  ]) {
    const group = $('#' + id);
    group.onclick = event => {
      const button = event.target.closest('[data-winit-period]');
      if (!button) return;
      for (const child of group.querySelectorAll('button')) setSwitchChoice(child, child === button);
      select(button.dataset.winitPeriod);
    };
  }
}

let feeDetails, feeFilterTimer;
function queueFeeFilter(details, reason) {
  clearTimeout(feeFilterTimer);
  winitFeeRead?.abort();
  winitFeePage = 1;
  feeFilterTimer = setTimeout(() => run(() => loadWinitFeesReport(details)),
    reason === 'search' || reason === 'reset' ? 0 : 280);
}

function ensureFeeDetails() {
  if (feeDetails) return;
  feeDetails = makeFilters($('#feeDetailFilters'), [
    {type:'text', key:'q', label:'履约单号、订单号、平台单号、万邑通出库单号、包裹号、物流单号或账单号',
      placeholder:'履约单 / 订单 / 万邑通 / 物流单号', w:265, submit:true},
    {type:'multi',key:'charge',label:'费用项', options:[]},
    {type:'multi',key:'pf',label:'平台',options:META?.filterOptions?.pf || []},
    {key:'source',label:'费用来源',defaultLabel:'全部来源',
     options:[{v:'winit',t:'万邑通'},{v:'yunexpress',t:'云途'},{v:'3PE',t:'3PE'}]},
    {type:'time-range'}
  ], (_, reason) => queueFeeFilter(true, reason));
  feeDetails.q.maxLength = 120;
  const range = $('#feeDetailFilters .filter-time-range');
  range.setAttribute('aria-label','扣费时间（北京时间）');
  range.prepend(el('span','fee-detail-time','扣费时间'));
  range.title = '扣费时间按北京时间筛选';
}

function detailParams() {
  return Object.fromEntries(Object.entries(readF(feeDetails)).map(([key,value]) => ['detail_' + key,value]));
}

async function loadFeeFilters() {
  if (winitFeeFilters) return;
  if (!META && defaultFilterPreset('fulfillment-fees')) await loadMeta();
  if (winitFeeFilters || VIEW !== 'fees') return;
  const host = $('#winitFeeFilters');
  let dimension = 'lastmile';
  const reload = (_, reason) => {
    const next = winitFeeFilters.dimension.value;
    if (next !== dimension || reason === 'reset') feeChannelKey = '';
    dimension = next;
    winitFeePage = 1;
    updateDateOptions(winitFeeFilters, winitFeeFilters.date_basis.value);
    queueFeeFilter(false, reason);
  };
  winitFeeFilters = makeFilters(host, [
    {type:'text', key:'q', label:'履约单 / 运单 / 订单 / 平台单', w:264},
    ...commonDateFilters(),
    {key:'dimension', label:'比较渠道', defaultValue:'lastmile',
      options:Object.entries(feeChannelDimensions).map(([v,t]) => ({v,t}))},
    {key:'currency', label:'原币币种', defaultLabel:'全部币种'},
    {type:'multi', key:'charge', label:'费用项', options:[], total:0},
  ], reload);
  winitFeeFilters.q.maxLength = 120;
  ensureFeeDetails();
  updateDateOptions(winitFeeFilters, winitFeeFilters.date_basis.value);
  attachFilterPresets('fulfillment-fees', '履约费用', host, winitFeeFilters, {onApply:reload});
}

function loadFeeFilterOptions() {
  const status = $('#winitFeeMetaStatus');
  return loadMeta().then(() => {
    feeDetails?.pf.setOptions(META.filterOptions.pf || [], META.range.orders);
    status.hidden = true;
  }).catch(error => {
    if (VIEW === 'fees') {
      status.hidden = false;
      feeRetry(status, '筛选选项暂时无法读取。', loadFeeFilterOptions);
    }
    throw error;
  });
}

function readWinitFilters(refs) {
  const result = readDateFilters(refs);
  if (result.days === 'custom') result.days = '0';
  return result;
}

function fillWinitCurrencies(input, currencies, allCurrencies = false) {
  const selected = input.value;
  const defaultLabel = allCurrencies ? '全部币种' : currencies[0] ? `自动币种（${currencies[0]}）` : '自动币种';
  input.replaceChildren(new Option(defaultLabel, ''),
    ...[...new Set([...currencies, selected].filter(Boolean))].map(code => new Option(code, code)));
  input.value = selected;
}

function winitInventoryQuery() {
  const filters = readWinitFilters(winitInventoryFilters);
  if (winitMode === 'age') delete filters.returns;
  else delete filters.currency;
  return filters;
}

function refreshWinitInventory() {
  acceptUpdate();
  winitPage = 1;
  return Promise.all([loadWinitInventory(), loadWinitAgeTrend()]);
}

async function loadWinitInventory() {
  if (VIEW !== 'inventory') return;
  winitRead?.abort();
  const read = winitRead = new AbortController();
  const age = winitMode === 'age';
  const filters = winitInventoryQuery();
  delete filters.currency;
  const labels = age ? ['SKU / 商品', '仓库', '上架日期', '库龄', '计费库存', '仓租', '类型'] :
    ['SKU / 商品', '仓库', '在库', '可用', '待出库', '冻结', '在途入库', 'DOI'];
  $('#winitHead').innerHTML = `<tr>${labels.map(label => `<th scope="col">${label}</th>`).join('')}</tr>`;
  $('#winitBody').innerHTML = blankRow(labels.length, '正在加载…');
  $('#winitStatus').textContent = '';
  $('#winitPager').hidden = $('#winitAgeChart').hidden = true;
  let result;
  try {
    result = await api('/api/winit/inventory?' + qs({mode:winitMode, ...filters}, winitPage, winitPageSize),
      {signal:read.signal, cache:'no-store'});
  } catch (error) {
    if (read.signal.aborted) return;
    $('#winitBody').innerHTML = blankRow(labels.length, '万邑通数据读取失败，请刷新重试');
    return;
  }
  if (read.signal.aborted || VIEW !== 'inventory') return;
  if (result.status !== 'ready') {
    $('#winitBody').innerHTML = blankRow(labels.length, winitStatusText[result.status] || '暂无数据');
    $('#winitStatus').textContent = result.syncFailed ? '同步异常，请核对万邑通授权和仓库配置' : '';
    return;
  }
  const warehouses = result.warehouses.map(row => {
    const name = row.name && row.name !== row.warehouse ? `${row.name}（${row.warehouse}）` : row.warehouse;
    const lastDate = age && !row.rows && row.lastDate ? ` · 有记录至 ${row.lastDate}` : '';
    return {v:row.warehouse, t:name + lastDate, n:row.rows};
  });
  winitInventoryFilters.warehouse.setOptions(warehouses, age ? warehouses.reduce((sum, row) => sum + row.n, 0) : result.total);
  if (age) fillWinitCurrencies(winitInventoryFilters.currency, result.currencies);
  $('#winitStatus').textContent = [
    result.date && `${age ? '计费日期' : '库存日期'} ${result.date}`,
    result.syncedAt && `最近成功同步 ${syncTime(result.syncedAt)}`,
    result.syncFailed && '同步异常，显示最近成功数据',
  ].filter(Boolean).join(' · ');
  $('#winitBody').innerHTML = result.rows.map(row => `
    <tr><td><b>${esc(row.sku) || (age && row.barcode ? `条码 ${esc(row.barcode)}` : '—')}</b>
    ${row.name && row.name !== row.sku ? `<div class="cell-sub">${esc(row.name)}</div>` : ''}
    ${!age && [row.specification, row.returns === 'Y' ? '退货库存' : ''].filter(Boolean).length ?
      `<div class="cell-sub">${esc([row.specification, row.returns === 'Y' ? '退货库存' : ''].filter(Boolean).join(' · '))}</div>` : ''}</td>
    <td>${esc(row.warehouse_name || row.warehouse)}</td>
    ${age ? `<td>${esc(row.shelved) || '—'}</td><td>${fmt(row.age)} 天</td><td>${fmt(row.units)}</td>
      <td>${esc(row.currency)} ${esc(row.amount)}</td><td>${row.adjustment ? '重算' : '计费'}</td>` :
      ['onhand', 'available', 'pending', 'frozen', 'inbound'].map(key => `<td>${fmt(row[key])}</td>`).join('') +
        `<td>${row.doi == null ? '—' : row.doi.toLocaleString('zh-CN', {maximumFractionDigits:2})}</td>`}</tr>
  `).join('') || blankRow(labels.length, '没有符合条件的明细');
  if (age && result.distribution.some(Boolean)) {
    const max = Math.max(...result.distribution);
    $('#winitAgeBars').innerHTML = winitAgeLabels.map((label, index) => {
      const count = result.distribution[index];
      return `<div class="winit-age-bar"><span>${label}</span><div class="rank-track" aria-hidden="true">
        <span style="width:${count / max * 100}%"></span></div><b>${fmt(count)} 件</b></div>`;
    }).join('');
    $('#winitAgeChart').hidden = false;
  }
  winitPage = result.page;
  $('#winitPager').hidden = !result.total;
  pager($('#winitPager'), result.total, winitPage, winitPageSize, page => {
    winitPage = page;
    run(loadWinitInventory);
  }, {sizes:[20, 40, 100], changeSize:size => {
    winitPageSize = size;
    winitPage = 1;
    run(loadWinitInventory);
  }});
}

function winitMoney(value, currency, exact = false) {
  if (value == null) return '—';
  const display = exact ? String(value).replace(/^-?\d+/, whole => whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',')) :
    Number(value).toLocaleString('zh-CN', {minimumFractionDigits:2, maximumFractionDigits:4});
  return [currency, display].filter(Boolean).join(' ');
}

function winitPeriodLabel(row, period) {
  if (period === 'month') return row.start.slice(0, 7);
  if (period === 'week') return `${row.start.slice(5)}–${row.end.slice(5)}`;
  return row.start.slice(5);
}

function winitChange(value, percent = true) {
  return value == null ? '—' : (value > 0 ? '+' : '') + (percent ? value.toFixed(1) + '%' : fmt(value));
}

function winitTrendOptions(rows, period, formatter, periodLabel = winitPeriodLabel) {
  return {
    animation:chartMotion, animationDuration:220,
    grid:{left:8, right:12, top:34, bottom:8, containLabel:true},
    tooltip:{...chartTip, trigger:'axis'},
    legend:{top:0, textStyle:{color:chartTheme.muted}},
    xAxis:{type:'category', data:rows.map(row => periodLabel(row, period) + (row.partial ? '*' : '')),
      axisTick:{show:false}, axisLabel:{hideOverlap:true,color:chartTheme.muted}},
    yAxis:{type:'value', axisLabel:{color:chartTheme.muted,formatter}, splitLine:{lineStyle:{color:chartTheme.grid}}},
  };
}

function winitMoneyLine(name, rows, currency, moneyFormat = winitMoney) {
  return {name, type:'line', smooth:0.24, symbol:'circle', symbolSize:5, connectNulls:false,
    data:rows.map(row => row.amount == null ? null : Number(row.amount)), itemStyle:{color:chartTheme.accent},
    label:{show:rows.length <= 16, distance:8, formatter:({value}) => Number(value).toLocaleString('zh-CN', {
      minimumFractionDigits:moneyFormat === winitMoney ? 0 : 2, maximumFractionDigits:2,
    })},
    labelLayout:{hideOverlap:true}, tooltip:{valueFormatter:value => moneyFormat(value, currency)}};
}

async function loadWinitAgeTrend() {
  winitAgeRead?.abort();
  if (VIEW !== 'inventory' || winitMode !== 'age') return;
  const read = winitAgeRead = new AbortController();
  const query = qs(winitInventoryQuery());
  if (query !== winitAgePaintedQuery || !winitAgeReport) {
    winitAgeReport = null;
    showWinitAgeTrend('正在读取仓租与库龄趋势…');
  } else renderWinitAgeTrends();
  void loadChartLibrary().catch(() => {});
  try {
    const data = await api('/api/winit/age-analysis?' + query, {signal:read.signal, cache:'no-store'});
    if (read.signal.aborted || VIEW !== 'inventory' || winitMode !== 'age') return;
    winitAgeReport = data.status === 'ready' ? data : null;
    winitAgePaintedQuery = query;
    if (winitAgeReport) renderWinitAgeTrends();
    else showWinitAgeTrend(winitStatusText[data.status] || '暂无仓租与库龄趋势');
  } catch {
    if (!read.signal.aborted && VIEW === 'inventory' && winitMode === 'age') {
      winitAgeReport = null;
      showWinitAgeTrend('仓租与库龄趋势读取失败，请刷新重试');
    }
  }
}

function showWinitAgeTrend(message = '') {
  $('#winitAgeTrends').hidden = false;
  $('#winitAgeTrendMessage').textContent = message;
  $('#winitAgeTrendMessage').hidden = !message;
  $('#agePeriodNote').hidden = Boolean(message);
  $('#winitAgeTrendContent').hidden = Boolean(message);
}

function renderWinitAgeTrends() {
  if (VIEW !== 'inventory' || winitMode !== 'age' || !winitAgeReport) return;
  const report = winitAgeReport;
  const rows = report.schedule[winitAgePeriod];
  if (!rows.some(row => row.observed)) {
    showWinitAgeTrend('没有符合条件的仓租与库龄记录');
    return;
  }
  showWinitAgeTrend();
  $('#winitAgeTrendRows').innerHTML = rows.slice().reverse().map(row => `<tr>
    <th scope="row">${winitPeriodLabel(row, winitAgePeriod)}${row.partial ? ' · 部分' : ''}</th>
    <td>${row.observed} / ${row.days}</td><td>${esc(winitMoney(row.amount, report.currency))}</td><td>${winitChange(row.change)}</td>
    <td>${row.snapshotDay || '—'}</td><td>${fmt(row.units)}</td><td>${winitChange(row.unitsChange, false)}</td></tr>`).join('');
  void drawWinitTrends('age');
}

async function loadWinitFeesReport(ledgerOnly = false) {
  clearTimeout(feeFilterTimer);
  if (!ledgerOnly) acceptUpdate();
  if (VIEW !== 'fees') return;
  winitFeeRead?.abort();
  const read = winitFeeRead = new AbortController();
  const status = $('#winitFeeStatus');
  let liveFailure;
  if (!winitFeeReport) status.textContent = '正在读取履约费用…';
  $('#winitFeeReport').setAttribute('aria-busy', 'true');
  if (!winitFeeReport) loadChartLibrary().catch(() => {});
  try {
    await loadFeeFilters();
    if (read.signal.aborted || VIEW !== 'fees' || !winitFeeFilters) return;
    if (!META) {
      const options = loadFeeFilterOptions();
      const quickRange = winitFeeFilters.range_days.value;
      if (quickRange && quickRange !== 'custom') await options;
      else options.catch(() => {});
    }
    if (read.signal.aborted || VIEW !== 'fees') return;
    const filters = readTimedFilters(winitFeeFilters);
    filters.channel_key = feeChannelKey ||
      (filters.dimension === 'lastmile' && filters.lastmile?.length === 1 ? filters.lastmile[0] : '');
    filters.currency ||= 'all';
    const scope = feeReportPath(filters);
    ledgerOnly = ledgerOnly && scope === winitFeeScope && Boolean(winitFeeReport?.ledgerVersion);
    $('#winitFeeReport').setAttribute('aria-busy', String(!ledgerOnly));
    if (ledgerOnly) {
      if (!feeDetails.validate()) return;
      filters.ledger_only = 'true';
      filters.ledger_version = winitFeeReport.ledgerVersion;
      filters.fee_version = winitFeeReport.feeVersion;
      Object.assign(filters, detailParams());
    }
    const path = feeReportPath(filters, winitFeePage, winitFeePageSize);
    const cached = !ledgerOnly && !filters.q ? reportRecord(scope) : null;
    const preload = initialFeeRead;
    initialFeeRead = null;
    const matchingPreload = preload?.path === path;
    if (matchingPreload) read.signal.addEventListener('abort', () => preload.controller.abort(), {once:true});
    else preload?.controller.abort();
    let acceptInitialSummary = true;
    if (ledgerOnly) {
      $('#feeDetailStatus').textContent = '正在筛选明细…';
    } else if (winitFeeScope !== scope && cached && Date.now() - cached.at < feeSummaryTtl) {
      renderWinitFeeCachedSummary(cached.data, scope, cached.at, '汇总缓存');
    } else if (winitFeeReport) {
      status.textContent = '正在更新费用 · 下方为上次结果';
    }
    if (!winitFeeReport && (ME.openTest || ME.businessReports?.fees) && scope === defaultFeePath()) {
      const summary = matchingPreload ? preload.summary : requestInitialFeeSummary(read.signal);
      void summary.then(data => {
        if (data?.status === 'ready' && !winitFeeReport && acceptInitialSummary && !read.signal.aborted && VIEW === 'fees') {
          renderWinitFeeCachedSummary(data, scope, Date.parse(data.feeSnapshotAt), '汇总快照');
          if (liveFailure) renderWinitFeeFailure(liveFailure, ledgerOnly);
        }
      }).catch(() => {});
    }
    const data = await readFeeReport(path, read.signal, matchingPreload ? preload.response : null);
    acceptInitialSummary = false;
    if (read.signal.aborted || VIEW !== 'fees') return;
    if (data.status !== 'ready') {
      status.textContent = winitStatusText[data.status] || '暂无费用';
      $('#winitFeeLedger').innerHTML = blankRow(7, '暂无费用明细');
      $('#feeChannelReport').hidden = $('#winitFeeKpis').hidden = $('#winitFeeReport').hidden = $('#winitFeePager').hidden = true;
      $('#feeScopeNote').replaceChildren();
      winitFeeReport = null;
      winitFeeScope = '';
      return;
    }
    if (ledgerOnly && !Object.hasOwn(data, 'orders')) {
      status.textContent = feeWarnings(winitFeeReport);
      renderWinitFeeLedger(data);
      return;
    }
    renderWinitFeeSummary(data, scope);
    status.textContent = feeWarnings(data);
    if (Object.keys(detailParams()).length && data.ledgerVersion) {
      winitFeePage = 1;
      return loadWinitFeesReport(true);
    }
    renderWinitFeeLedger(data);
    if (!filters.q) {
      const {start, end, currencies, channelKey, channelOptions, charges, orders, billed, total, usd, usdTrend, usdCny, unconvertedCurrencies} = data;
      const channels = data.channels.map(({key, orders, billed, usd}) => ({key, orders, billed, usd}));
      persistReport(scope, {at:Date.now(), revision:dataRevision, data:{
        start, end, currencies, channelKey, channelOptions, charges, orders, billed, total, usd, usdTrend, usdCny, unconvertedCurrencies, channels,
      }});
    }
  } catch (error) {
    if (!read.signal.aborted && VIEW === 'fees') {
      if (ledgerOnly) {
        $('#winitFeePager').hidden = true;
        $('#winitFeeLedger').innerHTML = blankRow(7, '明细读取失败，汇总未变');
        feeRetry($('#feeDetailStatus'), '明细暂时无法读取，请刷新费用数据。', () => loadWinitFeesReport());
        return;
      }
      liveFailure = error;
      renderWinitFeeFailure(error, ledgerOnly);
    }
  } finally {
    if (winitFeeRead === read) $('#winitFeeReport').setAttribute('aria-busy', 'false');
  }
}

function renderWinitFeeFailure(error, ledgerOnly) {
  const message = error.name === 'TimeoutError' ? '读取实时费用超时。' : '实时费用暂时无法读取。';
  const previous = winitFeeReport?.cachedAt
    ? ` 下方为 ${syncTime(new Date(winitFeeReport.cachedAt).toISOString())} 的${winitFeeReport.cacheSource}。`
    : winitFeeReport ? ' 下方为上次成功读取的结果。' : '';
  feeRetry($('#winitFeeStatus'), message + previous, () => loadWinitFeesReport(ledgerOnly));
  if (winitFeeReport && !winitFeeReport.ledgerVersion) {
    $('#winitFeeLedger').innerHTML = blankRow(7, '实时费用明细暂时无法读取');
  }
}

async function fetchFeeResponse(path, signal, timeout = 22_000) {
  signal.throwIfAborted();
  const controller = new AbortController();
  const cancel = () => controller.abort(signal.reason);
  signal.addEventListener('abort', cancel, {once:true});
  const timer = setTimeout(() => controller.abort(new DOMException('读取费用超时', 'TimeoutError')), timeout);
  try {
    const response = await fetch(path, {credentials:'same-origin', cache:'no-store', signal:controller.signal});
    // Keep the timeout active while the report body is being downloaded.
    if (response.ok) await response.clone().arrayBuffer();
    return response;
  } catch (error) {
    if (controller.signal.aborted) throw controller.signal.reason;
    throw error;
  } finally {
    clearTimeout(timer);
    signal.removeEventListener('abort', cancel);
  }
}

async function readFeeReport(path, signal, preloaded) {
  let response;
  try {
    response = await (preloaded || fetchFeeResponse(path, signal));
  } catch (error) {
    const retryable = error.name === 'TypeError' || (preloaded && error.name === 'TimeoutError');
    if (signal.aborted || !retryable) throw error;
  }
  if (!response || [500, 502, 503, 504].includes(response.status)) {
    response = await fetchFeeResponse(path, signal);
  }
  return readApiResponse(response);
}

function requestInitialFeeSummary(signal) {
  return fetchFeeResponse('/api/fulfillment-costs/initial', signal, 5_000)
    .then(response => response.ok ? response.json() : null).catch(() => null);
}

function renderWinitFeeCachedSummary(data, scope, at, source) {
  renderWinitFeeSummary({...data, cachedAt:at, cacheSource:source}, scope);
  $('#winitFeePager').hidden = true;
  $('#winitFeeLedger').innerHTML = blankRow(7, '正在读取实时费用明细…');
  $('#winitFeeStatus').textContent = [feeWarnings(data), source + ' ' + syncTime(new Date(at).toISOString()), '正在更新'].filter(Boolean).join(' · ');
}

function feeRetry(host, message, retry) {
  const button = el('button', 'btn ghost sm', '重试');
  button.type = 'button';
  button.onclick = () => run(retry);
  host.replaceChildren(message + ' ', button);
}

function renderWinitFeeSummary(data, scope) {
  renderFeeScope(data);
  winitFeeReport = data;
  winitFeeScope = scope;
  fillWinitCurrencies(winitFeeFilters.currency, data.currencies, true);
  const choices = data.charges.map(row => ({v:row.charge,t:row.name || row.charge,n:row.rows}));
  winitFeeFilters.charge.setOptions(choices, data.total);
  feeDetails.charge.setOptions(choices, data.total);
  $('#winitFeeKpis').innerHTML = [
    ['履约单量',esc(fmt(data.orders)),'box','blue'],
    ['已匹配费用',esc(fmt(data.billed)),'check','cyan'],
    ['履约费用净额',feeUsdKpi(data.usd?.net),'chart','green'],
    ['尾程运费净额',feeUsdKpi(data.usd?.shipping),'truck','blue'],
    ['单均履约费用',esc(feeUsd(data.usd?.average)),'chart','green'],
  ].map(([label,value,name,tone]) => metricCard(label,value,'',name,tone)).join('');
  $('#winitFeeKpis').hidden = !data.orders;
  renderFeeChannels(data);
  renderWinitFeeTrends();
}

function feeReportPath(filters, page, size) {
  return reportPath('/api/fulfillment-costs?' + qs(filters, page, size));
}

function defaultFeePath(page, size) {
  return feeReportPath({date_basis:DEFAULT_DATE_BASIS, dimension:'lastmile', currency:'all'}, page, size);
}

function renderFeeScope(data) {
  const note = $('#feeScopeNote');
  const basis = dateBasisLabel[winitFeeFilters.date_basis.value] || '出库时间';
  const lines = [
    ['数据更新（北京）', data.feeSnapshotAt && syncTime(data.feeSnapshotAt)],
    [basis + '（北京）', data.start && data.end && `${data.start} 至 ${data.end}`],
    ...(data.billingRanges || []).map(r => [feeSourceName(r.source) + '账单', r.first_day + ' 至 ' + r.last_day]),
    ['折算汇率', data.usdCny && `1 USD = ${data.usdCny} CNY`],
  ];
  note.replaceChildren();
  for (const [label, value] of lines) {
    if (!value) continue;
    const row = el('div', 'fee-note-row');
    row.append(el('span','',esc(label)), el('span','',esc(value)));
    note.append(row);
  }
}

function feeWarnings(data) {
  return [
    data.unconvertedCurrencies?.length && `待设置汇率 ${data.unconvertedCurrencies.join('、')}`,
    !data.billed && data.orders && '当前筛选暂无可关联的费用',
  ].filter(Boolean).join(' · ');
}

function feeChannelName(key) {
  return key === '__ungrouped__' ? '未归组' : key === '__empty__' ? '未记录' : key;
}

function feeSourceName(source) {
  return {winit:'万邑通', yunexpress:'云途'}[source] || source;
}

const feeUsd = value => value == null ? '—' : 'USD ' + Number(value).toLocaleString('zh-CN', {
  minimumFractionDigits:2, maximumFractionDigits:2,
});

function feeUsdKpi(value) {
  const exact = esc(feeUsd(value));
  if (Math.abs(Number(value)) < 10_000) return exact;
  const amount = (Number(value) / 10_000).toLocaleString('zh-CN', {minimumFractionDigits:2, maximumFractionDigits:2});
  return `<span title="${exact}">${amount}<small> 万美元</small></span>`;
}

function renderFeeChannels(data) {
  $('#feeChannelReport').hidden = false;
  $('#feeChannelHeading').textContent = feeChannelDimensions[winitFeeFilters.dimension.value];
  $('#feeChannelClear').hidden = !feeChannelKey;
  const keys = [...new Set([...(data.channelOptions || data.channels.map(row => row.key)), data.channelKey].filter(Boolean))];
  feeChannelPicker.setOptions([{label:'全部渠道', value:''}, ...keys.map(key => ({label:feeChannelName(key), value:key}))],
    data.channelKey || '');
  $('#feeChannelRows').innerHTML = data.channels.map(row => `<tr>
    <th scope="row"><button type="button" class="fee-analysis-link" data-fee-channel="${esc(row.key)}">${esc(feeChannelName(row.key))}</button></th>
    <td>${fmt(row.orders)}</td><td>${fmt(row.billed)}</td><td>${fmt1(100 * row.billed / row.orders)}%</td>
    <td>${esc(feeUsd(row.usd?.net))}</td><td>${esc(feeUsd(row.usd?.average))}</td>
  </tr>`).join('') || blankRow(6, '没有符合条件的履约单');
}

function renderWinitFeeLedger(data) {
  $('#feeDetailStatus').textContent = '共 ' + fmt(data.total) + ' 条 · 仅筛选明细';
  $('#winitFeeLedger').innerHTML = data.rows.map(row => `<tr>
    <td><button type="button" class="fee-analysis-link mono" data-fee-order="${esc(row.order_no)}">${esc(row.order_no)}</button><div class="cell-sub">${esc(row.waybill) || '—'}</div></td>
    <td>${esc(feeChannelName(row.channel))}</td><td>${esc(row.warehouse) || '—'}<div class="cell-sub">${esc(platformName(row.platform))}</div></td>
    <td>${esc(feeSourceName(row.source))}<div class="cell-sub">${esc(row.outbound) || '—'}</div></td>
    <td>${esc(row.charged_at)}</td><td>${esc(row.name || row.charge)}${row.adjustment ? ' · 调整' : ''}</td>
    <td>${esc(feeUsd(row.amountUsd))}</td></tr>`).join('') || blankRow(7, '当前筛选范围内没有匹配的费用明细');
  winitFeePage = data.page;
  $('#winitFeePager').hidden = !data.total;
  pager($('#winitFeePager'), data.total, winitFeePage, winitFeePageSize, page => {
    winitFeePage = page;
    run(() => loadWinitFeesReport(true));
  }, {sizes:[20,40,100], changeSize:size => {
    winitFeePageSize = size;
    winitFeePage = 1;
    run(() => loadWinitFeesReport(true));
  }});
}

function renderWinitFeeTrends() {
  if (VIEW !== 'fees') return;
  const data = winitFeeReport?.usdTrend;
  const rows = data?.schedule[winitFeePeriod] || [];
  const channel = winitFeeReport?.channelKey;
  $('#winitFeeReport').hidden = !winitFeeReport;
  $('#winitFeeTrendTitle').textContent = channel ? `${feeChannelName(channel)} 单均费用趋势` : '履约费用趋势';
  $('#winitFeeTrendContent').hidden = !rows.length;
  $('#winitFeeTrendNote').hidden = !rows.length;
  $('#winitFeeTrendEmpty').hidden = !!rows.length;
  if (!rows.length) return;
  const charges = data.breakdown.filter(row => row.average != null)
    .sort((a,b) => Math.abs(Number(b.average)) - Math.abs(Number(a.average)));
  const peak = Math.max(0.01, ...charges.map(row => Math.abs(Number(row.average))));
  $('#winitFeeBreakdown').innerHTML = charges.map(row => `<div title="${esc(`${row.name} · ${fmt(row.billed)} 票 · 净额 ${feeUsd(row.amount)}`)}">
    <span>${esc(row.name)}</span>
    <span class="rank-track" aria-hidden="true"><span class="${Number(row.amount) < 0 ? 'credit' : ''}"
      style="width:${Math.abs(Number(row.average)) / peak * 100}%"></span></span><b>${esc(feeUsd(row.average))}</b>
  </div>`).join('') || '<p class="tip">暂无单票费用数据</p>';
  const headings = channel ? ['履约单周期', '已计费 / 履约单量', '费用覆盖率', '单均费用', '较上期 / 单', '单均环比', '费用净额'] :
    ['履约单周期', '有费用记录的天数 / 周期天数', '履约费用净额', '环比'];
  $('#winitFeeTrendHead').innerHTML = headings.map(text => `<th scope="col">${text}</th>`).join('');
  $('#winitFeeTrendRows').innerHTML = rows.slice().reverse().map(row => {
    const cells = channel ? [
      `${fmt(row.billed)} / ${fmt(row.orders)}`,
      row.orders ? `${fmt1(100 * row.billed / row.orders)}%` : '—',
      feeUsd(row.average),
      row.averageDelta == null ? '—' : `${Number(row.averageDelta) > 0 ? '+' : Number(row.averageDelta) < 0 ? '−' : ''}${feeUsd(Math.abs(row.averageDelta))}`,
      winitChange(row.averageChange),
      feeUsd(row.amount),
    ] : [`${row.observed} / ${row.days}`, feeUsd(row.amount), winitChange(row.change)];
    const partial = channel ? row.pricePartial : row.partial;
    return `<tr><th scope="row" title="${row.start} 至 ${row.end}">${feePeriodLabel(row, winitFeePeriod)}${partial ? ' · 部分' : ''}</th>
      ${cells.map(value => `<td>${esc(value)}</td>`).join('')}</tr>`;
  }).join('');
  const period = winitFeePeriod;
  const canCompare = rows.some(row => row.averageDelta != null);
  $('#winitFeeTrendNote').textContent = channel ?
    '单均费用按可折算成美元的已计费履约单计算。环比仅比较相邻完整周期，费用覆盖率差异会影响比较。'
      + (canCompare ? '' : ` ${period === 'month' ? '选择包含至少两个相邻完整月份的日期范围。' : '当前筛选暂无可比较的相邻完整周期。'}`) :
    '* 期间未结束或费用尚未覆盖全部履约单。环比按相邻完整周期计算。';
  void drawWinitTrends('fees');
}

function feePeriodLabel(row, period) {
  if (period !== 'week') return winitPeriodLabel(row, period);
  const match = META?.filterOptions.week?.find(week => week.start === row.start);
  if (match) return match.v;
  const start = new Date(row.start + 'T00:00:00Z');
  const year = Math.max(start.getUTCFullYear(), Number(winitFeeReport.start?.slice(0, 4)) || 0);
  const january = new Date(Date.UTC(year, 0, 1));
  return 'W' + (1 + Math.floor(((start - january) / 86_400_000 + january.getUTCDay()) / 7));
}

function feePeriodDate(row) {
  return row.start === row.end ? row.start : `${row.start} 至 ${row.end}`;
}

async function drawWinitTrends(view) {
  try { await loadChartLibrary(); } catch { return; }
  const age = view === 'age';
  if (age ? VIEW !== 'inventory' || winitMode !== 'age' : VIEW !== 'fees') return;
  const currency = age ? winitAgeReport?.currency : 'USD';
  const report = age ? winitAgeReport : winitFeeReport?.usdTrend;
  const period = age ? winitAgePeriod : winitFeePeriod;
  const rows = report?.schedule[period];
  if (!rows?.length) return;
  const price = !age && !!winitFeeReport.channelKey;
  const seriesRows = price ? rows.map(row => ({...row, amount:row.average, partial:row.pricePartial})) : rows;
  const options = winitTrendOptions(seriesRows, period, compactCount, age ? winitPeriodLabel : feePeriodLabel);
  if (price) Object.assign(options.yAxis, {scale:true, minInterval:0.01});
  if (!age && period === 'week') options.tooltip.formatter = points => {
    const point = points[0];
    const row = seriesRows[point?.dataIndex];
    return row ? `${feePeriodLabel(row, period)} · ${feePeriodDate(row)}<br>${point.marker}${point.seriesName} ${feeUsd(row.amount)}` : '';
  };
  initChart(age ? 'winitRentTrend' : 'winitFeeTrend').setOption({
    ...options,
    animation: !age && chartMotion,
    series:[winitMoneyLine(age ? '仓租' : price ? '单均费用（USD）' : '履约费用净额', seriesRows, currency, age ? winitMoney : feeUsd)],
  }, {notMerge:true});
  if (age) {
    const colors = [chartTheme.accent, '#66849b', '#a69371', '#a27356', '#8c6480'];
    initChart('winitAgeTrend').setOption({...winitTrendOptions(rows, period, compactCount), animation:false,
      series:winitAgeLabels.map((name, band) => ({
        type:'bar', name, stack:'age', barMaxWidth:30, itemStyle:{color:colors[band]},
        data:rows.map(row => row.bands?.[band] ?? null), tooltip:{valueFormatter:value => `${fmt(value)} 件`},
      })),
    }, {notMerge:true});
  }
  resizeVisibleCharts();
}

/* ================= 数据总览 ================= */
let DF = null;
let renderedDash = null;
let overviewTimingBasis = 'shipped';
let overviewTimingFilters;
let overviewMonthly;
let paintedOverview = null;
const DEFAULT_DATE_BASIS = 'shipped';
const TRACK_DATE_BASIS = 'created';
const dateBasisLabel = {paid: '支付时间', created: '创建时间', shipped: '出库时间'};
const commonFilterLabels = {month:'月份', week:'周次', wh:'仓库', pf:'平台', cr:'后台物流商',
  channel:'当前渠道', channel_group:'自定义渠道', lastmile:'C 端渠道', cn:'国家'};
const trend = { created: [], shipped: [], paid: [], filters: {}, span: 45, basis: DEFAULT_DATE_BASIS };
const channelGroupPath = '/api/overview/channel-groups';
let channelGroups;
let chosenChannels = new Set();

async function loadChannelGroups() {
  return presentReport('channelGroups', channelGroupPath, renderChannelGroups);
}

function renderChannelGroups(data) {
  const host = $('#channelGroupRulesBody');
  host.innerHTML = data.groups.map(group => `<tr><td><b>${esc(group.name)}</b></td>
    <td><ul class="channel-group-members">${group.channels.map(channel => `<li>${esc(channel)}</li>`).join('')}</ul></td>
    ${can('configure') ? `<td><button type="button" class="btn ghost sm" data-edit-group="${esc(group.name)}">编辑</button></td>` : ''}</tr>`)
    .join('') || blankRow(can('configure') ? 3 : 2, '暂无自定义渠道分组');
}

async function openChannelGroups(button, name = '') {
  if (!can('configure')) return;
  button.disabled = true;
  try {
    const [settings] = await Promise.all([api(channelGroupPath), loadMeta()]);
    channelGroups = settings;
    const choice = $('#channelGroupChoice');
    choice.replaceChildren(new Option('新增分组', ''), ...settings.groups.map(group => new Option(group.name, group.name)));
    choice.value = name;
    if (choice.selectedIndex < 0) choice.value = '';
    editChannelGroup();
    $('#channelGroupsDialog').showModal();
  } finally {
    button.disabled = false;
  }
}

function editChannelGroup() {
  const name = $('#channelGroupChoice').value;
  const group = channelGroups.groups.find(item => item.name === name);
  chosenChannels = new Set(group?.channels || []);
  $('#channelGroupName').value = name;
  $('#channelGroupSearch').value = '';
  $('#channelGroupError').textContent = '';
  $('#channelGroupRemove').hidden = !group;
  renderChannelGroupOptions();
}

function renderChannelGroupOptions() {
  const active = $('#channelGroupChoice').value;
  const query = $('#channelGroupSearch').value.trim().toLocaleLowerCase();
  const channels = new Map((META.filterOptions.channel || []).map(channel => [channel.v, channel.n]));
  const otherGroups = new Map(channelGroups.groups.filter(item => item.name !== active)
    .flatMap(item => item.channels.map(key => [key, item.name])));
  chosenChannels.forEach(key => { if (!channels.has(key)) channels.set(key, 0); });
  const options = [...channels].filter(([key]) => key.toLocaleLowerCase().includes(query));
  options.sort(([a, n], [b, m]) => Number(chosenChannels.has(b)) - Number(chosenChannels.has(a)) || m - n);
  const host = $('#channelGroupOptions');
  function bulk(invert) {
    for (const [key] of options) {
      if (otherGroups.has(key)) continue;
      if (invert && chosenChannels.has(key)) chosenChannels.delete(key);
      else chosenChannels.add(key);
    }
    renderChannelGroupOptions();
  }
  $('#groupAll').onclick = () => bulk(false);
  $('#groupInvert').onclick = () => bulk(true);
  const rows = options.map(([key, count]) => {
    const label = el('label', 'multi-row');
    const box = el('input');
    box.type = 'checkbox';
    box.checked = chosenChannels.has(key);
    box.disabled = otherGroups.has(key);
    box.onchange = () => {
      if (box.checked) chosenChannels.add(key);
      else chosenChannels.delete(key);
      $('#channelGroupSelected').textContent = `已选 ${chosenChannels.size} 个当前渠道`;
    };
    label.append(box, el('span', '', key), el('small', '', otherGroups.get(key) || fmt(count)));
    return label;
  });
  host.replaceChildren(...(rows.length ? rows : [el('p', 'empty', '没有匹配的当前渠道')]));
  $('#channelGroupSelected').textContent = `已选 ${chosenChannels.size} 个当前渠道`;
}

async function saveChannelGroup(remove) {
  if (!can('configure')) return;
  const active = $('#channelGroupChoice').value;
  const name = $('#channelGroupName').value.trim();
  const error = $('#channelGroupError');
  if (!remove && (!name || !chosenChannels.size)) {
    error.textContent = '请填写分组名称，并勾选至少一个当前渠道。';
    return;
  }
  const groups = channelGroups.groups.filter(group => group.name !== active);
  if (!remove) groups.push({name, channels: [...chosenChannels]});
  const controls = ['channelGroupSave', 'channelGroupRemove', 'channelGroupsClose', 'channelGroupChoice',
    'channelGroupName', 'channelGroupSearch'].map(id => document.getElementById(id));
  controls.forEach(control => { control.disabled = true; });
  error.textContent = '';
  try {
    channelGroups = await api(channelGroupPath, {method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({revision: channelGroups.revision, groups})});
  } catch (failure) {
    error.textContent = failure.message;
    return;
  } finally {
    controls.forEach(control => { control.disabled = false; });
  }
  $('#channelGroupsDialog').close();
  invalidatePages();
  metaFetch = null;
  toast(remove ? '已删除分组' : '已保存渠道分组');
  await Promise.all([revalidateMeta(true), loadChannelGroups()]);
}
function drawWeekCalendar(weeks) {
  const body = $('#weekCalendarBody');
  if (body.rows.length) return;
  body.innerHTML = weeks.map(week => {
    const sunday = Date.parse(week.start + 'T00:00:00Z');
    const days = Array.from({length: 7}, (_, offset) =>
      new Date(sunday + offset * 86_400_000).toISOString().slice(0, 10));
    return `<tr><th scope="row">${esc(week.v)}</th>
      ${[week.start, week.end, ...days].map(day =>
        `<td class="${day.startsWith('2026-') ? '' : 'cross-year'}"><time datetime="${esc(day)}">${esc(day)}</time></td>`).join('')}
    </tr>`;
  }).join('') || blankRow(10, '暂时无法读取周次表');
}

function dateBasisFilter() {
  return {type: 'select', label: '筛选时间', key: 'date_basis',
    defaultValue: DEFAULT_DATE_BASIS,
    options: Object.entries(dateBasisLabel).map(([v, t]) => ({v, t}))};
}

function updateDateOptions(filters, basis) {
  if (!META) return;
  const options = META.dateOptions?.[basis];
  for (const key of ['month', 'week']) {
    filters[key]?.setOptions(options?.[key] || META.filterOptions[key] || [],
      options?.total ?? META.range.orders);
  }
}

function quickDateFilter(key = 'range_days') {
  const allDates = key === 'days' ? '0' : '';
  return {type:'date-preset', key, label:'统计周期', defaultValue:allDates,
    options:[...['7','14','30','60','90'].map(value => ({v:value,t:'近 ' + value + ' 天'})),
      {v:allDates,t:'全部日期'},{v:'yesterday',t:'昨天'},{v:'custom',t:'自定义日期'}]};
}

function commonDateFilters(datePreset = quickDateFilter()) {
  return [
    datePreset,
    dateBasisFilter(),
    { type: 'time-range' },
    ...Object.entries(commonFilterLabels).map(([key, label]) =>
      ({ type: 'multi', key, label, options: META?.filterOptions[key] || [] })),
  ];
}

async function loadDash() {
  acceptUpdate();
  const initial = !DF && !META && !defaultFilterPreset('overview') ?
    loadOverview({date_basis: DEFAULT_DATE_BASIS}) : null;
  initial?.catch(() => {});
  loadChartLibrary().catch(() => {});
  try {
    await loadMeta();
  } catch (error) {
    if (!initial) throw error;
    if (VIEW === 'dash') {
      const retry = el('button', 'btn ghost sm', '重试筛选项');
      retry.type = 'button';
      retry.onclick = () => run(loadDash);
      $('#dashFilters').replaceChildren(retry);
    }
    return initial;
  }
  if (VIEW !== 'dash') return;
  if (!DF) {
    const host = $('#dashFilters');
    DF = makeFilters(host, commonDateFilters(), () => scheduleReport('dash',loadDash));
    attachFilterPresets('overview', '数据总览', host, DF, {onApply:() => scheduleReport('dash',loadDash)});
    const timing = $('#dashTimingBasis');
    host.insertBefore(timing, host.querySelector('.grow'));
    timing.hidden = false;
  }
  const f = readTimedFilters(DF);
  updateDateOptions(DF, f.date_basis);
  if (initial) {
    if (renderedDash) syncOverviewFilterNote(renderedDash);
    return initial;
  }
  return loadOverview(f);
}

function loadOverview(f) {
  return presentReport('dash', '/api/overview?' + qs(f), d => renderDash(d, f), {}, {oldVisible: Boolean(renderedDash)});
}

function syncOverviewFilterNote(d) {
  if (!DF) return;
  DF._info.hidden = !d.snapshotFiltersSkipped && !d.snapshotTimingOutdated;
  DF._info.textContent = d.snapshotTimingOutdated ? '当前为离线快照，新口径时效待同步' :
    d.snapshotFiltersSkipped ? '实时筛选暂不可用，图表显示全量快照' : '';
}

async function loadOverviewTiming() {
  if (!renderedDash || VIEW !== 'dash') return;
  const report = renderedDash;
  const basis = overviewTimingBasis;
  const [average, rate] = [...$('#dashKpi').querySelectorAll('.val')].slice(-2);
  const errorText = $('#dashTimingError');
  const current = () => VIEW === 'dash' && renderedDash === report && overviewTimingBasis === basis;
  const render = data => {
    if (!current()) return;
    average.innerHTML = data.transitDays == null ? '—' : `${fmt1(data.transitDays)} <small>天</small>`;
    rate.textContent = measure(deliveryRate(report.kpi, 6), '%');
    rate.title = '按签出日期起算';
    overviewMonthly = data.monthly || report.monthly.map(row => ({...row, d: null}));
    drawCountryTiming(data.countryTiming || report.countryTiming?.map(row =>
      ({...row, days: null, p90: null, p95: null, samples: null})), overviewTimingFilters);
    void loadOverviewCharts();
  };
  errorText.hidden = true;
  pendingRequests.delete('overviewTiming');
  if (basis === 'shipped') return render({...report.kpi, monthly: report.monthly, countryTiming: report.countryTiming});
  try {
    if (report.snapshotFiltersSkipped) throw new Error();
    const path = reportPath('/api/overview/timing?' + qs({...overviewTimingFilters, basis}));
    const saved = reportRecord(path);
    render(saved?.data || {});
    await presentReport('overviewTiming', path, render);
  } catch {
    if (!current()) return;
    render({});
    errorText.textContent = '当前筛选的时效暂时无法加载。';
    errorText.hidden = false;
  }
}

function renderDash(d, f) {
  if (VIEW !== 'dash') return;
  syncOverviewFilterNote(d);
  if (renderedDash === d) {
    void loadOverviewTiming();
    return;
  }
  overviewTimingFilters = f;
  const dateBasis = d.dateBasis || (d.snapshotAt ? 'created' : f.date_basis);
  setTopMeta(d.asof);

  const k = d.kpi;
  const defs = [
    ['履约总数', k.totalOrders == null ? '—' : fmt(k.totalOrders), '', 'box', 'blue'],
    ['总件数', fmt(k.items), '', 'layers', 'blue'],
    ['妥投覆盖率', measure(k.signRate, '%'), '', 'check', 'green'],
    ['仓内处理', k.inboundHours == null ? '—' : `${fmt1(k.inboundHours)} <small>小时</small>`, '', 'warehouse', 'violet'],
    ['平均时效', '—', '', 'truck', 'cyan'],
    ['6 天内妥投率', '—', '', 'clock', 'green'],
  ];
  $('#dashKpi').innerHTML = defs.map(row => metricCard(...row)).join('');

  drawOverviewMixes(d);

  if (trend.globalBasis !== dateBasis) {
    trend.globalBasis = trend.basis = dateBasis;
    document.querySelectorAll('#dailyBasis button').forEach(button =>
      setSwitchChoice(button, button.dataset.dateBasis === dateBasis));
  }
  trend.created = d.daily;
  trend.shipped = d.dailyShipped;
  trend.paid = d.dailyPaid;
  trend.filters = f;

  drawRank('cCarrier', d.byCarrier, 10, k.orders,
    ME.preview ? null : value => openTracking({ ...f, cr: value }));
  drawRank('cLastMile', d.byLastMile.map(r => ({ ...r, k: r.k || '未填写 C 端渠道', filter: r.k || '__empty__' })), 10, k.orders,
    ME.preview ? null : value => openTracking({ ...f, lastmile: value }));
  drawRank('cTrackingStatus', d.byTrackingStatus, 10, k.orders,
    ME.preview ? null : value => filterByTrackStatus(value, f));
  renderPlatformDistribution(d, f);
  drawRank('cWarehouse', d.byWarehouse, 10, k.orders,
    ME.preview ? null : value => openTracking({ ...f, wh: value }));
  drawRank('cCountry', d.byCountry, 15, k.orders);
  drawRank('cCurrentChannel', d.byCurrentChannel || [], 10, k.orders,
    ME.preview ? null : value => openTracking({ ...f, channel: value }));
  drawRank('cChannelGroup', (d.byChannelGroup || []).map(row => ({...row, filter: row.group || false})),
    Number.POSITIVE_INFINITY, k.orders, ME.preview ? null : group => openTracking({...f, channel_group: group}));
  drawDispatchStatus(d.byStatus);
  renderedDash = d;
  void loadOverviewTiming();
}

function renderPlatformDistribution(report, filters) {
  const rows = (report.byPlatform || []).map(row => ({...row,
    k: row.k ? platformName(row.k) : '未填写平台', filter: row.k || false}));
  drawRank('cPlatform', rows, Infinity, report.kpi.orders, ME.preview ? null : value => openTracking({...filters, pf: value}));
}

function drawCountryTiming(rows, filters) {
  const host = $('#countryTiming');
  const sort = $('#countryTimingSort');
  sort.hidden = !rows?.length;
  if (!rows?.length) {
    host.innerHTML = `<p class="rank-empty tip">${rows ? '当前筛选无目的国家数据' : '当前快照暂无各国时效数据'}</p>`;
    return;
  }
  const metric = sort.value;
  const data = metric === 'orders' ? rows :
    [...rows].sort((left, right) => (right[metric] ?? -1) - (left[metric] ?? -1));
  const max = Math.max(1, ...rows.map(row => row.days || 0));
  const days = value => value == null ? '—' : `${value.toFixed(2)} 天`;
  host.innerHTML = `<div class="tblwrap country-timing-table"><table class="tbl">
    <thead><tr><th scope="col">目的国家</th><th scope="col">平均时效</th><th scope="col" title="约 90% 的有效样本在此时长内妥投">P90 时效</th><th scope="col" title="约 95% 的有效样本在此时长内妥投">P95 时效</th><th scope="col">有效时效样本</th><th scope="col">履约单量</th></tr></thead>
    <tbody>${data.map((row, index) => {
      const name = esc(row.name || row.code);
      return `<tr><td>${ME.preview ? `<b>${name}</b>` :
        `<button type="button" class="order-link" data-country-timing="${index}">${name}</button>`}</td>
        <td><span class="timing-value"><span class="rank-track" aria-hidden="true">
          <span style="width:${(row.days || 0) * 100 / max}%"></span></span>
          <strong>${days(row.days)}</strong></span></td>
        <td><strong>${days(row.p90)}</strong></td><td><strong>${days(row.p95)}</strong></td>
        <td>${fmt(row.samples)}</td><td>${fmt(row.orders)}</td></tr>`;
    }).join('')}</tbody></table></div>`;
  host.onclick = event => {
    const button = event.target.closest('[data-country-timing]');
    if (button) openCountryRegion(data[Number(button.dataset.countryTiming)].code, filters);
  };
  sort.onchange = () => drawCountryTiming(rows, filters);
}

async function loadOverviewCharts() {
  const monthly = overviewMonthly;
  if (!monthly || paintedOverview === monthly) return;
  const status = $('#overviewChartStatus');
  try {
    await loadChartLibrary();
  } catch {
    if (VIEW !== 'dash' || overviewMonthly !== monthly) return;
    const retry = el('button', 'btn ghost sm', '重试图表');
    retry.type = 'button';
    retry.onclick = () => loadOverviewCharts();
    status.replaceChildren('趋势图暂时无法加载。 ', retry);
    status.hidden = false;
    return;
  }
  if (VIEW !== 'dash' || overviewMonthly !== monthly || paintedOverview === monthly) return;
  status.hidden = true;
  $('#cMonthly').style.minWidth = `${monthly.length * 65 + 100}px`;
  const chart = initChart('cMonthly');
  chart.resize();
  const lineLabelDistance = 22;
  chart.setOption({
    animation: chartMotion, animationDuration: 230, animationDurationUpdate: 140, animationEasing: 'quarticOut',
    grid: { left: 6, right: 10, top: 52, bottom: 6, containLabel: true },
    tooltip: { ...chartTip, trigger: 'axis', valueFormatter: fmt },
    legend: { right: 4, top: 0, itemWidth: 14, itemHeight: 8, textStyle: { fontSize: 11, color: chartTheme.text } },
    xAxis: { type: 'category', data: monthly.map(r => r.m), axisTick: { show: false },
      axisLine: { lineStyle: { color: chartTheme.grid } }, axisLabel: { color: chartTheme.muted, hideOverlap: true } },
    yAxis: [{ type: 'value', splitLine: { lineStyle: { color: chartTheme.grid } },
      axisLabel: { color: chartTheme.muted, formatter: compactCount } },
    { type: 'value', min: 0, splitLine: { show: false },
      axisLabel: { color: chartTheme.muted, formatter: '{value} 天' } }],
    series: [
      { name: '单量', type: 'bar', barMaxWidth: 48, data: monthly.map(r => r.n),
        itemStyle: { color: chartTheme.volume, borderRadius: [3, 3, 0, 0] },
        label: { show: true, position: 'inside', color: chartTheme.ink, fontSize: 11, fontWeight: 600,
          formatter: point => fmt(point.value) },
        labelLayout: ({ dataIndex, rect, labelRect }) => {
          const padding = labelRect.height / 2 + 5;
          const days = monthly[dataIndex].d;
          const lineY = days == null ? NaN : chart.convertToPixel({ yAxisIndex: 1 }, days);
          let y = rect.height >= padding * 2 ? rect.y + Math.max(padding, rect.height * 0.42) : rect.y - padding;
          if (Number.isFinite(lineY) && y > lineY - lineLabelDistance - padding - 12 && y < lineY + padding) {
            y = lineY + padding <= rect.y + rect.height - padding
              ? lineY + padding : lineY - lineLabelDistance - padding - 12;
          }
          return { x: rect.x + rect.width / 2, y, align: 'center', verticalAlign: 'middle', hideOverlap: true };
        },
        tooltip: { valueFormatter: value => `${fmt(value)} 单` } },
      { name: '平均时效', type: 'line', smooth: 0.35, yAxisIndex: 1, symbolSize: 6, data: monthly.map(r => r.d),
        itemStyle: { color: chartTheme.ink }, lineStyle: { width: 1.5 },
        label: { show: true, position: 'top', distance: lineLabelDistance, fontSize: 11, color: chartTheme.ink,
          formatter: point => measure(point.value, ' 天') },
        labelLayout: { hideOverlap: true },
        tooltip: { valueFormatter: value => measure(value, ' 天') } },
    ],
  });
  drawDailyVolume();
  paintedOverview = monthly;
}

function drawOverviewMixes(data) {
  const shipping = data.warehouseShipping;
  const orders = data.orderSplit;
  if (shipping) {
    drawMix('warehouseShippingMix', shipping.overseas, shipping.total,
      `已出库合计 ${fmt(shipping.total)} 单`,
      [
        ['海外仓', shipping.overseas, 'primary'], ['国内仓', shipping.domestic, 'secondary'],
        ...(shipping.unknown ? [['仓库未归类', shipping.unknown, 'unknown']] : []),
      ], shipping.total, { donut: true });
  } else {
    $('#warehouseShippingMix').textContent = '等待快照同步';
  }
  if (orders) {
    drawMix('orderSplitMix', orders.split, orders.total,
      `${fmt(orders.split)} / ${fmt(orders.total)} 个订单拆单`,
      [
        ['同仓拆单', orders.same, 'teal'], ['异仓拆单', orders.cross, 'primary'],
        ...(orders.unknown ? [['仓库待确认', orders.unknown, 'unknown']] : []),
      ], orders.split);
  } else {
    $('#orderSplitMix').textContent = '等待快照同步';
  }
}

function drawMix(id, numerator, denominator, summary, rows, groupTotal, {donut = false} = {}) {
  const percentage = (n, total) => measure(total ? 100 * n / total : null, '%');
  const segments = rows.filter(([, n]) => n > 0);
  const rate = percentage(numerator, denominator);
  const list = `<ul class="mix-list">${rows.map(([name, n, tone]) => `<li>
      <span class="mix-key mix-${tone}" aria-hidden="true"></span><span>${esc(name)}</span><strong>${fmt(n)} 单</strong>
      <span class="mix-percentage">${percentage(n, groupTotal)}</span></li>`).join('')}</ul>`;
  if (donut) {
    let start = 0;
    const arcs = groupTotal ? segments.map(([, n, tone]) => {
      const length = 100 * n / groupTotal;
      const offset = -start;
      start += length;
      return `<circle class="mix-ring-${tone}" cx="50" cy="50" r="44" pathLength="100"
        stroke-dasharray="${length} 100" stroke-dashoffset="${offset}"/>`;
    }).join('') : '';
    $(`#${id}`).innerHTML = `<div class="mix-donut-layout">
      <div class="mix-donut" role="img" aria-label="海外仓发货占比 ${rate}">
        <svg class="mix-ring" viewBox="0 0 100 100" fill="none" stroke-width="8" aria-hidden="true">
          <g transform="rotate(-90 50 50)"><circle class="mix-ring-track" cx="50" cy="50" r="44"/>${arcs}</g>
        </svg><strong>${rate}</strong></div>
      <div class="mix-details">${list}<p class="tip mix-note">${esc(summary)}</p></div>
    </div>`;
    return;
  }
  const bar = segments.map(([name, n, tone]) =>
    `<span class="mix-${tone}" style="flex:${n} 0 0" title="${esc(name)} ${percentage(n, groupTotal)}"></span>`).join('');
  $(`#${id}`).innerHTML = `
    <div class="mix-summary"><strong>${rate}</strong><span class="tip">${esc(summary)}</span></div>
    <div class="mix-track" aria-hidden="true">${bar}</div>
    ${list}`;
}

function drawDispatchStatus(rows) {
  drawRank('cStatus', rows, rows.length, rows.reduce((total, row) => total + row.n, 0));
  const toggle = $('#statusMore');
  const rest = [...document.querySelectorAll('#cStatus li')].filter((_, i) => i >= 5 && !['已取消', '仓库异常'].includes(rows[i].k));
  toggle.hidden = !rest.length;
  const show = expanded => {
    rest.forEach(row => { row.hidden = !expanded; });
    toggle.setAttribute('aria-expanded', String(expanded));
    toggle.textContent = expanded ? '收起状态' : `展开其余 ${rest.length} 项`;
  };
  show(toggle.getAttribute('aria-expanded') === 'true');
  toggle.onclick = () => show(toggle.getAttribute('aria-expanded') !== 'true');
}

function drawDailyVolume() {
  if (!renderedDash || !window.echarts) return;
  const clock = day => Date.parse(day + 'T00:00:00Z');
  const dayMs = 86_400_000;
  const series = trend[trend.basis] || [];
  const label = dateBasisLabel[trend.basis];
  const last = series.at(-1);
  const latest = last ? clock(last.day) : 0;
  const days = trend.span ? series.filter(row => clock(row.day) >= latest - (trend.span - 1) * dayMs) : series;
  $('#cDaily').hidden = !days.length;
  $('#dailyRange').textContent = days.length ?
    `${days[0].day} 至 ${days.at(-1).day} · 按${label}统计（北京时间）` :
    !trend[trend.basis] ? `当前快照暂无${label}日单量` : '当前筛选无履约单';
  if (!days.length) {
    $('#dailyFocus').textContent = '';
    return;
  }
  const chart = initChart('cDaily');
  resizeVisibleCharts();
  const peak = days.reduce((max, row) => !max || row.n > max.n ? row : max, null);
  const mean = days.reduce((sum, row) => sum + row.n, 0) / days.length;
  $('#dailyFocus').innerHTML = `有单日均 <b>${fmt(mean)}</b> 单 · 峰值 <b>${fmt(peak.n)}</b> 单`;
  const values = days.map(row => [clock(row.day), row.n]);
  const {accent, volume, volumeHover} = chartTheme;
  chart.setOption({
    useUTC: true, animation: chartMotion, animationDuration: 230, animationDurationUpdate: 140,
    animationEasing: 'quarticOut',
    grid: { top: 20, right: 18, bottom: 3, left: 6, containLabel: true },
    tooltip: { ...chartTip, trigger: 'axis', formatter: points => {
      const point = points.find(row => row.seriesIndex === 0);
      return point ? `${new Date(point.value[0]).toISOString().slice(0, 10)}<br><b>${fmt(point.value[1])}</b> 单` : '';
    } },
    xAxis: { type: 'time', splitNumber: 6, axisLine: { lineStyle: { color: chartTheme.grid } },
      axisTick: { show: false }, splitLine: { show: false },
      axisLabel: { color: chartTheme.muted, formatter: '{MM}/{dd}', hideOverlap: true },
      min: days.length === 1 ? latest - dayMs / 2 : null,
      max: days.length === 1 ? latest + dayMs / 2 : null },
    yAxis: { type: 'value', min: 0, max: value => Math.max(1, Math.ceil(value.max * 1.10)),
      splitNumber: 4, splitLine: { lineStyle: { color: chartTheme.grid } },
      axisLabel: { color: chartTheme.muted, formatter: compactCount } },
    series: [
      { type: 'bar', name: '日单量', data: values, barWidth: days.length > 90 ? 2 : '62%', barMaxWidth: 28,
        itemStyle: { borderRadius: [3, 3, 0, 0],
          color: point => point.value[0] === clock(peak.day) ? accent : volume },
        emphasis: { itemStyle: { color: volumeHover } },
        markPoint: {
          symbol: 'circle', symbolSize: 8, silent: true,
          itemStyle: { color: chartTheme.ink, borderColor: chartTheme.paper, borderWidth: 1.5 },
          label: { show: true, position: 'top', color: chartTheme.ink, fontWeight: 700,
            formatter: () => fmt(peak.n) },
          data: [{ coord: [clock(peak.day), peak.n] }],
        } },
    ],
  });
  const pointer = chart.getZr();
  pointer.off('click');
  if (ME.preview) return;
  pointer.on('click', event => {
    const point = [event.offsetX, event.offsetY];
    if (!chart.containPixel('grid', point)) return;
    const date = chart.convertFromPixel({ xAxisIndex: 0 }, point[0]);
    const row = days.find(day => Math.abs(clock(day.day) - date) <= dayMs / 2);
    if (row) {
      const {start, end} = trend.filters;
      openTracking({ ...trend.filters, date_basis: trend.basis,
        start: start?.startsWith(row.day) ? start : row.day,
        end: end?.startsWith(row.day) ? end : row.day });
    }
  });
}

function drawRank(id, rows, limit, total, onClick) {
  const host = document.getElementById(id);
  const data = rows.slice(0, limit);
  if (!data.length) {
    host.innerHTML = '<p class="rank-empty tip">当前筛选无数据</p>';
    return;
  }
  host.innerHTML = `<ol class="rank-list">${data.map((row, index) => {
    const name = esc(row.k || '未填写');
    const share = total ? 100 * row.n / total : 0;
    const percent = share > 0 && share < 0.1 ? '&lt;0.1%' : `${fmt1(share)}%`;
    const content = `<span class="rank-name" title="${name}">${name}</span><span class="rank-track" aria-hidden="true">
      <span style="width:${share}%"></span></span><strong class="rank-value">${fmt(row.n)}</strong>
      <span class="rank-share">${percent}</span>`;
    return onClick && row.k && row.filter !== false ?
      `<li><button type="button" class="rank-row" data-rank="${index}">${content}</button></li>` :
      `<li class="rank-row">${content}</li>`;
  }).join('')}</ol>`;
  if (onClick) host.querySelectorAll('button[data-rank]').forEach(button => {
    const row = data[Number(button.dataset.rank)];
    button.onclick = () => onClick(row.filter || row.k);
  });
}

/* ================= 轨迹监控 ================= */
let TF = null;
let AF = null;
const alertFiltersByMode = {};
let trackRows = [];
let trackExportQuery = '';
let alertsExportQuery = '';
let trackPage = 1;
let trackPageSize = 40;
const fulfillmentPageSizes = [20, 40, 100, 200];
let renderedTrack = null;
let alertRows = [];
let alertPage = 1;
const alertPageSize = {alerts: 40, archive: 40};
const trackingGroups = () => [...new Map((META?.trackStatuses || []).map(row => [row.status, row.label]))]
  .map(([v, t]) => ({ v, t }));
const ruleOptions = () => META.ruleOptions || META.rules.map(row => ({ v: row.rule, t: row.rule_cn }));
const blankRow = (cols, message) => `<tr><td colspan="${cols}" class="empty">${message}</td></tr>`;
const orderButton = (no, tracking) => `<button type="button" class="order-link mono" data-order="${esc(no)}" aria-haspopup="dialog" aria-controls="drawer">${esc(no)}</button>
  <small class="cell-sub mono">${esc(tracking || '—')}</small>`;
const trackStyles = {
  Delivered: ['green', 'check'], InTransit: ['cyan', 'truck'], OutForDelivery: ['blue', 'pin'],
  AvailableForPickup: ['cyan', 'box'], DeliveryFailure: ['danger', 'alert'], Exception: ['warn', 'alert'],
  Expired: ['danger', 'clock'], InfoReceived: ['violet', 'scan'], NotFound: ['blue', 'scan'],
};
const statusPill = (label, [tone, name]) =>
  `<span class="status-pill tone-${tone}">${icon(name)}${esc(label)}</span>`;
const trackBadge = (status, label, sub, missing, fallback = '其他履约单 · 无本地结果') => status
  ? `${statusPill(label || status, Object.hasOwn(trackStyles, status) ? trackStyles[status] : ['blue', 'route'])}
     ${sub ? `<small class="cell-sub mono">${esc(sub === 'PostNet_StationDelivered' ? '官方待自提' : sub === 'PostNet_ReceiptDelivered' ? '以签收记录为准' : sub)}</small>` : ''}`
  : `<span class="badge gray" title="${esc(missing ? 'API 账号登记未匹配' : fallback)}">${missing ? '未匹配' :
    fallback === '其他履约单 · 无本地结果' ? '暂无轨迹' : esc(fallback)}</span>`;
const coverageOptions = [
  ['unshipped', '已创建 · 未出库'],
  ['detailed', '有逐条承运商事件'],
  ['tracked', '有 17TRACK 查询记录'],
  ['unmatched', 'API 账号登记未匹配'],
  ['queried_empty', '已查询 · 未返回轨迹'],
  ['signed_unstored', 'WMS 已签收 · 待核实'],
  ['signed_time_invalid', 'WMS 签收时间异常'],
  ['carrier_conflict', '承运商待核对'],
  ['shipped_unstored', '已出库 · 待同步轨迹'],
  ['other_unstored', '其他履约单 · 无本地结果'],
];

function setTrackMode(mode) {
  if (ME?.preview) mode = 'tracking';
  if (trackMode !== mode && mode !== 'tracking') {
    $('#alertBody').replaceChildren();
    $('#alertChips').replaceChildren();
    $('#alertPager').replaceChildren();
    alertRows = [];
    alertsExportQuery = '';
  }
  trackMode = mode;
  if (mode !== 'tracking') AF = alertFiltersByMode[mode] || null;
  $('#trackingPane').hidden = mode !== 'tracking';
  $('#alertsPane').hidden = !['alerts','archive'].includes(mode);
  $('#specialTrackingPane').hidden = mode !== 'special-tracking';
  const archived = mode === 'archive';
  $('#alertFilters').hidden = archived;
  $('#archiveFilters').hidden = !archived;
  $('#alertListTitle').textContent = archived ? '归档列表' : '预警处理清单';
  $('#alertListNote').textContent = archived ? '含出库超过 5 个月的系统自动归档 · 按归档时间从近到远' :
    '同一履约单只计一次，可能同时命中多条预警。';
  $('#alertBatch').hidden = $('#alertSelectColumn').hidden = archived || !ME?.can_edit;
  $('#alertHandlerColumn').hidden = !archived;
  document.querySelectorAll('#trackTabs button').forEach(btn =>
    btn.setAttribute('aria-pressed', String(btn.dataset.mode === mode)));
}

function updateSubstates(filters) {
  const current = filters.sub.value;
  const entries = META.trackStatuses.filter(row => !filters.tstat.value || filters.tstat.value === row.status);
  filters.sub.replaceChildren(new Option('子状态：全部', ''),
    ...entries.map(row => new Option(` ${row.sub_label || row.sub} · ${row.sub}`, row.sub)));
  if (entries.some(row => row.sub === current)) filters.sub.value = current;
}

const trackingLookup = () => ({type: 'text', label: '履约单号 / 运单号 / 订单号 / 平台订单号',
  placeholder: '履约单 / 运单 / 订单 / 平台单',
  key: 'q', w: 275, submit: true, auto: !ME.preview});

function monitoringFilterDefs(alerts = false) {
  const common = commonDateFilters();
  if (!alerts) common.find(def => def.key === 'date_basis').defaultValue = TRACK_DATE_BASIS;
  if (alerts) {
    const channels = META.alertChannels || [];
    Object.assign(common.find(def => def.key === 'channel'), {
      label: '当前物流渠道', options: channels, total: channels.reduce((sum, channel) => sum + channel.n, 0),
    });
  }
  return [
    trackingLookup(),
    ...common,
    { type: 'select', label: '轨迹状态', key: 'tstat', options: trackingGroups() },
    { type: 'select', label: '子状态', key: 'sub' },
  ];
}

let trackFilterTimer;
function prepareTrack() {
  if (TF) return;
  if (ME.preview) {
    TF = makeFilters($('#trackFilters'), [trackingLookup()], () => run(loadTrack));
    TF._info.setAttribute('role', 'status');
    return;
  }
  TF = makeFilters($('#trackFilters'), [
    ...monitoringFilterDefs(),
    { type: 'select', label: '主预警', key: 'rule', options: ruleOptions() },
    { type: 'select', label: '处理结果', key: 'resolved_only', options: [{v: 'true', t: '已标记解决'}] },
    { type: 'select', label: '履约状态', key: 'fulfillment', defaultLabel: '履约状态：全部',
      options: [{v:'active', t:'有效单'}, {v:'dispatched', t:'已出库有效单'},
        {v:'channel_coverage', t:'渠道时效覆盖单'}, {v:'warehouse_exception', t:'仓库异常'}, {v:'canceled', t:'已取消'}] },
    { type: 'select', label: '轨迹覆盖', key: 'coverage',
      options: coverageOptions.map(([v, t]) => ({ v, t })) },
    { type: 'select', label: '排序', key: 'sort', defaultLabel: '排序：按筛选时间倒序', options: ['创建时间', '签出时间', '停滞天数', '逐条事件数'] },
  ], (_, action) => {
    updateDateOptions(TF, TF.date_basis.value);
    updateSubstates(TF);
    clearTimeout(trackFilterTimer);
    if (action === 'search') run(() => loadTrack(1, true));
    else trackFilterTimer = setTimeout(() => {
      if (VIEW === 'track' && trackMode === 'tracking') run(() => loadTrack(1));
    }, 250);
  });
  updateDateOptions(TF, TF.date_basis.value);
  updateSubstates(TF);
  attachFilterPresets('tracking', '运单轨迹', $('#trackFilters'), TF, {onApply:() => {
    clearTimeout(trackFilterTimer);
    run(loadTrack);
  }});
  TF._info.setAttribute('role', 'status');
}

function openTracking(values = {}) {
  if (!allowedView('track')) return toast('当前账号未开通轨迹监控');
  if (!ME.preview && !META) return run(async () => { await loadMeta(); openTracking(values); });
  prepareTrack();
  if (!ME.preview) {
    TF.date_basis.value = values.date_basis || TRACK_DATE_BASIS;
    updateDateOptions(TF, TF.date_basis.value);
  }
  Object.entries(TF).forEach(([key, control]) => {
    if (key !== '_info' && key !== 'date_basis') control.value = values[key] || '';
  });
  TF.syncDatePreset();
  if (!ME.preview) updateSubstates(TF);
  syncFilterPreset(TF);
  setTrackMode('tracking');
  showView('track');
}

function trackStatusChoice(label) {
  const state = trackingGroups().find(row => row.t === label);
  if (state) return {key:'tstat', value:state.v};
  const coverage = coverageOptions.find(([, name]) => name === label);
  return coverage && {key:'coverage', value:coverage[0]};
}

function filterByTrackStatus(label, scope = {}) {
  if (!META) return run(async () => { await loadMeta(); filterByTrackStatus(label, scope); });
  const choice = trackStatusChoice(label);
  if (choice) openTracking({ ...scope, [choice.key]:choice.value });
}

function toggleTrackStatus(label) {
  const choice = trackStatusChoice(label);
  if (!choice || !TF?.[choice.key]) return;
  const control = TF[choice.key];
  control.value = control.value === choice.value ? '' : choice.value;
  if (choice.key === 'tstat') {
    TF.sub.value = '';
    updateSubstates(TF);
  }
  syncFilterPreset(TF);
  clearTimeout(trackFilterTimer);
  run(() => loadTrack(1));
}

let lastTrackingQuery = '';
let trackSummaryPath = '';
let trackSummaryUntil = 0;
let trackSummaryGeneration = -1;

async function loadTrackFilters() {
  if (TF) return;
  const host = $('#trackFilters');
  if (!ME.preview && !META) {
    host.textContent = '正在载入筛选项…';
    try {
      await loadMeta();
    } catch {
      const retry = el('button', 'btn ghost sm', '重试加载筛选项');
      retry.type = 'button';
      retry.onclick = () => run(loadTrackFilters);
      host.replaceChildren(retry);
      return;
    }
  }
  prepareTrack();
  $('#trackBody').querySelectorAll('[data-platform]').forEach(node => {
    node.textContent = platformName(node.dataset.platform);
  });
}

function trackRowsOnly(filters) {
  return !filters.tstat && !filters.sub && !filters.rule && !filters.coverage &&
    ['签出时间', '创建时间', '履约单号', '解决时间'].includes(filters.sort);
}

function trackRowsPath(filters, page, size) {
  return '/api/track?' + qs({...filters, part: 'rows'}, page, size);
}

let trackAnalysisRequest;
let trackAnalysisScope;

function renderTrackAnalysis(report) {
  const stats = report.summary;
  const stamp = value => value?.replace('T', ' ').slice(0, 16) || '—';
  const day = value => value.slice(0, 10);
  const range = stats.first_ship ? `${day(stats.first_ship)} 至 ${day(stats.last_ship)} 出库` : '无出库时间';
  const percent = (n, total) => total ? `${fmt1(100 * n / total)}%` : '—';
  const details = {
    scan: row => `${fmt(row.affected)} / ${fmt(row.total)} 单 · ${percent(row.affected, row.total)}` +
      (row.hours == null ? '' : ` · 已有扫描的中位数 ${fmt1(row.hours)} 小时`) +
      (row.missing ? ` · ${fmt(row.missing)} 单仍无实物扫描` : '') + ` · ${fmt(row.open)} 单未确认妥投`,
    stale: row => `${fmt(row.affected)} 单未确认妥投 · 最短断更 ${fmt1(row.hours)} 小时 · 最后扫描 ${stamp(row.first_seen)} 至 ${stamp(row.last_seen).slice(-5)}`,
    station: row => `超 72 小时 ${fmt(row.affected)} / ${fmt(row.total)} 单 · ${percent(row.affected, row.total)}` +
      `（此前 8 天 ${percent(row.baseline_affected, row.baseline_total)}） · 中位数 ${fmt1(row.hours)} 小时`,
    exception: row => `${fmt(row.affected)} 单曾出现 · ${fmt(row.open)} 单未确认妥投`,
  };
  const groups = ['stale', 'scan', 'station', 'exception'].map(key => report.groups.find(group => group.name === key));
  const metrics = [['匹配履约单', stats.total], ['有逐条轨迹', stats.tracked],
    ['轨迹已妥投', stats.confirmed], ['未妥投且断更 ≥72 小时', stats.stale]];
  $('#trackAnalysisStatus').textContent = report.aiAvailable ? '' : '当前显示本机统计。智能中枢 AI 解读暂不可用。';
  $('#trackAnalysisResult').innerHTML = `
    <div class="track-analysis-metrics">${metrics.map(([label, value]) =>
      `<div><span>${esc(label)}</span><strong>${fmt(value)}</strong></div>`).join('')}</div>
    <p class="tip track-analysis-window">${esc(range)} · 最近轨迹同步 ${esc(stamp(stats.checked))} · 分析于 ${esc(stamp(report.asOf))}（北京时间）</p>
    ${stats.tracked ? groups.map(group => `
      <section class="track-analysis-group"><h3>${esc(group.label)}</h3>
        ${group.rows.length ? group.rows.map(row => {
          const period = group.name === 'scan' ? stamp(row.first_shipped) +
            (stamp(row.first_shipped) === stamp(row.last_shipped) ? '' : ` 至 ${stamp(row.last_shipped).slice(-5)}`) : day(row.period);
          const origin = group.name === 'scan' || group.name === 'station' ? '出库' : '轨迹';
          const parts = [`${period} ${origin}`, row.carrier_name, row.warehouse, row.channel, row.place, row.stage, row.issue];
          return `<div class="track-analysis-row">
            <strong>${esc(parts.filter(Boolean).join(' · '))}</strong>
            <span>${esc(details[group.name](row))}</span>
            <div class="track-analysis-examples" aria-label="样单">${row.examples.map(no =>
              `<button type="button" class="order-link mono" data-track-analysis-order="${esc(no)}">${esc(no)}</button>`).join('')}</div>
          </div>`;
        }).join('') : '<p class="tip">当前筛选下未发现达到批次判定条件的记录。</p>'}
      </section>`).join('') : '<p class="tip">筛选范围内没有可分析的逐条轨迹。</p>'}
    ${stats.tracked ? '<p class="tip track-analysis-window">首条实物扫描排除面单创建和待接收通知。各类异常可能重叠。</p>' : ''}`;
  $('#interpretTrackAnalysis').hidden = !report.aiAvailable || !stats.tracked;
}

async function analyzeTrack({interpret = false} = {}) {
  trackAnalysisRequest?.abort();
  const controller = new AbortController();
  trackAnalysisRequest = controller;
  const status = $('#trackAnalysisStatus');
  const reading = $('#trackAnalysisReading');
  const text = $('#trackAnalysisText');
  const refresh = $('#refreshTrackAnalysis');
  const ai = $('#interpretTrackAnalysis');
  refresh.disabled = ai.disabled = true;
  if (interpret) {
    reading.hidden = false;
    text.textContent = '正在生成 AI 解读…';
    reading.scrollIntoView({block: 'nearest'});
  } else {
    reading.hidden = ai.hidden = true;
    $('#trackAnalysisResult').replaceChildren();
    status.textContent = '正在汇总当前筛选范围的轨迹…';
  }
  try {
    const report = await api('/api/track-analysis' + (interpret ? '?interpret=true' : ''), {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(trackAnalysisScope), signal: controller.signal,
    });
    if (trackAnalysisRequest !== controller) return;
    renderTrackAnalysis(report);
    if (interpret) text.textContent = report.interpretation || '当前范围没有可解读的轨迹。';
  } catch (error) {
    if (controller.signal.aborted) return;
    (interpret ? text : status).textContent = error.message;
  } finally {
    if (trackAnalysisRequest === controller) refresh.disabled = ai.disabled = false;
  }
}

function openTrackAnalysis() {
  const {sort, ...selection} = readTimedFilters(TF || {});
  trackAnalysisScope = Object.fromEntries(new URLSearchParams(qs(selection)));
  const scopeItems = [
    ...(selection.pf || []).map(platformName),
    ...(selection.lastmile || []),
    ...(selection.month || []),
    ...(selection.week || []),
    [selection.start, selection.end].filter(Boolean).join(' 至 '),
  ].filter(Boolean);
  $('#trackAnalysisScope').textContent = ['按当前日期或单号筛选 · 最多 10,000 笔', ...scopeItems].join(' · ');
  $('#trackAnalysisDialog').showModal();
  run(analyzeTrack);
}

async function loadTrackSummary(filters, available = null) {
  const {sort, ...scope} = filters;
  const path = '/api/track?' + qs({...scope, part: 'summary'});
  const host = $('#trackChips');
  if (trackSummaryPath !== path) {
    host.replaceChildren();
    trackSummaryUntil = 0;
  }
  trackSummaryPath = path;
  const generation = readGeneration;
  if (!available && trackSummaryGeneration === generation && trackSummaryUntil > performance.now()) return;
  try {
    if (available) pendingRequests.delete('trackSummary');
    const data = available || await latest('trackSummary', path, {signal: AbortSignal.timeout(18_000)});
    if (!data || path !== trackSummaryPath || VIEW !== 'track' || trackMode !== 'tracking') return;
    trackSummaryUntil = performance.now() + 25_000;
    trackSummaryGeneration = generation;
    host.innerHTML = (data.statusSummary || []).slice(0, 7).map(row => {
      const choice = trackStatusChoice(row.状态);
      const active = !!choice && filters[choice.key] === choice.value;
      const title = active ? '取消此筛选，保留其他条件' : '筛选此状态';
      return `<button type="button" class="chipstat" data-track-status="${esc(row.状态)}"
        aria-pressed="${active}" title="${title}">${esc(row.状态)} <b>${fmt(row.n)}</b>${active ? ' <span aria-hidden="true">×</span>' : ''}</button>`;
    }).join('');
  } catch {
    if (path === trackSummaryPath && VIEW === 'track' && trackMode === 'tracking') {
      const retry = el('button', 'btn ghost sm', '重试加载状态统计');
      retry.type = 'button';
      retry.onclick = () => run(() => loadTrackSummary(filters));
      host.replaceChildren(retry);
    }
  }
}

async function loadTrack(page = 1, fromSearch = false, size = trackPageSize) {
  acceptUpdate();
  if (!TF && !ME.preview && defaultFilterPreset('tracking')) {
    await loadTrackFilters();
    if (!TF || VIEW !== 'track' || trackMode !== 'tracking') return;
  } else if (!TF) run(loadTrackFilters);
  const filters = readTimedFilters(TF || {});
  const basis = filters.date_basis || TRACK_DATE_BASIS;
  const defaultSort = filters.resolved_only ? '解决时间' : dateBasisLabel[basis];
  let f = {date_basis:basis, sort:defaultSort, ...filters};
  const query = f.q?.trim();
  const {q, sort, ...scope} = f;
  const status = $('#trackListStatus');
  const retry = $('#retryTrack');
  retry.hidden = true;
  retry.onclick = () => run(() => loadTrack(page, fromSearch, size));
  status.textContent = page > 1 ? `正在加载第 ${page} 页…` : query ? '正在搜索…' : ME.preview ? '' : '正在读取履约单…';
  const pageLabel = $('#trackPager > span');
  if (pageLabel && page > 1) pageLabel.textContent = status.textContent;
  const fetchRows = (filters, number) => latest('track', trackRowsPath(filters, number, size),
    {signal: AbortSignal.timeout(18_000)});
  let d, clearedFilters = false;
  try {
    if (ME.preview && !query) {
      pendingRequests.delete('track');
      d = {rows: [], total: 0, page: 1, size};
    } else {
      d = await fetchRows(f, page);
    }
    if (!d || VIEW !== 'track' || trackMode !== 'tracking') return;
    if (fromSearch && query && !d.total && !scope.channel_group?.length && !scope.resolved_only &&
        Object.keys(scope).some(key => key !== 'date_basis')) {
      const broad = await fetchRows({q, sort:filters.sort || '创建时间', date_basis:TRACK_DATE_BASIS}, 1);
      if (!broad || VIEW !== 'track' || trackMode !== 'tracking') return;
      if (broad.total) {
        for (const key of Object.keys(scope)) TF[key].value = key === 'date_basis' ? TRACK_DATE_BASIS : '';
        TF.range_days.value = '';
        TF.syncDatePreset();
        updateDateOptions(TF, TRACK_DATE_BASIS);
        updateSubstates(TF);
        syncFilterPreset(TF);
        clearedFilters = true;
        f = {q, sort:filters.sort || '创建时间', date_basis:TRACK_DATE_BASIS};
        d = broad;
      }
    }
  } catch (error) {
    if (VIEW === 'track' && trackMode === 'tracking') {
      status.textContent = error.name === 'TimeoutError' ? '列表加载超时' : '列表加载失败';
      if (pageLabel && page > 1) pageLabel.textContent = status.textContent;
      retry.hidden = false;
    }
    return;
  }
  const lastPage = Math.max(1, Math.ceil(d.total / d.size));
  if (d.page > lastPage) {
    return loadTrack(lastPage, false, d.size);
  }
  trackRows = d.rows;
  trackExportQuery = d.rows.length && !d.snapshotAt ? trackRowsPath(f, d.page, d.size).split('?')[1] : '';
  trackPage = d.page;
  trackPageSize = d.size;
  lastTrackingQuery = query || '';
  status.textContent = ME.preview && !query ? '' :
    `${d.snapshotFiltersSkipped ? '离线快照暂不可应用当前筛选 · ' :
      clearedFilters ? '已切换至全部履约单搜索 · ' : ''}共 ${fmt(d.total)} 单`;
  if (!ME.preview) run(() => loadTrackSummary(f, !d.total ? d : null));
  pager($('#trackPager'), d.total, d.page, d.size, p => run(() => loadTrack(p)), {
    sizes:fulfillmentPageSizes, changeSize:n => run(() => loadTrack(1, false, n)),
  });
  if (renderedTrack === d) return;
  renderedTrack = d;

  $('#trackBody').innerHTML = d.rows.length ? d.rows.map(r => {
    const flag = r.状态 === '已取消' ? 'canceled' : r.状态 === '仓库异常' ? 'warehouse-exception' : '';
    const badge = flag ? `<span class="badge ${flag}-label">${esc(r.状态)}</span>` : '';
    return `<tr${flag ? ` class="order-${flag}"` : ''}><td>${orderButton(r.履约单号, r.快递单号)}${badge}</td>
      <td>${esc(r.当前渠道 || '—')}<small class="cell-sub">${esc(r.物流商 || '—')} / ${esc(r.C端承运商 || '—')}</small></td>
      <td>${esc(r.仓库 || '—')}<small class="cell-sub">${esc(r.目的国中文 || '—')} · <span data-platform="${esc(r.平台 || '')}">${esc(r.平台名称 || platformName(r.平台))}</span></small></td>
      <td>${trackBadge(r.轨迹状态, r.轨迹状态中文, r.轨迹子状态, r.未注册 && !r.状态标签,
        r.状态标签 || (
        r.回补状态 === 'empty' ? '已查询 · 未返回轨迹' :
        r.已签收 ? 'WMS 已签收 · 待核实' :
        r.签出时间 && r.签出时间 !== 'NaT' ? '已出库 · 待同步轨迹' : undefined))}</td>
      ${ME.preview ? '' : `<td>${trackingAlerts(r)}</td>`}
      <td class="mono order-clocks">${ME.preview ? '' : `<small class="cell-sub">下单 ${dt(r.支付时间)}</small><small class="cell-sub">创建 ${dt(r.创建时间)}</small>`}${r.签出时间 && r.签出时间 !== 'NaT' ? '出库 ' + dt(r.签出时间) : r.状态 === '已取消' ? '出库 —' : '未出库'}</td>
      <td>${durationText(r.运输分钟)}</td>
      <td><span class="cell-truncate" title="${esc(r.最新描述 || '')}">${esc(r.最新描述 || '—')}</span>
        <small class="cell-sub mono">${r.最新事件当地时间 || r.最新事件时间 ? esc(trackTime(r.最新事件当地时间, r.最新事件时间)) : '—'}${r.逐条事件数 ? ` · ${fmt(r.逐条事件数)} 条事件` : ''}</small></td></tr>`;
  }).join('') :
    blankRow(ME.preview ? 7 : 8, ME.preview && !query ? '输入完整单号查询物流轨迹' :
      f.fulfillment === 'warehouse_exception' && basis === 'shipped' && (f.start || f.end || f.month || f.week)
        ? '未匹配到仓库异常单。未出库的单没有出库时间，请按创建时间筛选。' :
      f.resolved_only && !d.snapshotFiltersSkipped ? '没有符合条件的已标记解决履约单' : '没有匹配的履约单');
  $('#trackBody').closest('.tblwrap').scrollTop = 0;
  if (d.rows.length && (query ? d.total === 1 : d.page === 1)) {
    const selection = pendingRequests.get('track');
    const generation = readGeneration;
    setTimeout(() => {
      if (VIEW === 'track' && trackMode === 'tracking' && selection === pendingRequests.get('track') &&
          generation === readGeneration && !drawerOrder) {
        preloadOrder(d.rows[0].履约单号, 'low');
      }
    }, query ? 0 : 250);
  }
  if (!ME.preview && !query && trackRowsOnly(f) && d.page * d.size < d.total) {
    const selection = pendingRequests.get('track');
    const generation = readGeneration;
    const next = trackRowsPath(f, d.page + 1, d.size);
    setTimeout(() => {
      if (VIEW === 'track' && trackMode === 'tracking' && !document.hidden &&
          selection === pendingRequests.get('track') && generation === readGeneration) {
        readPage(next, {signal: AbortSignal.timeout(18_000), priority: 'low'}).catch(() => {});
      }
    }, 100);
  }
}

function prepareAlerts() {
  AF = alertFiltersByMode[trackMode] || null;
  if (AF) return;
  const archived = trackMode === 'archive';
  const host = $(archived ? '#archiveFilters' : '#alertFilters');
  const refs = makeFilters(host, [
    ...monitoringFilterDefs(true),
    { type: 'select', label: '预警规则', key: 'rule', options: ruleOptions() },
    { type: 'select', label: '级别', key: 'level', options: ['紧急', '高', '中'] },
    ...(archived ? [{type:'select', label:'归档方式', key:'archive_by', options:[
      {v:'auto',t:'系统自动归档'}, {v:'manual',t:'人工归档'}]}] : []),
    { type: 'select', label: '命中范围', key: 'main_only', options: [{ v: 'true', t: '仅主预警' }] },
  ], () => { updateDateOptions(refs, refs.date_basis.value); updateSubstates(refs); run(loadAlerts); });
  AF = alertFiltersByMode[trackMode] = refs;
  updateDateOptions(refs, refs.date_basis.value);
  updateSubstates(refs);
  attachFilterPresets(archived ? 'archive' : 'alerts', archived ? '归档列表' : '预警处理', host, refs, {onApply:() => run(loadAlerts)});
}

function selectedAlertTargets() {
  return [...$('#alertBody').querySelectorAll('[data-alert-index]:checked')].flatMap(input => {
    const row = alertRows[Number(input.dataset.alertIndex)];
    return row.hits.map(hit => alertTarget({...hit, order_no:row.order_no}));
  });
}

function refreshSelection() {
  const selected = $('#alertBody').querySelectorAll('[data-alert-index]:checked');
  const count = selectedAlertTargets().length;
  $('#selectedAlerts').textContent = count ? `已选 ${selected.length} 单 · ${count} 条预警` +
    (count > 100 ? '（每次最多处理 100 条）' : '') : '';
  $('#selectPage').checked = Boolean(alertRows.length && alertRows.length === selected.length);
  $('#selectPage').indeterminate = selected.length > 0 && selected.length < alertRows.length;
  $('#selectPage').disabled = !ME.can_edit || !alertRows.length;
  $('#applyBatch').disabled = !ME.can_edit || !selected.length || count > 100 || !$('#batchAction').value;
}

const alertStyles = {
  signout_timeout: ['violet', 'warehouse'], not_online: ['warn', 'scan'],
  transport_timeout: ['danger', 'clock'], no_update: ['violet', 'history'],
  stagnation: ['warn', 'history'], customs_hold: ['violet', 'globe'],
  delivery_failure: ['danger', 'pin'], returning: ['danger', 'return'],
  carrier_exception: ['warn', 'alert'],
};
const alertStyle = rule => Object.hasOwn(alertStyles, rule) ? alertStyles[rule] : ['blue', 'alert'];

function trackingAlerts(row) {
  const current = row.主预警名称 ? `<span class="badge ${levelTone(row.主预警级别)}">${esc(row.主预警名称)}</span>
    ${row.预警数 > 1 ? `<small class="cell-sub">另有 ${fmt(row.预警数 - 1)} 条待处理</small>` : ''}` : '';
  const past = row.历史预警;
  const previous = past ? `<small class="cell-sub"><span class="badge ok">${past.state === 'resolved' ? '已解决' : '已不再命中'}</span>
    ${esc(past.rule_cn || past.rule)}${past.total > 1 ? ` · 共 ${fmt(past.total)} 条` : ''}
    ${past.handled_by ? ` · ${esc(past.handled_by)}` : ''}${past.handle_at ? ` · ${esc(syncTime(past.handle_at))}` : ''}</small>` : '';
  return current + previous || '—';
}

function alertBadges(hit) {
  return `<div class="alert-hit"><span class="badge ${levelTone(hit.level)}">${esc(hit.level)}</span>
    ${statusPill(hit.rule_cn || hit.rule, alertStyle(hit.rule))}
    <small>${hit.is_main ? '主预警' : '次预警'}${hit.category ? ' · ' + esc(hit.category) : ''}</small></div>`;
}

async function loadAlerts(page = 1) {
  acceptUpdate();
  const mode = trackMode;
  const archived = mode === 'archive';
  await loadMeta();
  if (VIEW !== 'track' || trackMode !== mode) return;
  prepareAlerts();
  const query = qs({ ...readTimedFilters(AF), view: archived ? 'archive' : 'pending', by_order: !archived }, page, alertPageSize[mode]);
  const d = await latest('alerts', '/api/alerts?' + query);
  if (!d || VIEW !== 'track' || trackMode !== mode) return;
  if (!d.rows.length && d.total && page > 1) return loadAlerts(Math.ceil(d.total / d.size));
  alertRows = d.rows;
  alertsExportQuery = d.rows.length ? query : '';
  alertPage = d.page;
  AF._info.textContent = archived ? `共 ${fmt(d.total)} 条归档` :
    `${fmt(d.total)} 单待处理 · ${fmt(d.hit_count)} 条预警`;
  if (!archived) {
    $('#alertListNote').textContent = `按履约单号去重，其中 ${fmt(d.multi_order_count)} 单命中多条预警。各规则单量有重叠，不能相加。批量操作只处理勾选行中展示的预警。超过 5 个月的异常见归档列表。`;
  }
  const categories = $('#alertChips');
  const restoreFocus = categories.contains(document.activeElement) ? document.activeElement.dataset.alertRule : '';
  const totalCard = archived ? '' : `<div class="chipstat alert-category alert-orders tone-green">
    ${sectionIcon('box', 'green')}<span>异常履约单<b>${fmt(d.total)}</b></span></div>`;
  categories.innerHTML = totalCard + d.summary.map(r => {
    const [tone, name] = alertStyle(r.rule);
    return `<button type="button" class="chipstat alert-category tone-${tone}" data-alert-rule="${esc(r.rule)}" aria-pressed="${AF.rule.value === r.rule}">
      ${sectionIcon(name, tone)}<span>${esc(r.rule_cn)}<b>${fmt(r.n)}</b></span></button>`;
  }).join('');
  if (restoreFocus) {
    const button = [...categories.querySelectorAll('button')].find(item => item.dataset.alertRule === restoreFocus);
    (button || AF.rule).focus({preventScroll: true});
  }
  $('#alertBody').innerHTML = d.rows.length ? d.rows.map((r, index) => `
    <tr>${archived || !ME.can_edit ? '' : `<td class="check"><input type="checkbox" data-alert-index="${index}" aria-label="选择 ${esc(r.order_no)} 的 ${r.hits.length} 条预警"></td>`}
      <td>${orderButton(r.order_no, r.tracking_no)}</td>
      <td class="mono">${esc(r.shipped_at || r.shipped_date || '—')}</td>
      <td>${durationText(r.transport_minutes)}</td>
      <td>${(r.hits || [r]).map(alertBadges).join('')}</td>
      <td>${esc(r.current_channel || '—')}</td>
      <td>${esc(r.carrier || '—')}<small class="cell-sub">${esc(r.country || '—')}</small></td>
      <td>${trackBadge(r.track_status, trackingGroups().find(row => row.v === r.track_status)?.t, r.track_sub)}</td>
      <td>${(r.hits || [r]).map(hit => `<div class="alert-hit">${measure(hit.days, ' 天')}</div>`).join('')}</td>
      ${archived ? `<td>${esc(r.handled_by || '—')}<small class="cell-sub">${esc(syncTime(r.handle_at))}</small>
        ${allowedActions().some(([action]) => action === 'archive') ? `<button class="btn ghost sm" type="button" data-undo-archive="${index}">撤销归档</button>` : ''}</td>` : ''}
    </tr>`).join('') : blankRow(archived || ME.can_edit ? 9 : 8, archived ? '没有符合条件的归档记录' : '没有符合条件的待处理预警');
  pager($('#alertPager'), d.total, d.page, d.size, p => run(() => loadAlerts(p)), {
    unit: archived ? '条' : '单', sizes: fulfillmentPageSizes, changeSize: size => {
      alertPageSize[mode] = size;
      run(() => loadAlerts(1));
    },
  });
  $('#alertBody').closest('.tblwrap').scrollTop = 0;
   $('#alertBody').querySelectorAll('[data-undo-archive]').forEach(button => {
     button.onclick = () => run(() => {
       button.disabled = true;
       return changeAlerts('undo_archive', [alertTarget(d.rows[Number(button.dataset.undoArchive)])])
         .finally(() => { button.disabled = false; });
     });
   });
  refreshSelection();
}

function alertTarget({order_no, rule, first_seen_at, history_id, handle_at}) {
  return {order_no, rule, first_seen_at, history_id, handle_at};
}

async function changeAlerts(action, items) {
  const result = await jsonPost('/api/alerts/batch', {action, items});
  if (action.startsWith('undo_')) {
    const detail = result.restored === result.updated ? '已回到待处理' :
      result.restored === 0 ? '保留在历史预警' : `${result.restored} 条回到待处理，其余留在历史`;
    toast(`已撤销 · ${detail}`);
  } else {
    const undo = () => changeAlerts('undo_' + action, items.map(item => ({...item, handle_at: result.handle_at})));
    toast(`已${actions[action]} ${result.updated} 条预警`, undo);
  }
  invalidatePages();
  await Promise.all([loadActivity(), drawerOrder ? refreshOrder(drawerOrder) : null,
    VIEW === 'track' && trackMode !== 'special-tracking' ?
      (trackMode === 'tracking' ? loadTrack(trackPage) : loadAlerts(alertPage)) : null]);
}

async function applyBatch() {
  const action = $('#batchAction').value;
  const items = selectedAlertTargets();
  if (!action || !items.length || items.length > 100) return;
  $('#applyBatch').disabled = true;
  try {
    await changeAlerts(action, items);
  } finally {
    refreshSelection();
  }
}

/* ================= 渠道时效 ================= */
const SLA_TIMING_BASIS = {
  paid: { label: '支付到签收', note: '支付 → 妥投', start: '支付日' },
  shipped: { label: '出库到签收', note: '签出 → 妥投', start: '签出日' },
  online: { label: '上网到签收', note: '上网 → 妥投', start: '上网日' },
};
const TIMING_BASIS = {
  ...SLA_TIMING_BASIS,
  created: {label:'创建到签收', start:'创建日'},
};
let CF = null;
let channelRows = [];
let channelBasis = 'shipped';
let channelDimension = 'lastmile';
let channelTabOverride = null;
let channelDayMode = 'calendar';
const CHANNEL_DAY_LABELS = {calendar:'自然日', workday:'工作日'};
const channelAvg = row => channelDayMode === 'workday' ? row.workdayAvgDays : row.avgDays;
const channelP90 = row => channelDayMode === 'workday' ? row.workdayP90Days : row.p90Days;
const channelDeliveryRates = row => channelDayMode === 'workday' ? row.workdayDeliveryRates : row.deliveryRates;
const channelDeliveryRate = (row, days) => channelDeliveryRates(row)?.[days];
const CHANNEL_DIMENSIONS = {lastmile:'C 端渠道',group:'自定义渠道'};
const CHANNEL_BASE_CRITERIA = {filters:{date_basis:DEFAULT_DATE_BASIS}, basis:'shipped', dimension:'lastmile'};
let renderedChannels = null;
let renderedChannelsRevision = '';
let renderedChannelFilters = {};
let channelsExportQuery = '';
let channelTrendPeriod = 'month';
let channelTrendVisible = false;
let channelTrendData = null;
let channelTrendPath = '';
let channelTrendRequest = 0;
let channelMemberRequest = 0;
let renderedChannelMembers = null;
let channelMemberDimension = 'lastmile';
const channelMemberSelection = {key:'', channel:''};
let channelMemberPicker;
/* ---------------- 组合筛选 ---------------- */
const filterPresetWidgets = new WeakMap();

function filterPresetStorageKey(scope) {
  const prefix = scope === 'channels' ? 'fulfillment-channel-presets-v1:' : 'fulfillment-filter-presets-v1:' + scope + ':';
  return prefix + encodeURIComponent(ME.username || 'preview');
}

function readFilterPresets(scope) {
  try {
    const saved = JSON.parse(localStorage.getItem(filterPresetStorageKey(scope)));
    if (Array.isArray(saved?.items)) {
      const items = saved.items.filter(item => typeof item?.id === 'string' && typeof item.name === 'string' &&
        item.criteria?.filters && typeof item.criteria.filters === 'object');
      return {items, defaultId:items.some(item => item.id === saved.defaultId) ? saved.defaultId : ''};
    }
  } catch { /* A blocked or invalid preference store has no saved combinations. */ }
  return {items:[], defaultId:''};
}

function defaultFilterPreset(scope) {
  const {items, defaultId} = readFilterPresets(scope);
  return items.find(item => item.id === defaultId) || null;
}

function applySavedFilters(refs, values, base) {
  refs.cancelSearch?.();
  if (refs.date_basis) {
    const basis = values.date_basis;
    refs.date_basis.value = Object.hasOwn(dateBasisLabel, basis) ? basis : base.date_basis;
    updateDateOptions(refs, refs.date_basis.value);
  }
  if (refs.tstat) {
    refs.tstat.value = values.tstat || '';
    updateSubstates(refs);
  }
  for (const [key, control] of Object.entries(refs)) {
    if (['_info','date_basis','tstat'].includes(key)) continue;
    const value = values[key] ?? base[key] ?? '';
    if (control.setValue) control.setValue(value, true);
    else if (typeof value === 'string') {
      control.value = value;
      if (control instanceof HTMLSelectElement && control.selectedIndex < 0) control.value = base[key] || '';
    }
  }
  refs.syncDatePreset?.();
  refs.validate?.();
}

function syncFilterPreset(refs) {
  filterPresetWidgets.get(refs)?.sync();
}

function attachFilterPresets(scope, label, host, refs, {
  onApply, readExtra = () => ({}), writeExtra = () => {}, describeExtra = () => [],
  before = host.querySelector('.filter-reset'),
} = {}) {
  let preferences = readFilterPresets(scope);
  let applied = '';
  const read = () => ({filters:readF(refs), ...readExtra()});
  const base = read();
  const signature = ({filters, ...extra}) => reportPath('/?' + qs({...filters, ...extra}));
  const root = el('details','multi-filter preset-filter');
  root.dataset.presetScope = scope;
  const trigger = el('summary','multi-trigger preset-trigger', icon('layers') + '<span>组合筛选</span><span class="multi-caret"></span>');
  const name = el('strong','preset-current');
  trigger.insertBefore(name, trigger.lastElementChild);
  const panel = el('div','multi-popover preset-popover');
  const list = el('div','preset-options');
  const actions = el('div','preset-actions');
  const save = el('button','btn ghost sm','保存当前筛选');
  const manage = el('button','btn ghost sm','管理组合');
  save.type = manage.type = 'button';
  actions.append(save, manage);
  panel.append(list);
  if (ME.can_edit) panel.append(actions);
  root.append(trigger, panel);

  const active = () => preferences.items.find(item => item.id === applied && signature(item.criteria) === signature(read()));
  const sync = () => {
    const item = active();
    name.hidden = !item;
    name.textContent = item?.name || '';
    const detail = item ? item.name + (item.id === preferences.defaultId ? ' · 默认' : '') : '';
    trigger.title = detail || '保存或应用本页筛选组合';
    trigger.setAttribute('aria-label', detail ? '组合筛选 · ' + detail : '组合筛选');
    root.classList.toggle('has-selection', Boolean(item));
  };
  const apply = (item, notify = true) => {
    const criteria = item?.criteria || base;
    applied = item?.id || '';
    applySavedFilters(refs, criteria.filters, base.filters);
    writeExtra(criteria, base);
    sync();
    if (notify) {
      root.open = false;
      trigger.focus({preventScroll:true});
      onApply?.();
    }
  };
  const refresh = () => {
    preferences = readFilterPresets(scope);
    sync();
  };
  const renderMenu = () => {
    const item = active();
    const option = (text, entry, selected) => {
      const button = el('button','preset-option');
      button.type = 'button';
      button.append(el('span'));
      button.firstChild.textContent = text;
      if (entry?.id === preferences.defaultId) button.append(el('small','','默认'));
      button.setAttribute('aria-pressed', String(selected));
      button.onclick = () => apply(entry);
      return button;
    };
    list.replaceChildren(option('站点默认', null, !item && signature(base) === signature(read())),
      ...preferences.items.map(entry => option(entry.name, entry, entry === item)));
    manage.disabled = !preferences.items.length;
  };
  const write = (state, selectedId = applied) => {
    localStorage.setItem(filterPresetStorageKey(scope), JSON.stringify(state));
    preferences = state;
    applied = selectedId;
    sync();
    if (root.open) renderMenu();
  };
  const describe = criteria => {
    const {filters} = criteria;
    const items = describeExtra(criteria);
    if (filters.date_basis) items.push('按' + dateBasisLabel[filters.date_basis]);
    if (filters.start) items.push('开始 ' + filters.start.replace('T',' '));
    if (filters.end) items.push('结束 ' + filters.end.replace('T',' '));
    for (const [key, control] of Object.entries(refs)) {
      const value = filters[key];
      if (!value?.length || ['date_basis','start','end','_info'].includes(key)) continue;
      const title = commonFilterLabels[key] || control.getAttribute?.('aria-label') || key;
      const values = Array.isArray(value) ? value : [value];
      const display = values.slice(0, 2).map(code => control.labelFor?.(code) ||
        [...(control.options || [])].find(option => option.value === code)?.text.trim() || code);
      items.push(title + ' ' + display.join('、') + (values.length > 2 ? ' 等 ' + values.length + ' 项' : ''));
    }
    return items.join(' · ') || '全部';
  };
  const editor = create => {
    if (create && refs.validate && !refs.validate()) { root.open = false; return; }
    root.open = false;
    openFilterPresetEditor({scope, label, create, read, write, describe, activeId:active()?.id,
      validate:refs.validate, trigger});
  };
  save.onclick = () => editor(true);
  manage.onclick = () => editor(false);
  root.ontoggle = () => {
    if (!root.open) return;
    refresh();
    renderMenu();
    positionFilterPopover(root, panel);
  };
  window.addEventListener('storage', event => {
    if (event.key !== null && event.key !== filterPresetStorageKey(scope)) return;
    refresh();
    if (root.open) renderMenu();
  });
  filterPresetWidgets.set(refs, {sync});
  host.insertBefore(root, before);
  const initial = preferences.items.find(item => item.id === preferences.defaultId);
  if (initial) apply(initial, false);
  else sync();
}

function openFilterPresetEditor({scope, label, create, read, write, describe, activeId, validate, trigger}) {
  const state = readFilterPresets(scope);
  if (!create && !state.items.length) return;
  const dialog = $('#filterPresetDialog'), form = $('#filterPresetForm');
  const edit = $('#filterPresetEdit'), name = $('#filterPresetName');
  const replace = $('#filterPresetReplace'), makeDefault = $('#filterPresetDefault');
  const error = $('#filterPresetError');
  const selected = () => state.items.find(item => item.id === edit.value);
  const showSummary = () => {
    const item = selected();
    $('#filterPresetSummary').textContent = describe(item && !replace.checked ? item.criteria : read());
  };
  const fill = () => {
    const item = selected();
    name.value = item?.name || '';
    replace.checked = false;
    makeDefault.checked = item?.id === state.defaultId;
    $('#filterPresetReplaceLabel').hidden = !item;
    $('#filterPresetDelete').hidden = !item;
    error.textContent = '';
    showSummary();
  };
  $('#filterPresetTitle').textContent = label + (create ? ' · 保存当前筛选' : ' · 管理组合');
  $('#filterPresetEditLabel').hidden = create;
  edit.replaceChildren(new Option('', ''), ...state.items.map(item => new Option(item.name, item.id)));
  edit.value = create ? '' : activeId || state.defaultId || state.items[0].id;
  fill();
  $('#filterPresetClose').onclick = () => dialog.close();
  dialog.onclose = () => trigger.focus({preventScroll:true});
  edit.onchange = fill;
  replace.onchange = showSummary;
  form.onsubmit = event => {
    event.preventDefault();
    const saved = readFilterPresets(scope);
    const previous = saved.items.find(item => item.id === edit.value);
    const label = name.value.trim();
    if (!label) { error.textContent = '请输入组合名称。'; return; }
    if (edit.value && !previous) {
      error.textContent = '此组合已在其他标签页删除，请重新打开管理。'; return;
    }
    if (saved.items.some(item => item.id !== previous?.id && item.name.toLocaleLowerCase() === label.toLocaleLowerCase())) {
      error.textContent = '已有同名组合，请换个名称。'; return;
    }
    const capture = !previous || replace.checked;
    if (capture && validate && !validate()) {
      error.textContent = '请先修正页面上的筛选时间。'; return;
    }
    const id = previous?.id || crypto.getRandomValues(new Uint32Array(4)).join('-');
    const item = {id, name:label, criteria:capture ? read() : previous.criteria};
    const items = previous ? saved.items.map(entry => entry.id === id ? item : entry) : [...saved.items, item];
    const defaultId = makeDefault.checked ? id : saved.defaultId === id ? '' : saved.defaultId;
    try {
      write({items, defaultId}, capture ? id : undefined);
    } catch { error.textContent = '浏览器无法保存组合，请检查站点存储设置。'; return; }
    dialog.close();
    toast(makeDefault.checked ? '已保存并设为默认组合' : '已保存筛选组合');
  };
  $('#filterPresetDelete').onclick = () => {
    const item = selected();
    if (!item || !window.confirm(`删除筛选组合「${item.name}」？`)) return;
    const saved = readFilterPresets(scope);
    try {
      write({items:saved.items.filter(entry => entry.id !== item.id),
        defaultId:saved.defaultId === item.id ? '' : saved.defaultId});
    } catch { error.textContent = '浏览器无法保存这一更改。'; return; }
    dialog.close();
    toast('已删除筛选组合');
  };
  dialog.showModal();
  (create ? name : edit).focus();
}

function channelQuery({filters, basis, dimension}) {
  return reportPath('/api/channels?' + qs({...filters, basis, ...(dimension === 'group' ? {dimension} : {})}));
}

function syncChannelTimingControls() {
  $('#channelBasis').querySelectorAll('button').forEach(button =>
    setSwitchChoice(button, button.dataset.basis === channelBasis));
  $('#channelDimension').querySelectorAll('button').forEach(button =>
    button.setAttribute('aria-pressed', String(button.dataset.dimension === channelDimension)));
  $('#channelDayMode').querySelectorAll('button').forEach(button =>
    setSwitchChoice(button, button.dataset.dayMode === channelDayMode));
}

function setChannelDimension(dimension) {
  if (channelDimension !== dimension) {
    channelMemberRequest++;
    renderedChannelMembers = null;
  }
  channelDimension = dimension;
  if (VIEW === 'channels') history.replaceState(null, '', '#channels-' + dimension);
  syncChannelTimingControls();
}

async function loadChannelFilters() {
  if (CF) return;
  const host = $('#channelFilters');
  host.textContent = '正在读取筛选项…';
  try {
    await loadMeta();
  } catch {
    const retry = el('button', 'btn ghost sm', '重试加载筛选项');
    retry.onclick = () => run(loadChannelFilters);
    host.replaceChildren(retry);
    return;
  }
  if (CF) return;
  CF = makeFilters(host, [
    ...commonDateFilters(),
    { type: 'select', label: '最少单量', key: 'min_n', defaultLabel:'最少单量：不限',
      options: [10, 30, 100, 500].map(value => ({v:value, t:'单量 ≥ ' + value})) },
  ], () => {
    updateDateOptions(CF, CF.date_basis.value);
    scheduleReport('channels',loadChannels);
  });
  $('#channelBasis').parentElement.append(CF._info);
  updateDateOptions(CF, CF.date_basis.value);
  attachFilterPresets('channels', '渠道时效', host, CF, {
    onApply:() => scheduleReport('channels',loadChannels),
    readExtra:() => ({basis:channelBasis, dimension:channelDimension,
      ...(channelDayMode === 'workday' ? {dayMode:channelDayMode} : {})}),
    writeExtra:({basis, dimension, dayMode}, base) => {
      channelBasis = Object.hasOwn(TIMING_BASIS, basis) ? basis : base.basis;
      channelDayMode = dayMode === 'workday' ? 'workday' : 'calendar';
      setChannelDimension(channelTabOverride || (Object.hasOwn(CHANNEL_DIMENSIONS, dimension) ? dimension : base.dimension));
      if (renderedChannels?.dimension === channelDimension) renderChannelRates(renderedChannels, channelRows);
      renderChannelMembers();
    },
    describeExtra:({basis, dimension, dayMode}) =>
      [CHANNEL_DIMENSIONS[dimension], TIMING_BASIS[basis]?.label, CHANNEL_DAY_LABELS[dayMode || 'calendar']].filter(Boolean),
  });
  channelTabOverride = null;
  if (renderedChannels) showChannelDataDate(renderedChannels);
}

function showChannelDataDate(data) {
  if (!CF) return;
  const date = data.snapshotFiltersSkipped ? '实时筛选暂不可用，表格显示全量快照' :
    `${data.snapshotAt ? '离线快照 · ' : ''}数据截止 ${data.asof}`;
  const missing = [...(data.rows || []), ...(data.byCountry || [])].some(row => !channelDeliveryRates(row));
  CF._info.textContent = date + (data.snapshotTimingOutdated ? ' · 新口径时效待同步' :
    missing ? ` · ${CHANNEL_DAY_LABELS[channelDayMode]}妥投率待同步` : '');
}

function renderChannelPeriod(data, filters) {
  const period = [];
  if (data.snapshotFiltersSkipped) {
    period.push('全量离线快照 · 实时筛选未应用');
  } else {
    const {week, start, end, month} = filters;
    period.push(`按${dateBasisLabel[data.dateBasis] || '快照日期口径'}筛选`);
    if (week?.length) {
      const options = new Map((META?.filterOptions.week || []).map(option => [option.v, option.t]));
      const weeks = [...week].sort((a, b) => Number(a.slice(1)) - Number(b.slice(1)));
      period.push(`周次 ${weeks.map(code => options.get(code) || code).join('、')}`);
    }
    if (month?.length) period.push(`月份 ${[...month].sort().join('、')}`);
    if (start || end) {
      const show = date => date.replace('T', ' ');
      const range = start && end ? `${show(start)} 至 ${show(end)}` :
        start ? `${show(start)} 起` : `截至 ${show(end)}`;
      period.push(`日期 ${range}（北京时间）`);
    }
    if (!week?.length && !month?.length && !start && !end) {
      period.push(data.dateAsof ? `全部日期 · 截至 ${data.dateAsof}` : '全部日期');
    }
    if (data.snapshotAt) period.push('离线快照');
  }
  const timing = '妥投率按' + TIMING_BASIS[data.basis].start + '起算。' +
    (data.timingClockVersion >= 4 ? '海外仓按发货仓当地日期计算。工作日模式下，平均用时和 P90 同步扣除周末。' : '');
  $('#channelComparisonNote').textContent = timing;
  $('#channelCountryNote').textContent = '仅显示单量达到 200 单的组合。' + timing;
  for (const id of ['channelComparisonPeriod', 'channelCountryPeriod']) {
    const host = document.getElementById(id);
    host.classList.toggle('is-snapshot', Boolean(data.snapshotAt));
    host.replaceChildren(...period.map(value => {
      const label = el('span');
      label.textContent = value;
      return label;
    }));
  }
}

function channelLink(row) {
  return ME.preview ? esc(row.channel) :
    `<button type="button" class="order-link" data-channel-track="${esc(row.key)}">${esc(row.channel)}</button>`;
}

function channelMeasure(label, value, unit, tone, meter = false, detail = '') {
  const bar = meter && value != null ?
    `<span class="compare-bar" aria-hidden="true"><i style="width:${Math.max(0, Math.min(100, value))}%"></i></span>` : '';
  const display = unit ? measure(value, unit) : value == null ? '—' : fmt(value);
  return `<div class="compare-metric compare-${tone}"${detail ? ` title="${esc(detail)}"` : ''}>
    <span class="compare-metric-label">${label}</span><b>${display}</b>
    ${bar}
  </div>`;
}

function online24hRate(row) {
  return row.online24hSamples ? 100 * row.online24hCount / row.online24hSamples : null;
}

let dispatchClock = 'elapsed';

function renderDispatchReport(data, rows) {
  const card = $('#dispatchReport');
  card.hidden = !data.total?.dispatch || !rows.length;
  if (card.hidden) return;
  const hours = Object.keys(data.total.dispatch[dispatchClock].windows);
  const mode = dispatchClock === 'elapsed' ? '连续计时' : '国内仓扣周日，美仓和南非仓扣当地周六、周日';
  $('#dispatchScope').textContent = mode + ' · 已出库及超时未出库单参与考核';
  $('#dispatchHead').innerHTML = `<tr><th scope="col">${CHANNEL_DIMENSIONS[data.dimension || 'lastmile']}</th>
    <th scope="col">已出库 / 单量</th><th scope="col">待出库</th><th scope="col">平均用时</th>
    ${hours.map(h => `<th scope="col">${h} 小时内</th>`).join('')}</tr>`;
  const line = (row, total = false) => {
    const {shipped} = row.dispatch;
    const clock = row.dispatch[dispatchClock];
    const cells = hours.map(h => {
      const {hits, assessed, rate} = clock.windows[h];
      const title = `${h} 小时内出库 ${fmt(hits)} 单 / 已考核 ${fmt(assessed)} 单`;
      return `<td title="${title}">${measure(rate, '%')}</td>`;
    });
    return `<tr><th scope="row">${total ? '总计' : channelLink(row)}</th>
      <td>${fmt(shipped)} <small>/ ${fmt(row.orders)}</small></td><td>${fmt(row.orders - shipped)}</td>
      <td title="有效出库样本 ${fmt(clock.samples)} 单">${measure(clock.avgHours, ' 小时')}</td>${cells.join('')}</tr>`;
  };
  $('#dispatchRows').innerHTML = rows.map(row => line(row)).join('');
  $('#dispatchTotal').innerHTML = line(data.total, true);
}

function renderChannelComparison(data, rows) {
  $('#channelCompareHead').hidden = !rows.length;
  $('#channelChartEmpty').hidden = Boolean(rows.length);
  const {label,start} = TIMING_BASIS[data.basis];
  $('#channelChartScope').textContent = `${label} · 妥投率按${start}起算 · ${CHANNEL_DAY_LABELS[channelDayMode]}`;
  const cells = (row, total = false) => `
    <div class="compare-name">${total ? '总计' : channelLink(row)}</div>
    <div class="compare-samples"><span class="compare-metric-label">时效样本 / 单量</span>
      <b>${fmt(row.samples)}</b><small>/ ${fmt(row.orders)}</small>
    </div>
    ${channelMeasure('平均用时', channelAvg(row), ' 天', 'average')}
    ${channelMeasure('P90 用时', channelP90(row), ' 天', 'p90')}
    ${DELIVERY_WINDOWS.map(days => channelMeasure(days + ' 天内妥投', channelDeliveryRate(row, days), '%', days === 6 ? 'rate-primary' : 'rate', days === 6)).join('')}
    ${channelMeasure('24 小时上网率', online24hRate(row), '%', 'online', false,
      `${fmt(row.online24hCount)} 单达成 / ${fmt(row.online24hSamples)} 单出库已满 24 小时`)}
    ${channelMeasure('轨迹异常率', row.alertRate, '%', 'alerts', false,
      `${fmt(row.alertOrders)} 单曾预警 / ${fmt(row.orders)} 单`)}
  `;
  $('#channelComparisonRows').innerHTML = rows.map(row => `<li class="compare-grid compare-row">${cells(row)}</li>`).join('');
  const footer = $('#channelComparisonTotal');
  footer.hidden = !data.total || !rows.length;
  footer.innerHTML = footer.hidden ? '' : cells(data.total, true);
}

async function loadChannelTrackAttainment(filters) {
  const host = $('#channelTrackAttainment'), status = $('#channelTrackAttainmentStatus');
  const table = $('#channelTrackAttainmentTable');
  host.hidden = false;
  table.hidden = true;
  status.textContent = '正在核对 3PE 轨迹规则…';
  try {
    const data = await latest('channelTrackAttainment', '/api/channel-track-attainment?' + qs(filters),
      {signal:AbortSignal.timeout(20_000), cache:'no-store'});
    if (!data || VIEW !== 'channels') return;
    const labels = {'3pe_export':'出口及时率', '3pe_lastmile':'尾程提取及时率'};
    $('#channelTrackAttainmentRows').innerHTML = data.rules.map(rule => `<tr>
      <th scope="row" title="${esc(rule.name)}">${labels[rule.rule]}</th>
      <td>${measure(rule.eligible ? 100 * rule.on_time / rule.eligible : null, '%')}</td>
      <td>${fmt(rule.on_time)} / ${fmt(rule.eligible)}</td>
      <td>${fmt(rule.late)}</td><td>${fmt(rule.missing)}</td><td>${fmt(rule.pendingVerification)}</td>
    </tr>`).join('');
    host.hidden = !data.rules.length;
    table.hidden = false;
    status.textContent = '';
  } catch (error) {
    if (VIEW === 'channels') status.textContent = error.message;
  }
}

async function loadChannels() {
  acceptUpdate();
  if (!CF) {
    if (!defaultFilterPreset('channels')) fetchReport(channelQuery({...CHANNEL_BASE_CRITERIA, dimension:channelDimension}), {cache: 'no-store'}).catch(() => {});
    await loadChannelFilters();
  }
  if (!CF || VIEW !== 'channels' || !CF.validate()) return;
  const criteria = {filters:readTimedFilters(CF), basis:channelBasis, dimension:channelDimension};
  const {dimension, filters} = criteria;
  const path = channelQuery(criteria);
  const loading = $('#channelLoading');
  const results = $('#channelResults');
  const currentResult = renderedChannels?.dimension === dimension;
  results.hidden = !currentResult;
  if (!currentResult) channelsExportQuery = '';
  loading.hidden = currentResult;
  loading.textContent = '正在读取渠道时效…';
  results.setAttribute('aria-busy', 'true');
  try {
    await presentReport('channels', path,
      d => { if (dimension === channelDimension && (d.dimension || 'lastmile') === dimension) renderChannels(d, filters, path); },
      {cache: 'no-store', signal: AbortSignal.timeout(18_000)}, {oldVisible: currentResult, requireCurrentRevision: true});
  } catch (error) {
    if (VIEW === 'channels' && dimension === channelDimension) {
      loading.hidden = false;
      loading.textContent = error.name === 'TimeoutError' ? '渠道时效读取超时。' : '渠道时效读取失败。' + error.message;
      if (currentResult) loading.append(` 下方为上次的「${TIMING_BASIS[renderedChannels.basis].label}」结果。`);
      const retry = el('button', 'btn ghost sm', '重试');
      retry.onclick = () => run(loadChannels);
      loading.append(' ', retry);
      results.setAttribute('aria-busy', 'false');
    }
    return;
  }
}

function renderChannels(d, filters, path) {
  if (VIEW !== 'channels') return;
  const loading = $('#channelLoading'), results = $('#channelResults');
  loading.hidden = true;
  results.hidden = false;
  results.inert = false;
  results.setAttribute('aria-busy', 'false');
  renderedChannelsRevision = dataRevision;
  channelsExportQuery = d.rows?.length && !d.snapshotFiltersSkipped ? new URL(path, location.origin).search : '';
  if (renderedChannels === d) {
    if (d.dimension === 'group' && !renderedChannelMembers) refreshChannelMemberGroups(d);
    return;
  }
  renderedChannels = d;
  const dimension = d.dimension || 'lastmile';
  const dimensionLabel = CHANNEL_DIMENSIONS[dimension];
  $('#channelComparisonName').textContent = dimensionLabel + '时效对比';
  $('#channelCompareLabel').textContent = dimensionLabel;
  $('#channelCountryName').textContent = dimensionLabel + ' × 国家';
  $('#channelCountryLabel').textContent = dimensionLabel;
  renderedChannelFilters = d.snapshotFiltersSkipped ? {} : {...filters, date_basis: d.dateBasis || filters.date_basis};
  renderChannelPeriod(d, renderedChannelFilters);

  const rows = d.rows || [];
  channelRows = rows;
  const totalOrders = rows.reduce((a, r) => a + r.orders, 0);
  const samples = rows.reduce((a, r) => a + r.samples, 0);
  $('#channelKpi').innerHTML = [
    [dimension === 'group' ? '对比分组数' : 'C 端渠道数', fmt(rows.length), '', dimension === 'group' ? 'layers' : 'route', 'violet'],
    ['有效签收样本', fmt(samples), '', 'check', 'green'],
    ['覆盖单量', fmt(totalOrders), '', 'box', 'blue'],
  ].map(row => metricCard(...row)).join('');

  $('#channelKpi .kpi:last-child').title = '含已出库有效单及待分配、待分拣、待打包、待签出单。按出库时间筛选时仅含已出库单。';
  renderDispatchReport(d, rows);
  renderChannelRates(d, rows);
  if (!ME.preview) run(() => loadChannelTrackAttainment(renderedChannelFilters));
  refreshChannelMemberGroups(d);
  channelTrendPicker.setOptions(rows.map(row => ({label: row.channel, value: row.key})));
  $('#channelTrendScope').textContent = `按${dateBasisLabel[d.dateBasis || DEFAULT_DATE_BASIS]}分组 · ${TIMING_BASIS[d.basis].label}`;
  if (!rows.length) {
    channelTrendRequest++;
    channelTrendData = null;
    $('#channelTrendNote').hidden = true;
    $('#channelTrendStatus').textContent = '当前筛选没有可比较的渠道。';
    $('#channelTrendData').hidden = true;
  } else if (channelTrendVisible) {
    run(loadChannelTrend);
  }
}

function setupChannelMemberPicker() {
  const host = $('#channelMemberPicker');
  const trigger = $('#channelMemberTrigger');
  const menu = $('#channelMemberMenu');
  const groups = $('#channelMemberGroups');
  const branches = $('#channelMemberBranches');
  const pointer = matchMedia('(hover: hover) and (pointer: fine)');
  const stacked = matchMedia('(max-width: 760px)');
  let items = [], mapping = null, mappingRequest;
  let active = null, pinned = false, lastPoint = null, departure = null;
  let openTimer, closeTimer, branchTimer;

  function label() {
    const {key, channel} = channelMemberSelection;
    $('#channelMemberSelection').textContent = [key, channel].filter(Boolean).join(' / ') || '选择分组';
    trigger.setAttribute('aria-label', key ? `自定义渠道分组：${key}${channel ? ' / ' + channel : ''}` : '自定义渠道分组');
    trigger.disabled = !items.length;
  }

  function align() {
    const box = host.getBoundingClientRect();
    const available = document.documentElement.clientWidth;
    const width = stacked.matches ? Math.min(248, available - 32) : 504;
    const reverse = !stacked.matches && box.left + width > available - 16;
    const edge = reverse ? box.right - width : box.left;
    const left = Math.max(16, Math.min(edge, available - width - 16));
    menu.style.left = `${left - box.left}px`;
    menu.dataset.side = reverse ? 'left' : 'right';
    menu.classList.toggle('member-menu-up', window.innerHeight - box.bottom < 260 && box.top > window.innerHeight - box.bottom);
  }

  function renderBranches() {
    if (!active || menu.hidden) return;
    const members = mapping?.get(active) ||
      (renderedChannelMembers?.group === active ? renderedChannelMembers.rows.map(row => row.channel) : []);
    const names = ['', ...members];
    const rows = names.map(channel => {
      const checked = active === channelMemberSelection.key && channel === channelMemberSelection.channel;
      const button = el('button', '', '');
      button.type = 'button';
      button.dataset.memberBranch = channel;
      button.setAttribute('aria-pressed', String(checked));
      button.append(document.createTextNode(channel || '全部当前渠道'));
      if (checked) button.insertAdjacentHTML('beforeend', icon('check'));
      return button;
    });
    if (mappingRequest && !members.length) rows.push(el('p', 'tip', '正在读取当前渠道…'));
    const focused = branches.contains(document.activeElement) ? document.activeElement.dataset.memberBranch : undefined;
    branches.replaceChildren(...rows);
    if (focused !== undefined) rows.find(row => row.dataset.memberBranch === focused)?.focus({preventScroll:true});
  }

  function activate(button) {
    clearTimeout(branchTimer);
    active = button.dataset.memberGroup;
    lastPoint = departure = null;
    groups.querySelectorAll('button').forEach(item => item.setAttribute('aria-expanded', String(item === button)));
    renderBranches();
    branches.hidden = false;
  }

  function open() {
    clearTimeout(openTimer);
    clearTimeout(closeTimer);
    if (!menu.hidden || !items.length) return;
    const drill = channelMemberDimension === 'lastmile';
    groups.replaceChildren(...items.map(({key}) => {
      const button = el('button', '', '');
      button.type = 'button';
      button.dataset.memberGroup = key;
      button.setAttribute('aria-pressed', String(key === channelMemberSelection.key));
      if (drill) button.setAttribute('aria-expanded', 'false');
      button.append(document.createTextNode(key));
      if (drill) button.insertAdjacentHTML('beforeend', icon('right'));
      return button;
    }));
    branches.hidden = true;
    menu.hidden = false;
    trigger.setAttribute('aria-expanded', 'true');
    align();
    if (drill && !mappingRequest) {
      mappingRequest = fetchReport(channelGroupPath).then(({data}) => {
        mapping = new Map(data.groups.map(group => [group.name, group.channels]));
      }).catch(() => {}).finally(() => {
        mappingRequest = null;
        renderBranches();
      });
    }
  }

  function close(focus = false) {
    clearTimeout(openTimer);
    clearTimeout(closeTimer);
    clearTimeout(branchTimer);
    if (menu.hidden) return;
    menu.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    active = lastPoint = departure = null;
    pinned = false;
    if (focus) trigger.focus({preventScroll:true});
  }

  function select(key, channel = '') {
    const changed = channelMemberSelection.key !== key;
    Object.assign(channelMemberSelection, {key, channel});
    close(true);
    label();
    if (changed) run(loadChannelMembers);
    else renderChannelMembers();
  }

  function towardBranch(point) {
    if (!departure || branches.hidden || stacked.matches) return false;
    const box = branches.getBoundingClientRect();
    const reverse = menu.dataset.side === 'left';
    const edge = reverse ? box.right : box.left;
    if (reverse ? point.x > departure.x : point.x < departure.x) return false;
    const upper = {x:edge, y:box.top};
    const lower = {x:edge, y:box.bottom};
    const cross = (a, b, c) => (b.x-a.x)*(c.y-a.y) - (b.y-a.y)*(c.x-a.x);
    const sides = [cross(departure, upper, point), cross(upper, lower, point), cross(lower, departure, point)];
    return sides.every(value => value >= 0) || sides.every(value => value <= 0);
  }

  trigger.addEventListener('pointerenter', () => {
    if (pointer.matches && trigger.disabled === false && menu.hidden) openTimer = setTimeout(open, 160);
  });
  host.addEventListener('pointerenter', () => clearTimeout(closeTimer));
  host.addEventListener('pointerleave', () => {
    clearTimeout(openTimer);
    clearTimeout(branchTimer);
    if (!pinned) closeTimer = setTimeout(close, 260);
  });
  trigger.onclick = event => {
    if (pinned) return close();
    open();
    pinned = true;
    if (event.detail === 0) groups.querySelector('button')?.focus();
  };
  menu.addEventListener('pointermove', event => {
    if (!pointer.matches || channelMemberDimension !== 'lastmile') return;
    const button = event.target.closest('[data-member-group]');
    const point = {x:event.clientX, y:event.clientY};
    clearTimeout(branchTimer);
    if (!button) return;
    if (button.dataset.memberGroup === active) {
      lastPoint = point;
      departure = null;
      return;
    }
    departure ||= lastPoint;
    if (!towardBranch(point)) branchTimer = setTimeout(() => activate(button), 140);
  });
  branches.addEventListener('pointerenter', () => clearTimeout(branchTimer));
  menu.onclick = event => {
    const group = event.target.closest('[data-member-group]');
    const branch = event.target.closest('[data-member-branch]');
    if (branch) select(active, branch.dataset.memberBranch);
    else if (group && channelMemberDimension === 'current') select(group.dataset.memberGroup);
    else if (group) {
      activate(group);
      if (event.detail === 0) branches.querySelector('button')?.focus();
    }
  };
  host.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !menu.hidden) {
      event.preventDefault();
      event.stopPropagation();
      close(true);
    } else if (event.key === 'ArrowDown' && event.target === trigger) {
      event.preventDefault();
      open();
      pinned = true;
      groups.querySelector('button')?.focus();
    } else if (!menu.hidden && event.key === (menu.dataset.side === 'left' ? 'ArrowLeft' : 'ArrowRight') &&
               groups.contains(event.target) && channelMemberDimension === 'lastmile') {
      event.preventDefault();
      activate(event.target);
      branches.querySelector('button')?.focus();
    } else if (!menu.hidden && event.key === (menu.dataset.side === 'left' ? 'ArrowRight' : 'ArrowLeft') &&
               branches.contains(event.target)) {
      event.preventDefault();
      const previous = [...groups.querySelectorAll('button')].find(button => button.dataset.memberGroup === active);
      previous?.setAttribute('aria-expanded', 'false');
      previous?.focus();
      branches.hidden = true;
      active = lastPoint = departure = null;
    }
  });
  host.addEventListener('focusout', event => {
    if (event.relatedTarget && !host.contains(event.relatedTarget)) close();
  });
  document.addEventListener('pointerdown', event => { if (!host.contains(event.target)) close(); });
  window.addEventListener('resize', () => { if (!menu.hidden) align(); });
  return {
    close,
    label,
    setGroups(next) {
      const changed = next.length !== items.length || next.some((item, index) => item.key !== items[index]?.key);
      if (changed) close();
      items = next;
      label();
    }
  };
}

function refreshChannelMemberGroups(report) {
  $('#channelMembers').hidden = report.dimension !== 'group';
  if (report.dimension !== 'group') return;
  const groups = report.memberGroups || [];
  if (!groups.some(item => item.key === channelMemberSelection.key)) {
    Object.assign(channelMemberSelection, {key:groups[0]?.key || '', channel:''});
  }
  channelMemberPicker.setGroups(groups);
  if (groups.length) run(loadChannelMembers);
  else {
    channelMemberRequest++;
    renderedChannelMembers = null;
    $('#channelMemberContent').hidden = true;
    $('#channelMembersScope').textContent = '';
    $('#channelMemberStatus').textContent = report.snapshotAt ?
      '快照中暂无子渠道明细。' : '当前筛选范围内没有已配置的自定义渠道。';
  }
}

async function loadChannelMembers() {
  const {key} = channelMemberSelection;
  if (VIEW !== 'channels' || channelDimension !== 'group' || renderedChannels?.dimension !== 'group' || !key) return;
  const {min_n, ...filters} = renderedChannelFilters;
  const path = reportPath('/api/channel-members?' + qs({...filters, key, basis:renderedChannels.basis}));
  const request = ++channelMemberRequest;
  const status = $('#channelMemberStatus');
  renderedChannelMembers = reportRecord(path)?.data || null;
  if (renderedChannelMembers) renderChannelMembers();
  else {
    $('#channelMemberContent').hidden = true;
    $('#channelMembersScope').textContent = '';
    status.textContent = '正在计算子渠道占比和时效…';
  }
  try {
    const record = await fetchReport(path);
    if (request !== channelMemberRequest || VIEW !== 'channels') return;
    renderedChannelMembers = record.data;
    renderChannelMembers();
  } catch {
    if (request !== channelMemberRequest || VIEW !== 'channels') return;
    const retry = el('button', 'btn ghost sm', '重试');
    retry.type = 'button';
    retry.onclick = () => run(loadChannelMembers);
    status.replaceChildren('暂时无法更新子渠道数据。 ', retry);
  }
}

function renderChannelMembers() {
  if (VIEW !== 'channels' || channelDimension !== 'group' || !renderedChannelMembers) return;
  const report = renderedChannelMembers;
  const {group} = report;
  const lastmile = channelMemberDimension === 'lastmile';
  const parent = report.rows.find(row => row.channel === channelMemberSelection.channel);
  if (!parent) channelMemberSelection.channel = '';
  channelMemberPicker.label();
  const scope = lastmile && parent ? parent : report;
  const orders = scope.orders;
  const rows = lastmile ? scope.lastmileRows || [] : report.rows;
  const label = lastmile ? 'C 端渠道' : '当前物流渠道';
  const openMember = key => openTracking({...renderedChannelFilters, fulfillment:'channel_coverage', channel_group:group,
    ...(lastmile ? {lastmile:key, ...(parent ? {channel:parent.channel} : {})} : {channel:key})});
  $('#channelMemberStatus').textContent = lastmile && !scope.lastmileRows ? '暂时无法读取 C 端渠道明细。' : '';
  $('#channelMemberContent').hidden = false;
  $('#channelMembersScope').textContent = [group, scope.channel, `${fmt(orders)} 单`,
    TIMING_BASIS[renderedChannels.basis].label, CHANNEL_DAY_LABELS[channelDayMode]].filter(Boolean).join(' · ');
  $('#channelMembersName').textContent = label + '对比';
  $('#channelMemberLabel').textContent = label;
  const share = value => orders ? (value > 0 && value / orders < 0.001 ? '&lt;0.1%' : measure(100 * value / orders, '%')) : '—';
  const days = value => value == null ? '—' : `${value.toFixed(2)} 天`;
  $('#channelMemberBody').innerHTML = rows.map(row => `<tr>
    <td>${ME.preview || !row.orders ? esc(row.channel) :
      `<button type="button" class="order-link" data-member-channel="${esc(row.key || row.channel)}">${esc(row.channel)}</button>`}</td>
    <td><b>${fmt(row.orders)}</b></td>
    <td class="member-share-cell"><div class="member-share">
      <span class="rank-track" aria-hidden="true"><span style="width:${orders ? 100 * row.orders / orders : 0}%"></span></span>
      <span>${share(row.orders)}</span></div></td>
    <td>${fmt(row.unconfirmed)}</td><td>${fmt(row.samples)}</td>
    <td>${days(channelAvg(row))}</td><td>${days(channelP90(row))}</td>
    ${DELIVERY_WINDOWS.map(day => `<td>${measure(channelDeliveryRate(row, day), '%')}</td>`).join('')}
    <td>${measure(online24hRate(row), '%')}</td></tr>`).join('')
    || '<tr><td colspan="14" class="tip">暂无可比较的渠道</td></tr>';
  $('#channelMemberBody').onclick = event => {
    const target = event.target.closest('[data-member-channel]');
    if (target) openMember(target.dataset.memberChannel);
  };
}

async function loadChannelTrend() {
  const key = channelTrendPicker.value;
  if (VIEW !== 'channels' || !channelTrendVisible || !renderedChannels || !key) return;
  const {min_n, ...filters} = renderedChannelFilters;
  const d = renderedChannels;
  const path = reportPath('/api/channel-trends?' + qs({...filters, key, basis:d.basis, dimension:d.dimension}));
  const request = ++channelTrendRequest;
  const status = $('#channelTrendStatus');
  const saved = reportRecord(path);
  if (path !== channelTrendPath || !channelTrendData) {
    channelTrendPath = path;
    channelTrendData = saved?.data || null;
    if (channelTrendData) renderChannelTrend();
    else {
      $('#channelTrendNote').hidden = true;
      $('#channelTrendData').hidden = true;
      status.textContent = '正在计算渠道各期时效…';
    }
  }
  try {
    const record = await fetchReport(path);
    if (request !== channelTrendRequest || VIEW !== 'channels') return;
    channelTrendData = record.data;
    renderChannelTrend();
  } catch {
    if (request !== channelTrendRequest || VIEW !== 'channels') return;
    const retry = el('button', 'btn ghost sm', '重试');
    retry.type = 'button';
    retry.onclick = () => run(loadChannelTrend);
    status.replaceChildren(channelTrendData ? '更新失败，显示已有趋势。 ' : '暂时无法读取渠道趋势。 ', retry);
  }
}

function renderChannelTrend() {
  if (!channelTrendData || VIEW !== 'channels') return;
  const data = channelTrendData[channelTrendPeriod] || [];
  const host = $('#channelTrendData');
  const status = $('#channelTrendStatus');
  host.hidden = !data.length;
  $('#channelTrendNote').hidden = !data.length;
  status.textContent = data.length ? '' : '当前渠道在筛选范围内没有数据。';
  if (!data.length) return;
  const month = channelTrendPeriod === 'month';
  const against = month ? '较上月' : '较上周';
  const avg = channelDayMode === 'workday' ? 'workdayAvgDays' : 'avg';
  const p90 = channelDayMode === 'workday' ? 'workdayP90Days' : 'p90';
  const rate = channelDayMode === 'workday' ? 'workdayRate6' : 'rate6';
  const rateTitle = `6 天内妥投率（${CHANNEL_DAY_LABELS[channelDayMode]}）`;
  const label = row => month ? row.start.slice(0,7) : row.start + ' 起';
  const days = value => value == null ? '—' : `${value.toFixed(2)} 天`;
  const delta = (next, previous, unit, decimals) => {
    if (!Number.isFinite(next) || !Number.isFinite(previous)) return '';
    const diff = Number((next - previous).toFixed(decimals));
    return `<small class="cell-sub">${against} ${diff > 0 ? '+' : ''}${diff.toFixed(decimals)}${unit}</small>`;
  };
  $('#channelTrendBody').innerHTML = data.map((row, index) => {
    const prior = data[index - 1];
    const previous = !row.partial && !prior?.partial && prior?.end === row.start ? prior : null;
    const volumeChange = previous?.orders ? delta(100 * row.orders / previous.orders, 100, '%', 1) : '';
    return `<tr><td><b>${esc(label(row))}</b>${row.partial ? '<span class="badge gray">部分周期</span>' : ''}</td>
      <td>${fmt(row.orders)}${volumeChange}</td><td>${fmt(row.samples)}</td>
      <td>${days(row[avg])}${delta(row[avg], previous?.[avg], ' 天', 2)}</td>
      <td>${days(row[p90])}${delta(row[p90], previous?.[p90], ' 天', 2)}</td>
      <td>${measure(row[rate], '%')}${delta(row[rate], previous?.[rate], ' 个百分点', 1)}</td></tr>`;
  }).reverse().join('');
  $('#channelTrendNote').textContent = `${month ? '按自然月' : '周日为每周起点（北京时间）'} · 相邻完整周期显示环比 · ${rateTitle}按${TIMING_BASIS[channelTrendData.basis].start}起算`;
  void drawChannelTrendCharts(data, month, rate, rateTitle, avg, p90);
}

async function drawChannelTrendCharts(data, month, rate, rateTitle, avg, p90) {
  try { await loadChartLibrary(); } catch { return; }
  if (VIEW !== 'channels' || data !== channelTrendData?.[channelTrendPeriod] ||
      rate !== (channelDayMode === 'workday' ? 'workdayRate6' : 'rate6')) return;
  const periods = [];
  for (const row of data) {
    if (periods.length && periods.at(-1).end !== row.start) periods.push({start:periods.at(-1).end, missing:true});
    periods.push(row);
  }
  const xLabels = periods.map(row => (month ? row.start.slice(0,7) : row.start.slice(5)) + (row.partial ? '*' : ''));
  const common = {
    animation: chartMotion,
    animationDuration: 220,
    animationDurationUpdate: 140,
    grid: {left:5, right:8, top:44, bottom:8, containLabel:true},
    tooltip: {...chartTip, trigger:'axis'},
    legend: {top:0, right:5, textStyle:{color:chartTheme.muted, fontSize:11}},
    xAxis: {type:'category', data:xLabels, axisTick:{show:false}, axisLabel:{color:chartTheme.muted, hideOverlap:true}},
  };
  const axis = formatter => ({type:'value', min:0, axisLabel:{color:chartTheme.muted, formatter},
    splitLine:{lineStyle:{color:chartTheme.grid}}});
  const line = (name, field, color, unit, position, yAxisIndex = 0) => ({
    name,type:'line',smooth:0.25,symbol:'circle',symbolSize:periods.length <= 22 ? 5 : 3,
    yAxisIndex, data:periods.map(row => {
      const value = row[field];
      if (value == null) return null;
      return position === 'bottom' && value < 0.5 ? {value,label:{position:'top'}} : value;
    }), itemStyle:{color},
    label:{show:true,position,distance:6,color,fontSize:11,
      formatter:({value}) => value == null ? '' : measure(value,unit)},
    labelLayout:{hideOverlap:true},
    tooltip:{valueFormatter:value => measure(value,unit)},
  });
  initChart('channelTrendDuration').setOption({...common, yAxis:axis('{value} 天'), series:[
    line('平均时效',avg,chartTheme.accent,' 天','bottom'),
    line('P90',p90,chartTheme.ink,' 天','top'),
  ]}, {notMerge:true});
  const peakOrders = Math.max(...data.map(row => row.orders));
  initChart('channelTrendVolume').setOption({...common, yAxis:[axis(compactCount),
    {...axis('{value}%'),max:100,splitLine:{show:false}}], series:[
    {name:'履约单量',type:'bar',barMaxWidth:29,data:periods.map(row => {
      if (row.orders == null) return null;
      return row.orders < peakOrders * 0.18 ? {value:row.orders,label:{position:'top'}} : row.orders;
    }), itemStyle:{color:chartTheme.volume,borderRadius:[3,3,0,0]},
      label:{show:true,position:'inside',color:chartTheme.ink,fontSize:11,
        formatter:({value}) => value == null ? '' : fmt(value)},
      labelLayout:{hideOverlap:true}, tooltip:{valueFormatter:fmt}},
    line(rateTitle,rate,chartTheme.accent,'%','top',1),
  ]}, {notMerge:true});
  resizeVisibleCharts();
}

function renderChannelRates(d, rows) {
  showChannelDataDate(d);
  renderChannelComparison(d, rows);
  const dayLabel = CHANNEL_DAY_LABELS[channelDayMode];
  $('#channelCountryRateScope').textContent = '单量 ≥ 200 的组合 · ' + dayLabel + '时效和妥投率';

  $('#chanCountryBody').innerHTML = (d.byCountry || []).map(r => `
    <tr><td><b>${esc(r.ch)}</b></td><td>${esc(r.ctry || '—')}</td><td>${fmt(r.n)}</td><td>${fmt(r.samples)}</td>
    <td>${measure(channelAvg(r), ' 天')}</td><td>${measure(channelDeliveryRate(r, 2), '%')}</td><td>${measure(channelDeliveryRate(r, 6), '%')}</td></tr>`).join('')
    || blankRow(7, '当前筛选无达到样本量的渠道组合');

}

/* ================= 拆单分析 ================= */
let skuFilters, skuReport, skuSearchTimer, skuJump, skuCompareScope, skuCompareResult, skuComparePanelVisible;
let skuComparePicked = null, skuComparePeriod = 'week';
let skuCompareLegendIndex = 0;
const skuCompareHidden = new Set();
const skuComparePlots = [['skuDomesticQty','domestic',false],['skuDomesticShare','share',true]];
const MAX_SKU_COMPARISON = 5;
const skuProductName = item => item?.name?.trim() || '未命名商品';
const skuView = {mode:'sku', page:1, sort:'shipped', ascending:false, rank:'domestic'};
const skuColumns = [
  ['shipped','出库件数'], ['paidShipped','已付款出库件数'], ['domestic','国内发货件数'],
  ['domesticRate','国内发货占比'], ['orders','ERP 订单'], ['splitRate','拆单率'],
];
const skuLineColumns = [
  ['skus','SKU 数'], ['shipped','出库件数'], ['overseas','海外发货件数'], ['overseasRate','海外发货占比'],
  ['orders','ERP 订单'], ['splits','拆单订单'], ['splitRate','拆单率'],
];
const skuUnmatchedLine = '__unmapped__';
let nativeProductLines;
const skuLineName = key => key === skuUnmatchedLine ? '未匹配品线' : key;

function selectSkuMode(mode) {
  const changesDimension = (skuView.mode === 'product_line') !== (mode === 'product_line');
  if (mode !== skuView.mode) $('#skuResults').hidden = true;
  skuView.mode = mode;
  skuView.page = 1;
  if (changesDimension || skuView.sort === 'skus') {
    skuView.sort = 'shipped';
    skuView.ascending = false;
  }
  const searchLabel = mode === 'product_line' ? '搜索品线' : '搜索 SKU、商品或品类';
  $('#skuSearch').placeholder = searchLabel;
  $('#skuSearch').setAttribute('aria-label', searchLabel);
  $('#skuModes').querySelectorAll('button').forEach(button => {
    button.setAttribute('aria-pressed', String(button.dataset.mode === mode));
  });
}

function setupSkuControls() {
  $('#openSkuSplits').hidden = ME.preview;
  $('#splitShareStatic').hidden = !ME.preview;
  $('#openSkuSplits').onclick = () => {
    skuJump = {...overviewTimingFilters, days:'0', category:''};
    selectSkuMode('sku');
    skuView.sort = 'splitRate';
    skuView.ascending = false;
    skuView.rank = 'splitRate';
    $('#skuRankMode').querySelectorAll('button').forEach(button => setSwitchChoice(button, button.dataset.metric === 'splitRate'));
    $('#skuSearch').value = '';
    showView('sku');
  };
  $('#skuModes').onclick = event => {
    const button = event.target.closest('button[data-mode]');
    if (!button || button.dataset.mode === skuView.mode) return;
    selectSkuMode(button.dataset.mode);
    $('#skuSearch').value = '';
    run(loadSku);
  };
  $('#skuRankMode').onclick = event => {
    const button = event.target.closest('button[data-metric]');
    if (!button) return;
    skuView.rank = button.dataset.metric;
    $('#skuRankMode').querySelectorAll('button').forEach(item => setSwitchChoice(item, item === button));
    if (skuReport) {
      renderSkuRanks(skuReport);
      resizeVisibleCharts();
    }
  };
  $('#skuSearch').oninput = () => {
    clearTimeout(skuSearchTimer);
    skuView.page = 1;
    skuSearchTimer = setTimeout(() => run(loadSku), 250);
  };
  $('#skuColumns').onclick = event => {
    const button = event.target.closest('button[data-sort]');
    if (!button) return;
    skuView.ascending = skuView.sort === button.dataset.sort && !skuView.ascending;
    skuView.sort = button.dataset.sort;
    skuView.page = 1;
    run(loadSku);
  };
  $('#skuBody').onclick = event => {
    const button = event.target.closest('button[data-row]');
    if (button) openSkuRow(skuReport.rows[Number(button.dataset.row)]);
  };
  $('#skuRanks').onclick = event => {
    const button = event.target.closest('button[data-row]');
    if (button) openSkuRow(skuReport.ranks[skuView.rank][Number(button.dataset.row)]);
  };
  $('#skuComparePeriod').onclick = event => {
    const button = event.target.closest('button[data-period]');
    if (!button || button.dataset.period === skuComparePeriod) return;
    skuComparePeriod = button.dataset.period;
    $('#skuComparePeriod').querySelectorAll('button').forEach(item => setSwitchChoice(item,item === button));
    run(loadSkuComparison);
  };
  $('#skuCompareReset').onclick = () => selectSkuComparison(null);
  setupSkuComparePicker();
  new IntersectionObserver(([entry]) => {
    skuComparePanelVisible = entry.isIntersecting;
    if (skuComparePanelVisible) run(loadSkuComparison);
  }, {rootMargin:'220px 0px'}).observe($('#skuComparePanel'));
}

function setupSkuComparePicker() {
  const dialog = $('#skuComparePicker');
  const query = $('#skuCompareQuery');
  const category = $('#skuCompareCategory');
  const sort = $('#skuCompareSort');
  const options = $('#skuCompareOptions');
  const pages = $('#skuComparePager');
  const clear = $('#skuCompareClear');
  const apply = $('#skuCompareApply');
  const draft = new Map();
  let timer, request, categoryChoice = '';

  function updateSelection() {
    $('#skuCompareCount').textContent = '已选 ' + draft.size + ' / ' + MAX_SKU_COMPARISON;
    clear.disabled = apply.disabled = draft.size === 0;
    for (const option of options.querySelectorAll('input')) {
      option.checked = draft.has(option.value);
      option.disabled = !option.checked && draft.size >= MAX_SKU_COMPARISON;
    }
    $('#skuCompareSelected').replaceChildren(...Array.from(draft, ([sku,item]) => {
      const button = el('button', 'btn ghost sm');
      button.type = 'button';
      const name = skuProductName(item);
      button.textContent = name + ' ×';
      button.title = name;
      button.setAttribute('aria-label', '移除 ' + name);
      button.onclick = () => {
        draft.delete(sku);
        updateSelection();
        query.focus();
      };
      return button;
    }));
  }

  async function list(page) {
    if (!dialog.open) return;
    request?.abort();
    const controller = new AbortController();
    request = controller;
    const sortKey = sort.value;
    options.innerHTML = blankRow(3, '正在读取 SKU…');
    pages.replaceChildren();
    for (const [id,key] of [['skuCompareQtyColumn','domestic'],['skuCompareShareColumn','domesticRate']]) {
      $('#' + id).setAttribute('aria-sort', key === sortKey ? 'descending' : 'none');
    }
    try {
      const params = qs({...skuCompareScope.filters, category:category.value,
        mode:'sku', sort:sortKey, q:query.value.trim(), page, size:12});
      const data = await api('/api/sku-analysis?' + params, {signal:controller.signal});
      if (controller.signal.aborted || !dialog.open) return;
      options.innerHTML = data.rows.map((row,index) => `<tr><td>
        <label class="sku-picker-option"><input type="checkbox" data-index="${index}" value="${esc(row.sku)}">
          <span><strong>${esc(row.sku)}</strong><small class="cell-sub">${esc(row.name || '')}</small></span>
        </label></td><td>${fmt(row.domestic)}</td><td>${measure(row.domesticRate,'%')}</td></tr>`).join('') ||
        blankRow(3, '没有匹配的 SKU');
      options.onchange = event => {
        const input = event.target;
        const row = data.rows[Number(input.dataset.index)];
        if (input.checked) draft.set(row.sku, {sku:row.sku,name:row.name});
        else draft.delete(row.sku);
        updateSelection();
      };
      updateSelection();
      if (data.total) pager(pages, data.total, data.page, data.size, list);
    } catch {
      if (controller.signal.aborted || !dialog.open) return;
      options.innerHTML = blankRow(3, 'SKU 列表暂时无法载入。');
      const retry = el('button','btn ghost sm','重试');
      retry.onclick = () => list(page);
      pages.append(retry);
    }
  }

  $('#skuComparePick').onclick = () => {
    if (!skuCompareScope) return;
    const {filters,report} = skuCompareScope;
    draft.clear();
    for (const item of skuComparePicked || report.compareSkus) draft.set(item.sku,item);
    category.disabled = Boolean(filters.category);
    category.replaceChildren(...(filters.category ? [new Option(filters.category,filters.category)] :
      [new Option('全部品类',''), ...report.categories.map(name => new Option(name,name))]));
    category.value = filters.category || (report.categories.includes(categoryChoice) ? categoryChoice : '');
    dialog.showModal();
    updateSelection();
    void list(1);
  };
  query.oninput = () => {
    clearTimeout(timer);
    request?.abort();
    timer = setTimeout(() => list(1), 200);
  };
  sort.onchange = () => {
    clearTimeout(timer);
    void list(1);
  };
  category.onchange = () => {
    categoryChoice = category.value;
    clearTimeout(timer);
    void list(1);
  };
  clear.onclick = () => {
    draft.clear();
    updateSelection();
    query.focus();
  };
  apply.onclick = () => {
    dialog.close();
    selectSkuComparison([...draft.values()]);
  };
  dialog.addEventListener('close', () => {
    clearTimeout(timer);
    request?.abort();
  });
}

function setSkuClassification(key, name) {
  const control = skuFilters[key];
  if (name && ![...control.options].some(option => option.value === name)) control.add(new Option(name,name));
  control.value = name || '';
}

function syncSkuDateFilters() {
  updateDateOptions(skuFilters,skuFilters.date_basis.value);
}

function skuReportPath(filters) {
  const {mode, page, sort, ascending} = skuView;
  return reportPath('/api/sku-analysis?' + qs({
    ...filters, mode, sort, ascending:String(ascending), q:$('#skuSearch').value.trim(), page
  }));
}

async function fetchSkuLines(path, options, force, current) {
  if (nativeProductLines !== false) {
    try {
      const record = await fetchReport(path, options, force);
      nativeProductLines = true;
      return record;
    } catch (error) {
      const unsupported = error.status === 422 && Array.isArray(error.detail) &&
        error.detail.some(item => item.loc?.join('.') === 'query.mode' &&
          ['literal_error','type_error.enum'].includes(item.type));
      if (!unsupported) throw error;
      nativeProductLines = false;
    }
  }
  const url = new URL(path, location.origin);
  const params = url.searchParams;
  const query = (params.get('q') || '').trim().toLowerCase();
  const sort = params.get('sort') || 'shipped';
  const ascending = params.get('ascending') === 'true';
  const pageWanted = Number(params.get('page')) || 1;
  const selected = params.get('product_line') || '';
  for (const [key,value] of Object.entries({mode:'sku', sort:'shipped', ascending:'false', page:'1', size:'1', q:''})) {
    params.set(key, value);
  }
  const summaryPath = () => reportPath(url.pathname + '?' + params.toString());
  const total = await fetchReport(summaryPath(), options, force);
  const report = total.data;
  const names = report.productLines.filter(name => (!selected || name === selected) && name.toLowerCase().includes(query));
  const withShare = stats => stats && ({...stats, overseasRate: stats.shipped ? 100 * stats.overseas / stats.shipped : null});
  const comparison = [];
  let oldest = total.at;
  // Each filtered summary deduplicates orders on the server. The overall summary is queried separately.
  for (const name of names) {
    if (!current()) break;
    params.set('product_line', name);
    const record = selected === name ? total : await fetchReport(summaryPath(), options, force);
    if (record.revision !== total.revision || record.data.start !== report.start || record.data.end !== report.end) {
      throw new Error('数据版本已更新，请重新加载品线分析。');
    }
    oldest = Math.min(oldest, record.at);
    if (record.data.summary?.shipped) comparison.push({...withShare(record.data.summary), productLine:name});
  }
  comparison.sort((a,b) => b.shipped - a.shipped || a.productLine.localeCompare(b.productLine));
  const sorted = [...comparison].sort((a,b) => {
    if (a[sort] == null || b[sort] == null) return Number(a[sort] == null) - Number(b[sort] == null);
    return (a[sort] - b[sort]) * (ascending ? 1 : -1);
  });
  const size = 20, page = Math.min(pageWanted, Math.max(1, Math.ceil(sorted.length / size)));
  return {at:oldest, revision:total.revision, data:{...report, summary:withShare(report.summary), comparison,
    matchedOnly:true, rows:sorted.slice((page-1)*size, page*size), total:sorted.length, page, size}};
}

async function loadSku() {
  acceptUpdate();
  const status = $('#skuStatus');
  try {
    if (!skuFilters) {
      if (!skuJump && !defaultFilterPreset('sku')) {
        fetchReport(skuReportPath({days:'0', date_basis:DEFAULT_DATE_BASIS})).catch(() => {});
      }
      loadChartLibrary().catch(() => {});
      await loadMeta();
      if (VIEW !== 'sku') return;
      if (!skuFilters) {
        const host = $('#skuFilters');
        skuFilters = makeFilters(host, [
          ...commonDateFilters(quickDateFilter('days')),
          {type:'select', key:'category', label:'品类', defaultLabel:'品类：全部', options:[]},
          {type:'select', key:'product_line', label:'品线', defaultLabel:'品线：全部', options:[]},
        ], () => { syncSkuDateFilters(); skuView.page = 1; scheduleReport('sku',loadSku); });
        skuFilters._info.hidden = true;
        attachFilterPresets('sku','拆单分析',host,skuFilters,{
          onApply:() => { syncSkuDateFilters(); skuView.page = 1; scheduleReport('sku',loadSku); },
          readExtra:() => ({skuCategory:skuFilters.category.value}),
          writeExtra:({filters,skuCategory}) => {
            setSkuClassification('category',skuCategory);
            setSkuClassification('product_line',filters.product_line);
          },
        });
      }
    }
    if (VIEW !== 'sku') return;
    if (skuJump) {
      applySavedFilters(skuFilters,skuJump,{date_basis:DEFAULT_DATE_BASIS,days:'0'});
      skuJump = null;
      syncFilterPreset(skuFilters);
    }
    syncSkuDateFilters();
    if (!skuFilters.validate()) return;
    const {mode} = skuView;
    const filters = readDateFilters(skuFilters);
    if (filters.days === 'custom') delete filters.days;
    const oldVisible = !$('#skuResults').hidden;
    if (!oldVisible) {
      status.hidden = false;
      status.textContent = mode === 'product_line' ? '正在读取品线数据…' : '正在读取 SKU 数据…';
    }
    return await presentReport('sku', skuReportPath(filters), report => {
      if (VIEW === 'sku' && mode === skuView.mode) renderSku(report, mode, filters);
    }, {}, {oldVisible, read:mode === 'product_line' ? fetchSkuLines : fetchReport});
  } catch {
    if (VIEW !== 'sku') return;
    const retry = el('button','btn ghost sm','重试');
    retry.onclick = () => run(loadSku);
    status.hidden = false;
    status.replaceChildren(skuView.mode === 'product_line' ? '品线数据暂时无法载入。 ' : 'SKU 数据暂时无法载入。 ', retry);
  }
}

function renderSku(report, mode, filters) {
  skuReport = report;
  skuView.page = report.page;
  const inCategory = mode === 'category';
  const inProductLine = mode === 'product_line';
  const category = skuFilters.category.value;
  const productLine = skuFilters.product_line.value;
  skuFilters.category.replaceChildren(new Option('品类：全部', ''), ...report.categories.map(name => new Option(name,name)));
  skuFilters.product_line.replaceChildren(new Option('品线：全部', ''), ...(report.productLines || []).map(name => new Option(name,name)));
  if (nativeProductLines) skuFilters.product_line.add(new Option(skuLineName(skuUnmatchedLine), skuUnmatchedLine));
  setSkuClassification('category',category);
  setSkuClassification('product_line',productLine);
  $('#skuPageRange').textContent = report.start ? report.start + ' 至 ' + report.end : '';
  const empty = Boolean(category || productLine) && !report.summary?.shipped;
  $('#skuStatus').hidden = !empty;
  $('#skuStatus').textContent = empty ? '当前筛选无符合条件的出库记录' : '';
  $('#skuResults').hidden = false;
  const stats = report.summary || {};
  const indicators = inProductLine ? [
    ['出库件数', fmt(stats.shipped ?? 0), '', 'box', 'blue'],
    ['海外发货占比', measure(stats.overseasRate, '%'), '', 'warehouse', 'blue'],
    ['拆单订单', fmt(stats.splits ?? 0), '', 'layers', 'green'],
    ['拆单率', measure(stats.splitRate, '%'), '', 'chart', 'green'],
  ] : [
    ['出库件数', fmt(stats.shipped ?? 0), '', 'box', 'blue'],
    ['国内发货占比', measure(stats.domesticRate, '%'), '', 'warehouse', 'blue'],
    ['拆单率', measure(stats.splitRate, '%'), '', 'layers', 'green'],
    ['库存周转', '—', '缺少日库存快照', 'clock', 'blue'],
  ];
  $('#skuKpis').innerHTML = indicators.map(row => metricCard(...row)).join('');
  $('#skuOverview').hidden = inProductLine;
  $('#skuComparePanel').hidden = inProductLine;
  $('#skuLineOverview').hidden = !inProductLine;
  $('#skuLineDefinition').hidden = !inProductLine;
  $('#skuLineCoverage').hidden = !inProductLine || !report.matchedOnly;
  $('#skuRankTitle').textContent = inCategory ? '重点品类' : '重点 SKU';
  $('#skuTableTitle').textContent = inProductLine ? '品线明细' : inCategory ? '品类明细' : 'SKU 明细';
  const columns = inProductLine ? skuLineColumns : inCategory ? [['skus','SKU 数'], ...skuColumns] : skuColumns;
  $('#skuColumns').innerHTML = '<tr><th scope="col">' + (inProductLine ? '品线' : inCategory ? '品类' : 'SKU / 商品') + '</th>' +
    columns.map(([key,label]) => {
      const selected = skuView.sort === key;
      return `<th scope="col"${selected ? ' aria-sort="' + (skuView.ascending ? 'ascending' : 'descending') + '"' : ''}>
        <button type="button" class="order-link" data-sort="${key}">${label}${selected ? (skuView.ascending ? ' ↑' : ' ↓') : ''}</button></th>`;
    }).join('') + (inProductLine ? '' : '<th scope="col">周转天数</th>') + '</tr>';
  $('#skuBody').innerHTML = report.rows.map((row,index) => `<tr><td>
    <button type="button" class="order-link" data-row="${index}">${esc(inProductLine ? skuLineName(row.productLine) : row.sku || row.category)}</button>
    ${row.sku ? `<small class="cell-sub">${esc(row.name || row.category)}</small>` : ''}</td>
    ${columns.map(([key]) => `<td>${key.endsWith('Rate') ? measure(row[key],'%') : fmt(row[key])}</td>`).join('')}
    ${inProductLine ? '' : '<td>—</td>'}</tr>`).join('') || blankRow(columns.length + (inProductLine ? 1 : 2), '当前筛选无匹配记录');
  pager($('#skuPager'), report.total, report.page, report.size, page => { skuView.page = page; run(loadSku); });
  if (inProductLine) {
    $('#skuLineEmpty').hidden = Boolean(report.comparison.length);
    $('#skuLineChart').hidden = !report.comparison.length;
    void drawSkuLineChart(report);
    return;
  }
  renderSkuRanks(report);
  void drawSkuTrend(report);
  const scopeKey = reportPath('/?' + qs(filters));
  if (skuCompareScope?.key !== scopeKey) {
    skuComparePicked = null;
    skuCompareResult = null;
    resetSkuCompareLegend();
    $('#skuCompareCharts').hidden = $('#skuCompareWrap').hidden = true;
    $('#skuCompareNote').textContent = '正在准备当前筛选的 SKU 对比…';
  }
  skuCompareScope = {key:scopeKey, filters, report};
  if (skuComparePanelVisible) run(loadSkuComparison);
}

function renderSkuRanks(report) {
  const rows = report.ranks[skuView.rank] || [];
  const maximum = skuView.rank === 'splitRate' ? 100 : rows[0]?.[skuView.rank] || 1;
  const host = $('#skuRanks');
  const scrollable = skuView.mode === 'sku' && rows.length > 8;
  host.classList.toggle('sku-ranks-scroll', scrollable);
  if (scrollable) host.tabIndex = 0;
  else host.removeAttribute('tabindex');
  host.innerHTML = rows.length ? `<ol class="rank-list">${rows.map((row,index) => {
    const value = row[skuView.rank];
    const label = esc(row.sku || row.category);
    return `<li><button type="button" class="sku-rank-row" data-row="${index}">
      <span class="sku-rank-label"><span class="rank-name" title="${label}">${label}</span>
        ${row.sku && row.name ? `<small class="rank-name" title="${esc(row.name)}">${esc(row.name)}</small>` : ''}</span>
      <span class="rank-track" aria-hidden="true"><span style="width:${value * 100 / maximum}%"></span></span>
      <strong>${skuView.rank === 'splitRate' ? measure(value,'%') : fmt(value)}</strong>
    </button></li>`;
  }).join('')}</ol>` : '<p class="tip rank-empty">当前筛选无可排名数据</p>';
  host.scrollTop = 0;
}

function openSkuRow(row) {
  if (!row) return;
  if (row.productLine) {
    selectSkuMode('sku');
    setSkuClassification('product_line', row.productLine);
    $('#skuSearch').value = '';
    syncFilterPreset(skuFilters);
    run(loadSku);
    return;
  }
  if (!row.sku) {
    selectSkuMode('sku');
    skuFilters.category.value = row.category;
    $('#skuSearch').value = '';
    run(loadSku);
    return;
  }
  $('#skuDetailTitle').textContent = row.sku;
  const metrics = [['商品', row.name || '—'],['品类',row.category],
    ['国内 / 海外发货',fmt(row.domestic) + ' / ' + fmt(row.overseas) + ' 件'],
    ['拆单订单 / 有效订单',fmt(row.splits) + ' / ' + fmt(row.orders) + ' 单'],
    ['库存周转','缺少日库存快照']];
  $('#skuDetailBody').replaceChildren(...metrics.map(([label,value]) => {
    const line = el('div');
    const term = el('dt'), description = el('dd');
    term.textContent = label;
    description.textContent = value || '—';
    line.append(term, description);
    return line;
  }));
  $('#skuCompareAdd').onclick = () => {
    $('#skuDetail').close();
    const panel = $('#skuComparePanel');
    panel.style.scrollMarginTop = ($('.masthead').offsetHeight + 16) + 'px';
    panel.scrollIntoView({block:'start'});
    selectSkuComparison([{sku:row.sku,name:row.name}]);
  };
  $('#skuDetail').showModal();
}

function resetSkuCompareLegend() {
  skuCompareHidden.clear();
  skuCompareLegendIndex = 0;
}

function selectSkuComparison(items) {
  skuComparePicked = items;
  resetSkuCompareLegend();
  run(() => loadSkuComparison(true));
}

async function loadSkuComparison(redraw = false) {
  if (VIEW !== 'sku' || skuView.mode === 'product_line' || !skuCompareScope) return;
  const {filters, report, key} = skuCompareScope;
  const items = skuComparePicked || report.compareSkus || [];
  $('#skuCompareReset').hidden = !skuComparePicked;
  $('#skuComparePick span').textContent = items.length ? '选择 SKU（' + items.length + '）' : '选择 SKU';
  const note = $('#skuCompareNote');
  if (!items.length || !report.end) {
    $('#skuCompareCharts').hidden = $('#skuCompareWrap').hidden = true;
    note.textContent = '当前筛选没有可比较的 SKU';
    return;
  }
  const {days, category, ...scope} = filters;
  if (Number(days) > 0 && !scope.start) scope.start = report.start;
  const period = skuComparePeriod;
  const path = reportPath('/api/sku-analysis/trends?' + qs({...scope,sku:items.map(item => item.sku), through:report.end,period}));
  const previous = skuCompareResult;
  if (previous?.path === path && previous?.key === key && reportFresh(reportRecord(path))) {
    if (redraw) void drawSkuComparison(previous);
    return;
  }
  note.textContent = '正在读取 SKU 环比…';
  try {
    await presentReport('skuCompare',path,data => {
      if (VIEW !== 'sku' || skuView.mode === 'product_line' || skuCompareScope?.key !== key || skuComparePeriod !== period ||
          (skuComparePicked || skuCompareScope.report.compareSkus).map(item => item.sku).join() !== items.map(item => item.sku).join()) return;
      skuCompareResult = {path,key,period,items,data,basis:filters.date_basis};
      renderSkuComparison(skuCompareResult);
    },{}, {oldVisible:Boolean(previous)});
  } catch {
    if (VIEW === 'sku' && skuCompareScope?.key === key && skuComparePeriod === period) {
      const retry = el('button','btn ghost sm','重试');
      retry.onclick = () => run(loadSkuComparison);
      note.replaceChildren('SKU 环比暂时无法载入。 ',retry);
    }
  }
}

function renderSkuComparison(result) {
  const {period,items,data,basis} = result;
  const label = value => period === 'month' ? value.slice(0,7) : value;
  const [prior,current] = data.complete.slice(-2);
  const next = prior && new Date(prior + 'T00:00:00Z');
  if (next) {
    if (period === 'week') next.setUTCDate(next.getUTCDate() + 7);
    else next.setUTCMonth(next.getUTCMonth() + 1);
  }
  const comparable = Boolean(next && current === next.toISOString().slice(0,10));
  const names = new Map(items.map(item => [item.sku,skuProductName(item)]));
  const context = '按' + dateBasisLabel[basis || DEFAULT_DATE_BASIS] + '归组';
  $('#skuCompareNote').textContent = comparable ?
    context + ' · 完整周期 ' + label(prior) + ' 与 ' + label(current) + (period === 'week' ? ' 起（周日）' : '') + ' · * 部分周期' :
    context + ' · ' + (prior ? '最新完整周期缺少相邻上期' : '筛选范围内完整周期不足两个') +
      (data.periods.length > data.complete.length ? ' · * 部分周期' : '');
  $('#skuCompareCharts').hidden = !data.series.length;
  $('#skuCompareWrap').hidden = !comparable;
  const prevIdx = data.periods.indexOf(prior), currIdx = data.periods.indexOf(current);
  const signValue = (value, format, suffix = '') => value == null ? '—' : (value > 0 ? '+' : '') + format(value) + suffix;
  $('#skuCompareBody').innerHTML = comparable ? data.series.map(row => {
    const before = row.values[prevIdx], after = row.values[currIdx];
    const delta = after.domestic - before.domestic;
    const ratio = before.domestic ? 100 * delta / before.domestic : null;
    const share = before.total && after.total ? 100 * (after.domestic / after.total - before.domestic / before.total) : null;
    return `<tr><th scope="row">${esc(names.get(row.sku) || '未命名商品')}</th>
      <td>${fmt(before.domestic)}</td><td>${fmt(after.domestic)}</td><td>${signValue(delta,fmt)}</td><td>${signValue(ratio,fmt1,'%')}</td>
      <td>${measure(before.share,'%')}</td><td>${measure(after.share,'%')}</td><td>${signValue(share,fmt1,' 个百分点')}</td></tr>`;
  }).join('') : '';
  void drawSkuComparison(result);
}

function skuCompareChart(id) {
  if (charts[id]) return charts[id];
  const chart = initChart(id);
  const [peerId] = skuComparePlots.find(([plotId]) => plotId !== id);
  chart.on('legendselectchanged', ({name,selected}) => {
    const visible = selected[name];
    if (visible) skuCompareHidden.delete(name);
    else skuCompareHidden.add(name);
    charts[peerId]?.dispatchAction({type:visible ? 'legendSelect' : 'legendUnSelect',name}, {silent:true});
  });
  chart.on('legendscroll', ({scrollDataIndex}) => {
    skuCompareLegendIndex = scrollDataIndex;
    charts[peerId]?.dispatchAction({type:'legendScroll',scrollDataIndex}, {silent:true});
  });
  return chart;
}

async function drawSkuComparison(result) {
  try { await loadChartLibrary(); } catch { return; }
  if (VIEW !== 'sku' || skuView.mode === 'product_line' || result !== skuCompareResult || $('#skuCompareCharts').hidden) return;
  const {data,period,items} = result;
  const names = new Map(items.map(item => [item.sku,skuProductName(item)]));
  const colors = [chartTheme.accent,'#577a9a','#9b744d','#7e6687','#66736c'];
  const x = data.periods.map(date => (period === 'month' ? date.slice(0,7) : date.slice(5)) + (data.complete.includes(date) ? '' : '*'));
  const selected = Object.fromEntries(data.series.map(({sku}) => [sku,!skuCompareHidden.has(sku)]));
  for (const [id,key,isShare] of skuComparePlots) {
    const values = data.series.map(row => row.values.map(point => point[key]));
    const scale = isShare ? 100 : Math.max(1,...values.flat().filter(value => value != null));
    const chart = skuCompareChart(id);
    chart.resize();
    chart.setOption({
      animation:chartMotion, animationDuration:220,
      grid:{left:12,right:20,top:48,bottom:20,containLabel:true},
      color:colors, legend:{top:4,type:'scroll',selected,scrollDataIndex:skuCompareLegendIndex,
        formatter:sku => names.get(sku),textStyle:{color:chartTheme.muted}},
      tooltip:{...chartTip,trigger:'axis',formatter:points => [
        esc(points[0]?.axisValueLabel || ''),
        ...points.map(point => point.marker + esc(names.get(point.seriesName)) + '　' +
          (isShare ? measure(point.value,'%') : fmt(point.value) + ' 件')),
      ].join('<br>')},
      xAxis:{type:'category',data:x,axisLabel:{color:chartTheme.muted},axisTick:{show:false}},
      yAxis:{type:'value',min:0,...(isShare ? {max:100} : {}),
        axisLabel:{formatter:isShare ? '{value}%' : compactCount,color:chartTheme.muted},splitLine:{lineStyle:{color:chartTheme.grid}}},
      series:data.series.map((row,index) => ({
        name:row.sku,type:'line',smooth:0.25,symbol:'circle',symbolSize:6,
        data:values[index].map((value,pointIndex) => {
          if (value == null) return null;
          const labelBelow = value > scale * 0.12 && values.some((other,otherIndex) => {
            const neighbor = other[pointIndex];
            return neighbor != null && ((neighbor > value && neighbor - value < scale * 0.2) ||
              (neighbor === value && otherIndex < index));
          });
          return {value,label:{position:labelBelow ? 'bottom' : 'top'}};
        }),connectNulls:false,
        label:{show:true,distance:6,fontSize:11,color:colors[index],
          formatter:({value}) => value == null ? '' : isShare ? measure(value,'%') : fmt(value)},
        labelLayout:{hideOverlap:true},
      })),
    },{notMerge:true});
  }
}

async function drawSkuLineChart(report) {
  if (!report.comparison.length) return;
  try { await loadChartLibrary(); } catch { return; }
  if (VIEW !== 'sku' || skuView.mode !== 'product_line' || skuReport !== report) return;
  const host = $('#skuLineChart');
  const rows = report.comparison;
  host.style.height = Math.max(190, rows.length * 44 + 56) + 'px';
  const chart = initChart('skuLineChart');
  chart.resize();
  const labels = [['海外发货占比','overseasRate',chartTheme.accent],
                  ['拆单率','splitRate',themeColor('--signal-amber')]];
  chart.setOption({
    animation:chartMotion, animationDuration:220,
    grid:{left:8,right:44,top:34,bottom:6,containLabel:true},
    legend:{top:0,textStyle:{color:chartTheme.muted}},
    tooltip:{...chartTip,trigger:'axis',formatter:points => {
      const row = rows[points[0]?.dataIndex];
      if (!row) return '';
      return [esc(skuLineName(row.productLine)),
        `海外发货占比　<b>${measure(row.overseasRate,'%')}</b>（${fmt(row.overseas)} / ${fmt(row.shipped)} 件）`,
        `拆单率　<b>${measure(row.splitRate,'%')}</b>（${fmt(row.splits)} / ${fmt(row.orders)} 单）`,
      ].join('<br>');
    }},
    xAxis:{type:'value',min:0,max:100,axisLabel:{formatter:'{value}%',color:chartTheme.muted},
      splitLine:{lineStyle:{color:chartTheme.grid}}},
    yAxis:{type:'category',inverse:true,data:rows.map(row => skuLineName(row.productLine)),
      axisLine:{show:false},axisTick:{show:false},axisLabel:{color:chartTheme.ink,width:104,overflow:'truncate'}},
    series:labels.map(([name,key,color]) => ({name,type:'bar',barMaxWidth:12,itemStyle:{color},
      data:rows.map(row => row[key]),label:{show:true,position:'right',color:chartTheme.ink,
        formatter:({value}) => value == null ? '' : measure(value,'%')},
    })),
  }, {notMerge:true});
}

async function drawSkuTrend(report) {
  try { await loadChartLibrary(); } catch { return; }
  if (VIEW !== 'sku' || skuView.mode === 'product_line' || skuReport !== report || !report.weekly) return;
  const chart = initChart('skuTrend');
  chart.resize();
  const fields = [['国内发货','domestic',chartTheme.accent], ['海外发货','overseas',chartTheme.volume]];
  if (report.weekly.some(row => row.unknown)) fields.push(['未归类仓','unknown','#bbb']);
  const splitColor = themeColor('--signal-amber');
  const rates = report.weekly.map(row => row.splitRate ?? null);
  const rateMax = Math.min(100, Math.max(10, Math.ceil((Math.max(0, ...rates) + 1) / 5) * 5));
  chart.setOption({
    animation:chartMotion, animationDuration:220, animationDurationUpdate:160,
    grid:{left:8,right:12,top:40,bottom:8,containLabel:true},
    legend:{top:0,textStyle:{color:chartTheme.muted}},
    tooltip:{...chartTip,trigger:'axis',formatter:points => {
      const row = report.weekly[points[0]?.dataIndex];
      if (!row) return '';
      const end = new Date(row.week + 'T00:00:00Z');
      end.setUTCDate(end.getUTCDate() + 6);
      return [
        esc(row.week + ' 至 ' + end.toISOString().slice(0,10)),
        ...points.map(point => point.marker + esc(point.seriesName) + '　<b>' +
          (point.seriesType === 'line' ? measure(point.value,'%') : fmt(point.value) + ' 件') + '</b>'),
        '本周筛选合计　<b>' + fmt(row.domestic + row.overseas + row.unknown) + ' 件</b>',
        ...(row.packaging ? ['其中包材半成品　<b>' + fmt(row.packaging) + ' 件</b>'] : []),
      ].join('<br>');
    }},
    xAxis:{type:'category',data:report.weekly.map(row => (row.week < report.start ? report.start : row.week).slice(5)),
      axisLabel:{color:chartTheme.muted},axisTick:{show:false}},
    yAxis:[
      {type:'value',axisLabel:{formatter:compactCount,color:chartTheme.muted},splitLine:{lineStyle:{color:chartTheme.grid}}},
      {type:'value',min:0,max:rateMax,axisLabel:{formatter:'{value}%',color:splitColor},splitLine:{show:false}},
    ],
    series:[
      ...fields.map(([name,key,color]) => ({name,type:'bar',stack:'shipped',barMaxWidth:44,
        itemStyle:{color},data:report.weekly.map(row => row[key])})),
      {name:'拆单率',type:'line',yAxisIndex:1,smooth:true,connectNulls:false,data:rates,symbol:'circle',symbolSize:6,
        itemStyle:{color:splitColor},lineStyle:{color:splitColor,width:2},z:4,
        label:{show:true,position:'top',color:splitColor,formatter:({value}) => value == null ? '' : measure(value,'%')},
        labelLayout:{hideOverlap:true}},
    ],
  }, {notMerge:true});
}

/* ================= 特殊轨迹监控 ================= */

let trajectorySettings;
let editingTrackRule = null;
let exceptionFilters;
let exceptionRows = [];
let exceptionDateRange;
let exceptionPage = 1, exceptionPageSize = 40;
let exceptionSearchTimer;
const trajectoryPath = '/api/channel-track-rules';
let trajectorySettingsRead;
const trajectoryWeekdays = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const readTrackWords = value => value.split(/\r?\n/).map(word => word.trim()).filter(Boolean);
const eventWallClock = value => value ? value.replace('T', ' ').slice(0, 16) + ' ' + value.slice(-6) : '—';

function renderTrackRuleOptions() {
  const select = $('#trackExceptionRule');
  const current = select.value;
  select.replaceChildren(new Option('全部规则', ''), ...trajectorySettings.rules.filter(rule => rule.enabled)
    .map(rule => new Option(rule.name, rule.key)));
  select.value = current;
  if (select.selectedIndex < 0) select.value = '';
}

function loadTrajectorySettings() {
  if (trajectorySettings) return Promise.resolve(trajectorySettings);
  if (!trajectorySettingsRead) {
    trajectorySettingsRead = api(trajectoryPath).then(settings => {
      trajectorySettings ||= settings;
      renderTrackRuleOptions();
      renderTrackRuleCards([]);
      return trajectorySettings;
    }).finally(() => { trajectorySettingsRead = null; });
  }
  return trajectorySettingsRead;
}

function renderTrackRuleCards(counts) {
  const byRule = new Map(counts.map(summary => [summary.rule, summary]));
  $('#trackRuleCards').innerHTML = trajectorySettings.rules.map(rule => {
    const stat = byRule.get(rule.key);
    const start = rule.anchor === 'shipped' ? '签出' : rule.start.join(' / ');
    return `<article class="trajectory-rule">
      <div class="ct"><h3>${esc(rule.name)}</h3><span class="badge ${rule.enabled ? 'ok' : 'gray'}">
        ${rule.enabled ? '已启用' : '已停用'}</span></div>
      <p><b>${esc(rule.channels.join('、'))}</b></p>
      <p class="tip">${esc(start)} → ${esc(rule.end.join(' / '))}</p>
      <p class="tip">${esc(rule.note)}</p>
      ${stat ? `<div class="trajectory-counts">
        <span><b>${fmt(stat.late)}</b> 节点超时</span><span><b>${fmt(stat.missing)}</b> 超时未见节点</span>
        <span><b>${fmt(stat.unverified)}</b> 待轨迹核对</span>
        ${stat.unknown_clock ? `<span><b>${fmt(stat.unknown_clock)}</b> 时区待确认</span>` : ''}</div>` : ''}
      ${can('configure') ? `<button type="button" class="btn ghost sm" data-edit-track-rule="${esc(rule.key)}">编辑规则</button>` : ''}
    </article>`;
  }).join('') || '<p class="tip">暂无规则</p>';
}

async function loadTrackExceptions(page = 1, size = exceptionPageSize) {
  acceptUpdate();
  if (!exceptionDateRange.validate()) {
    return;
  }
  const status = $('#trackExceptionStatus');
  status.textContent = '正在核对轨迹…';
  let data;
  try {
    if (!exceptionFilters) {
      exceptionFilters = {days:$('#trackExceptionDays'), rule:$('#trackExceptionRule'),
        state:$('#trackExceptionState'), q:$('#trackExceptionSearch'), ...exceptionDateRange.fields};
    }
    const filters = {...readDateFilters(exceptionFilters), q:exceptionFilters.q.value.trim()};
    if (filters.days === 'custom') delete filters.days;
    const endpoint = '/api/channel-track-exceptions?';
    const path = endpoint + qs(filters, page, size);
    [data] = await Promise.all([
      latest('trackExceptions', path, {signal: AbortSignal.timeout(45_000)}),
      loadTrajectorySettings(),
    ]);
  } catch (error) {
    if (VIEW === 'track' && trackMode === 'special-tracking') {
      status.textContent = error.name === 'TimeoutError' ? '轨迹核对超时，请重试或缩小日期范围。' : error.message;
      exceptionRows = [];
      $('#trackExceptionBody').innerHTML = blankRow(6, '未能读取命中清单，请点击刷新');
      $('#trackExceptionPager').replaceChildren();
    }
    return;
  }
  if (!data || VIEW !== 'track' || trackMode !== 'special-tracking') return;
  const lastPage = Math.max(1, Math.ceil(data.total / data.size));
  if (data.page > lastPage) return loadTrackExceptions(lastPage, data.size);
  exceptionPage = data.page;
  exceptionPageSize = data.size;
  exceptionRows = data.rows;
  renderTrackRuleCards(data.counts);
  const dateRange = data.from && data.through ? `出库 ${data.from} 至 ${data.through}` :
    data.from ? `出库自 ${data.from} 起` : data.through ? `出库截至 ${data.through}` : '全部出库日期';
  status.textContent = `${dateRange} · 截至 ${syncTime(data.asof)} · 共 ${fmt(data.total)} 条`;
  $('#trackExceptionBody').innerHTML = data.rows.map(row => `<tr>
    <td>${orderButton(row.order_no, row.waybill)}</td>
    <td><b>${esc(row.name)}</b><small class="cell-sub"><span class="badge ${row.state === 'late' ? 'h' : 'purple'}">
      ${row.state === 'late' ? '节点超时' : '超时未见节点'}</span></small></td>
    <td>${esc([row.warehouse, row.site].filter(Boolean).join(' · ') || '—')}
      <small class="cell-sub">${esc(row.channel || row.lastmile || '—')}</small></td>
    <td class="mono">${esc(eventWallClock(row.anchor_at))}<small class="cell-sub">${esc(row.anchor_text)}</small></td>
    <td class="mono">${esc(row.deadline.replace('T', ' ').slice(0, 19))}<small class="cell-sub">${esc(row.deadline.slice(-6))}</small></td>
    <td class="mono">${esc(eventWallClock(row.event_at))}<small class="cell-sub">${row.event_text ? esc(row.event_text) :
      `最近核对 ${esc(syncTime(row.checked_at))}`}</small></td></tr>`).join('') || blankRow(6, '没有符合条件的轨迹异常');
  pager($('#trackExceptionPager'), data.total, data.page, data.size, next => run(() => loadTrackExceptions(next)), {
    sizes:[20, 40, 100], changeSize:n => run(() => loadTrackExceptions(1, n)),
  });
}

function addTrackRuleSite(site = {name: '', warehouses: [], cutoff: '14:30'}) {
  const row = el('div', 'track-rule-site', `
    <label>地点<input data-site="name" value="${esc(site.name)}" maxlength="70" required></label>
    <label>仓库代码<input data-site="warehouses" value="${esc(site.warehouses.join(', '))}" placeholder="用逗号分隔"></label>
    <label>截单时间<input type="time" data-site="cutoff" value="${esc(site.cutoff)}" required></label>
    <button type="button" class="btn ghost sm" aria-label="移除地点">移除</button>`);
  row.lastElementChild.onclick = () => row.remove();
  $('#trackRuleSites').append(row);
}

function refreshTrackRuleForm() {
  const form = $('#trackRuleForm');
  const event = form.elements.anchor.value === 'event';
  $('#trackRuleStart').hidden = !event;
  form.elements.start.required = event;
  $('#trackRuleSiteFields').hidden = event;
  $('#trackRuleSites').querySelectorAll('input').forEach(input => { input.disabled = event; });
  $('#trackRuleBeforeTitle').textContent = event ? '起始后第几天' : '截单前';
  $('#trackRuleAfterTitle').hidden = event;
  $('#trackRuleSchedule').querySelectorAll('[data-after]').forEach(cell => { cell.hidden = event; });
  const options = META.filterOptions[{lastmile: 'lastmile', current: 'channel', group: 'channel_group'}[form.elements.scope.value]] || [];
  $('#trackRuleChannelPick').replaceChildren(new Option('选择渠道…', ''), ...options.map(row => new Option(row.t, row.v)));
}

async function openTrackRule(key) {
  if (!can('configure')) return;
  await loadMeta();
  if (!trajectorySettings) trajectorySettings = await api(trajectoryPath);
  const rule = trajectorySettings.rules.find(row => row.key === key);
  editingTrackRule = rule?.key || null;
  const form = $('#trackRuleForm');
  form.reset();
  $('#trackRuleError').textContent = '';
  $('#trackRuleFormTitle').textContent = rule ? `编辑规则 · ${rule.name}` : '新增轨迹异常规则';
  $('#trackRuleRemove').hidden = !rule;
  if (rule) {
    for (const name of ['name', 'scope', 'anchor', 'carrier', 'note']) form.elements[name].value = rule[name] ?? '';
    for (const name of ['channels', 'start', 'end']) form.elements[name].value = rule[name].join('\n');
    form.elements.enabled.checked = rule.enabled;
  }
  $('#trackRuleSites').replaceChildren();
  (rule?.sites?.length ? rule.sites : [undefined]).forEach(addTrackRuleSite);
  $('#trackRuleSchedule').innerHTML = trajectoryWeekdays.map((day, index) => `<tr>
    <th scope="row">${day}</th><td><input type="number" min="0" max="14" value="${rule?.before[index] ?? ''}"
      data-slot="before" aria-label="${day} 截单前或起始后"></td>
    <td data-after><input type="number" min="0" max="14" value="${rule?.after?.[index] ?? ''}"
      data-slot="after" aria-label="${day} 截单时及之后"></td></tr>`).join('');
  refreshTrackRuleForm();
  $('#trackRuleDialog').showModal();
}

async function saveTrackRule(remove) {
  if (!can('configure')) return;
  const form = $('#trackRuleForm');
  const {elements} = form;
  let items = trajectorySettings.rules.filter(rule => rule.key !== editingTrackRule);
  if (!remove) {
    const shipped = elements.anchor.value === 'shipped';
    const value = name => elements[name].value.trim();
    const schedule = slot => [...$('#trackRuleSchedule').querySelectorAll(`[data-slot="${slot}"]`)]
      .map(input => input.value === '' ? null : Number(input.value));
    const sites = [...$('#trackRuleSites').children].map(row => ({
      name: row.querySelector('[data-site=name]').value.trim(),
      warehouses: row.querySelector('[data-site=warehouses]').value.split(/[,，\s]+/).filter(Boolean),
      cutoff: row.querySelector('[data-site=cutoff]').value,
    }));
    const rule = {key: editingTrackRule || crypto.randomUUID(), name: value('name'), enabled: elements.enabled.checked,
      scope: value('scope'), channels: readTrackWords(value('channels')), carrier: Number(value('carrier')) || null,
      anchor: value('anchor'), start: shipped ? [] : readTrackWords(value('start')), end: readTrackWords(value('end')),
      before: schedule('before'), after: shipped ? schedule('after') : null, sites: shipped ? sites : [], note: value('note')};
    items = editingTrackRule ? trajectorySettings.rules.map(item => item.key === editingTrackRule ? rule : item) : [...items, rule];
  }
  const save = $('#trackRuleSave');
  const error = $('#trackRuleError');
  save.disabled = $('#trackRuleRemove').disabled = true;
  error.textContent = '';
  try {
    trajectorySettings = await api(trajectoryPath, {method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({revision: trajectorySettings.revision, rules: items})});
    $('#trackRuleDialog').close();
    invalidatePages();
    renderTrackRuleOptions();
    toast(remove ? '已删除规则' : '已保存规则');
    await loadTrackExceptions();
  } catch (failure) {
    error.textContent = failure.message;
  } finally {
    save.disabled = $('#trackRuleRemove').disabled = false;
  }
}

function setupTrackExceptionControls() {
  $('#addTrackRule').hidden = !can('configure');
  $('#addTrackRule').onclick = () => run(() => openTrackRule(null));
  $('#trackRuleCards').onclick = event => {
    const target = event.target.closest('[data-edit-track-rule]');
    if (target) run(() => openTrackRule(target.dataset.editTrackRule));
  };
  const preset = $('#trackExceptionDays');
  const defaultPeriod = preset.value;
  const custom = preset.querySelector('option[value="custom"]');
  const syncCustom = () => {
    const {start, end} = exceptionDateRange.fields;
    custom.hidden = !start.value && !end.value;
    preset.value = custom.hidden ? defaultPeriod : 'custom';
    run(loadTrackExceptions);
  };
  exceptionDateRange = makeTimeRange(syncCustom, true);
  exceptionDateRange.root.setAttribute('aria-label', '出库日期范围（北京时间）');
  $('#trackExceptionDates').append(exceptionDateRange.root);
  preset.onchange = () => {
    if (preset.value === 'custom') return;
    exceptionDateRange.fields.start.value = exceptionDateRange.fields.end.value = '';
    custom.hidden = true;
    run(loadTrackExceptions);
  };
  for (const id of ['trackExceptionRule', 'trackExceptionState']) {
    document.getElementById(id).onchange = () => {
      run(loadTrackExceptions);
    };
  }
  $('#trackExceptionSearch').oninput = () => {
    clearTimeout(exceptionSearchTimer);
    exceptionSearchTimer = setTimeout(() => run(loadTrackExceptions), 250);
  };
  $('#refreshTrackExceptions').onclick = () => run(async () => {
    trajectorySettings = null;
    invalidatePages();
    await loadTrackExceptions();
  });
  const form = $('#trackRuleForm');
  form.elements.anchor.onchange = form.elements.scope.onchange = refreshTrackRuleForm;
  $('#trackRuleChannelPick').onchange = event => {
    const value = event.target.value;
    if (!value) return;
    form.elements.channels.value = [...new Set([...readTrackWords(form.elements.channels.value), value])].join('\n');
    event.target.value = '';
  };
  $('#addTrackRuleSite').onclick = () => addTrackRuleSite();
  $('#trackRuleClose').onclick = () => $('#trackRuleDialog').close();
  $('#trackRuleRemove').onclick = () => run(() => saveTrackRule(true));
  form.onsubmit = event => { event.preventDefault(); run(() => saveTrackRule(false)); };
}

/* ================= 区域分析 ================= */

let UF = null;
const regionFiltersByMarket = {};
const regionTimingByMarket = {};
let regionDrilldown = null;
let usReport = null;
const usMapLoads = new Map();
let usMapPlaces = new Map();
let usSharedEdges = [];
let regionalFilters = {};
let segmentPath = '';
let segmentGeneration = -1;
const usView = {market: 'us', basis: 'paid', dimension: 'lastmile', level: 'states', metric: 'p90', place: null, channel: ''};
const usMetricLabel = {orders: '单量', avg: '平均时效', p90: 'P90 时效', p95: 'P95 时效'};
const usTimingLabel = {paid: '支付到签收', created: '创建到签收', shipped: '出库到签收',
  paid_create: '支付到创建', create_ship: '创建到出库', ship_pickup: '出库到上网', pickup_delivered: '上网到签收'};
const earlySegments = ['paid_create', 'create_ship', 'ship_pickup'];
const lateSegments = ['pickup_delivered', 'shipped', 'created', 'paid'];
const usBlank = '#f3f3f3';
const usRegionLabels = new Set(['CA', 'CO', 'IA', 'TX', 'GA', 'VA', 'NY', 'PR']);
const usStateLabels = new Set(['WA', 'CA', 'CO', 'TX', 'IL', 'FL', 'NY']);
const regionalDuration = (minutes, basis) => Number.isFinite(minutes) ?
  earlySegments.includes(basis) ? (minutes / 60).toFixed(1) + ' 小时' : (minutes / 1440).toFixed(2) + ' 天' : '—';
const usDay = value => Number.isFinite(value) ? regionalDuration(value * 1440, usReport.basis) : '—';
const usPercent = value => value > 0 && value < 0.1 ? '&lt;0.1%' : measure(value, '%');
const usShare = (part, total) => total > 0 ? 100 * part / total : null;
const isUsCountry = code => ['us', 'usa', 'united states', 'united states of america'].includes(code.trim().toLowerCase());

function openCountryRegion(country, filters) {
  const market = isUsCountry(country) ? 'us' : 'other';
  setRegionMarket(market);
  usView.place = null;
  usView.channel = '';
  $('#usSearch').value = '';
  $('#usResults').hidden = true;
  $('#usStatus').hidden = false;
  $('#usStatus').textContent = '正在读取区域履约数据…';
  regionDrilldown = {market, filters: {...filters, cn: country}};
  showView('us');
}

async function loadUs() {
  acceptUpdate();
  const market = usView.market;
  const scope = 'region-' + market;
  if (!UF && !regionDrilldown && !defaultFilterPreset(scope)) {
    fetchReport(reportPath('/api/regional-analysis?' + qs({date_basis:DEFAULT_DATE_BASIS, market,
      basis:usView.basis, dimension:usView.dimension}))).catch(() => {});
  }
  await loadMeta();
  if (VIEW !== 'us' || usView.market !== market) return;
  if (!UF) {
    const isUS = market === 'us';
    const host = $(isUS ? '#usFilters' : '#otherRegionFilters');
    const defs = commonDateFilters().filter(def => !isUS || def.key !== 'cn');
    UF = regionFiltersByMarket[market] = makeFilters(host, defs, () => scheduleReport('us',loadUs));
    if (!isUS) {
      const others = (META.filterOptions.cn || []).filter(option => !isUsCountry(option.v));
      UF.cn.setOptions(others, others.reduce((sum, option) => sum + option.n, 0), false);
    }
    updateDateOptions(UF, UF.date_basis.value);
    attachFilterPresets(scope, isUS ? '区域分析 · 美国' : '区域分析 · 其他国家', host, UF, {
      onApply:() => scheduleReport('us',loadUs),
      readExtra:() => usView.market === market ? {basis:usView.basis, dimension:usView.dimension} : regionTimingByMarket[market],
      writeExtra:({basis, dimension}, base) => {
        usView.basis = $('#usBasis').value = Object.hasOwn(usTimingLabel, basis) ? basis : base.basis;
        usView.dimension = $('#usDimension').value = ['lastmile','current','group'].includes(dimension) ? dimension : base.dimension;
        usView.channel = '';
      },
      describeExtra:({basis, dimension}) => [usTimingLabel[basis], {current:'当前渠道', ...CHANNEL_DIMENSIONS}[dimension]].filter(Boolean),
    });
  }
  if (regionDrilldown?.market === market) {
    applySavedFilters(UF, regionDrilldown.filters, {date_basis: DEFAULT_DATE_BASIS});
    regionDrilldown = null;
    usView.basis = $('#usBasis').value = 'shipped';
    syncFilterPreset(UF);
  }
  const filters = readTimedFilters(UF);
  updateDateOptions(UF, filters.date_basis);
  const status = $('#usStatus');
  const path = '/api/regional-analysis?' + qs({...filters, market: usView.market, basis: usView.basis, dimension: usView.dimension});
  const saved = reportRecord(reportPath(path));
  if (!saved) {
    status.hidden = false;
    status.textContent = usReport ? '正在更新…' : '正在读取区域履约数据…';
  }
  if (!saved && usReport && usReport.market !== usView.market) $('#usResults').hidden = true;
  try {
    return await presentReport('us', path, report => renderRegionalData(report, filters),
      {signal: AbortSignal.timeout(18_000)}, {oldVisible: Boolean(usReport && usReport.market === usView.market)});
  } catch (error) {
    if (VIEW !== 'us') return;
    const retry = el('button', 'btn ghost sm', '重试');
    retry.type = 'button';
    retry.onclick = () => run(loadUs);
    status.hidden = false;
    status.replaceChildren('区域履约数据暂时无法加载。 ', retry);
    return;
  }
}

function renderRegionalData(report, filters) {
  if (!report || VIEW !== 'us' || report.market !== usView.market ||
      report.basis !== usView.basis || report.dimension !== usView.dimension) return;
  const prior = usReport;
  usReport = report;
  regionalFilters = filters;
  $('#usAttainment').hidden = report.market !== 'us';
  if (report.market === 'us' && attainmentVisible) run(loadAttainment);
  $('#usStatus').hidden = true;
  $('#usResults').hidden = false;
  if (prior === report) {
    loadVisibleRegionSegments();
    if (!charts.usMap) void loadUsMap(report.market);
    return;
  }
  mapChannelPicker.setOptions([{label: '全部渠道', value: ''},
    ...report.channels.map(row => ({label: row.label, value: row.label}))], usView.channel);
  usView.channel = mapChannelPicker.value;
  renderUsReport();
  void loadUsMap(report.market);
}

let attainmentVisible = false, attainmentDimension = 'channels', attainmentReport, attainmentPath;
let attainmentDayMode = 'calendar';
const shippingNames = {overseas:'海外仓', domestic:'国内直邮', unknown:'未归类仓'};

function setupAttainmentControls() {
  const dayMode = $('#attainmentDayMode');
  dayMode.onclick = event => {
    const button = event.target.closest('button[data-day-mode]');
    if (!button || button.dataset.dayMode === attainmentDayMode) return;
    attainmentDayMode = button.dataset.dayMode;
    dayMode.querySelectorAll('button').forEach(item => setSwitchChoice(item, item === button));
    if (attainmentReport) renderAttainmentCurve(attainmentReport);
  };
  $('#attainmentDimension').onclick = event => {
    const button = event.target.closest('button[data-heat]');
    if (!button) return;
    attainmentDimension = button.dataset.heat;
    $('#attainmentDimension').querySelectorAll('button').forEach(item => setSwitchChoice(item, item === button));
    if (attainmentReport) renderAttainmentHeat(attainmentReport);
  };
  new IntersectionObserver(([entry]) => {
    attainmentVisible = entry.isIntersecting;
    if (attainmentVisible) run(loadAttainment);
  }, {rootMargin:'180px 0px'}).observe($('#usAttainment'));
}

async function loadAttainment() {
  if (VIEW !== 'us' || usView.market !== 'us' || !usReport || usReport.market !== 'us') return;
  const path = reportPath('/api/regional-analysis?' + qs({...regionalFilters, dimension:usReport.dimension,
    market:'us', detail:'attainment'}));
  const status = $('#attainmentStatus');
  if (path !== attainmentPath && !reportRecord(path)) {
    attainmentReport = null;
    $('#usAttainmentChart').hidden = true;
    $('#attainmentBody').innerHTML = '';
    status.textContent = '正在统计当前筛选的妥投率…';
  }
  attainmentPath = path;
  try {
    return await presentReport('attainment', path, report => {
      if (VIEW !== 'us' || usView.market !== 'us' || path !== attainmentPath) return;
      attainmentReport = report;
      renderAttainmentHeat(report);
      renderAttainmentCurve(report);
    });
  } catch {
    if (VIEW !== 'us' || usView.market !== 'us' || path !== attainmentPath) return;
    const retry = el('button','btn ghost sm','重试');
    retry.onclick = () => run(loadAttainment);
    status.replaceChildren('妥投率暂时无法载入。 ', retry);
  }
}

function renderAttainmentCurve(report) {
  const mode = CHANNEL_DAY_LABELS[attainmentDayMode];
  $('#attainmentStatus').textContent = '按签出日统计 · ' + mode + ' · ' + fmt(report.overall.orders) + ' 单';
  const chart = $('#usAttainmentChart');
  chart.hidden = !report.overall.orders;
  chart.setAttribute('aria-label', '美国整体、海外仓和国内直邮的 2 至 10 天累计妥投率（' + mode + '）');
  void drawAttainmentCurve(report);
}

function renderAttainmentHeat(report) {
  const byChannel = attainmentDimension === 'channels';
  $('#attainmentHead').innerHTML = `<tr><th scope="col">${byChannel ? '渠道 / 发货类型' : '目的州'}</th><th scope="col">单量</th>
    ${DELIVERY_WINDOWS.map(day => `<th scope="col">${day} 天</th>`).join('')}</tr>`;
  const cell = rate => {
    const tone = rate == null ? 'none' : rate < 50 ? 'low' : rate < 75 ? 'fair' : rate < 90 ? 'mid' : rate < 97 ? 'high' : 'top';
    return `<td><span class="heat-value heat-${tone}">${measure(rate,'%')}</span></td>`;
  };
  const data = report[attainmentDimension];
  $('#attainmentBody').innerHTML = data.length ? [{label:'整体汇总', ...report.overall}, ...data].map(row => `<tr>
    <th scope="row">${esc(row.label)}${row.shipping ? `<span class="heat-shipping">${shippingNames[row.shipping]}</span>` : ''}</th>
    <td>${fmt(row.orders)}</td>${DELIVERY_WINDOWS.map(day => cell(row.rates[day])).join('')}</tr>`).join('') :
    blankRow(8, '当前筛选无有效履约单');
}

async function drawAttainmentCurve(report) {
  try { await loadChartLibrary(); } catch { return; }
  if (VIEW !== 'us' || usView.market !== 'us' || report !== attainmentReport || !report.overall.orders) return;
  $('#usAttainmentChart').hidden = false;
  const rateKey = attainmentDayMode === 'workday' ? 'workdayRates' : 'rates';
  const series = [
    ['整体', report.overall, chartTheme.ink, 'bottom'],
    ['海外仓', report.shipping.overseas, chartTheme.accent, 'top'],
    ['国内直邮', report.shipping.domestic, '#ac682f', 'top'],
    ['未归类仓', report.shipping.unknown, chartTheme.muted, 'top'],
  ].filter(([,values]) => values?.orders);
  const chart = initChart('usAttainmentChart');
  const selected = chart.getOption()?.legend?.[0]?.selected;
  chart.resize();
  chart.setOption({
    animation: chartMotion, animationDuration:220, animationDurationUpdate:140,
    grid:{left:16,right:20,top:44,bottom:8,containLabel:true},
    legend:{top:0,selected,textStyle:{color:chartTheme.muted}},
    tooltip:{...chartTip,trigger:'axis',valueFormatter:value => measure(value,'%')},
    xAxis:{type:'category',boundaryGap:true,data:ATTAINMENT_CURVE_WINDOWS.map(day => day + ' 天'),axisLabel:{color:chartTheme.muted}},
    yAxis:{type:'value',min:0,max:100,splitNumber:5,axisLabel:{formatter:'{value}%',color:chartTheme.muted},
      splitLine:{lineStyle:{color:chartTheme.grid}}},
    series:series.map(([name,values,color,position]) => ({name,type:'line',smooth:false,symbol:'circle',symbolSize:7,
      data:ATTAINMENT_CURVE_WINDOWS.map(day => {
        const value = values[rateKey]?.[day] ?? null;
        return name === '国内直邮' && value >= 10 ? {value,label:{position:'bottom'}} : value;
      }), itemStyle:{color},
      label:{show:true,position,color,fontSize:11,formatter:params => measure(params.value,'%')},
      labelLayout:{hideOverlap:true}})),
  }, {notMerge:true});
}

function usPlaceLabel(key) {
  if (usReport.market === 'other') return usReport.geography[key]?.label || key;
  if (usView.level === 'regions') return key;
  const state = usReport.geography[key];
  return state ? `${state.label}（${key}）` : '未识别州';
}

let usDetailRows = [];
let usDetailSort = null;
const usDetailCollator = new Intl.Collator('zh-CN', {numeric:true, sensitivity:'base'});

function renderUsDetails() {
  if (!usReport) return;
  const other = usReport.market === 'other';
  const {key, ascending} = usDetailSort || {key:usView.metric, ascending:false};
  for (const button of $('#usDetailsHead').querySelectorAll('[data-detail-sort]')) {
    const active = button.dataset.detailSort === key;
    if (active) button.parentElement.setAttribute('aria-sort', ascending ? 'ascending' : 'descending');
    else button.parentElement.removeAttribute('aria-sort');
    button.title = active && ascending ? '点击降序排列' : '点击升序排列';
  }
  const query = $('#usSearch').value.trim().toLocaleLowerCase();
  const details = usDetailRows.filter(row => `${row.label} ${row.region} ${usReport.geography[row.key]?.name || ''}`
    .toLocaleLowerCase().includes(query)).sort((a,b) => {
      const left = a[key], right = b[key];
      const missingA = left == null || left === '—', missingB = right == null || right === '—';
      if (missingA !== missingB) return missingA ? 1 : -1;
      const delta = missingA ? 0 : typeof left === 'number' ? left - right : usDetailCollator.compare(left, right);
      return (ascending ? delta : -delta) || usDetailCollator.compare(a.label, b.label);
    });
  $('#usDetailsBody').innerHTML = details.map(row => `<tr class="${row.key === usView.place ? 'chosen' : ''}">
    <td><button type="button" class="order-link" data-us-place="${esc(row.key)}"
      aria-pressed="${row.key === usView.place}">${esc(row.label)}</button>${other || usView.level === 'regions' ? '' : `<small class="cell-sub">${esc(row.region)}</small>`}</td>
    <td><span class="channel-name" title="${esc(row.channel)}">${esc(row.channel)}</span>${row.leadingShare != null ? `<small class="cell-sub">占当地 ${usPercent(row.leadingShare)}</small>` : ''}</td>
    <td>${fmt(row.orders)}</td><td>${usPercent(row.share)}</td>
    <td>${usDay(row.avg)}</td><td>${usDay(row.p90)}</td><td>${usDay(row.p95)}</td><td>${fmt(row.samples)}</td></tr>`).join('') ||
    blankRow(8, other ? '没有符合条件的国家' : '没有符合条件的州或区域');
}

function renderUsReport() {
  if (!usReport || usReport.market !== usView.market) return;
  const {national, states, regions, channels} = usReport;
  const other = usReport.market === 'other';
  const isRegion = !other && usView.level === 'regions';
  const places = isRegion ? regions : states;
  const selected = usView.place === null ? national : places[usView.place];
  const country = other && regionalFilters.cn?.length === 1 ? regionalFilters.cn[0] : null;
  const countryLabel = country && (usReport.geography[country]?.label || UF?.cn?.labelFor(country) || country);
  const whole = other ? countryLabel || '其他国家合计' : '全美';
  const scope = usView.place === null ? whole : usPlaceLabel(usView.place);
  const mix = usView.place === null ? channels : selected?.channels || [];
  const selectedChannel = usView.channel;
  const tail = usView.metric === 'p95' ? 'p95' : 'p90';
  $('#usKpi').innerHTML = [
    [other ? `${countryLabel || '其他国家'}履约单` : '美国履约单', fmt(national.orders), '', 'globe', 'blue'],
    ['有效时效样本', fmt(national.samples), '', 'check', 'green'],
    ['平均时效', usDay(national.avg), '', 'clock', 'cyan'],
    [usMetricLabel[tail], usDay(national[tail]), '', 'history', 'violet'],
  ].map(row => metricCard(...row)).join('');

  $('#usMixName').textContent = scope + '渠道构成';
  $('#usMixScope').textContent = `${fmt(selected?.orders ?? 0)} 单 · ${usTimingLabel[usReport.basis]}`;
  $('#usClear').hidden = usView.place === null;
  $('#usClear').textContent = '返回' + whole;
  $('#regionMapTitle').textContent = other ? '其他国家履约地图' : '美国履约地图';
  $('#regionMapSource').href = 'https://github.com/apache/echarts-examples/blob/gh-pages/public/data/asset/geo/' +
    (other ? 'world.json' : 'USA.json');
  $('#usLevel').hidden = other;
  $('#usMixBody').innerHTML = mix.map(row => {
    const share = usShare(row.orders, selected.orders);
    const name = esc(row.label);
    return `<tr><td><button class="order-link" type="button" data-us-channel="${name}"
      title="${name}" aria-label="在地图查看 ${name}">${name}</button></td><td>${fmt(row.orders)}</td>
      <td>${usPercent(share)}<div class="us-share-meter" aria-hidden="true"><i style="width:${share ?? 0}%"></i></div></td>
      <td>${usDay(row.avg)}</td><td>${usDay(row.p90)}</td><td>${usDay(row.p95)}</td><td>${fmt(row.samples)}</td></tr>`;
  }).join('') || blankRow(7, '当前范围无渠道数据');

  const countNote = selectedChannel ? '渠道单量 ÷ 当地总单量' : other ? '当地单量 ÷ 其他国家总单量' : '当地单量 ÷ 全美总单量';
  const source = selectedChannel || '全部渠道';
  const geographyLabel = other ? '按国家' : isRegion ? '按业务区域' : '按州';
  $('#usMapHint').textContent = `${geographyLabel} · ${source} · ${usMetricLabel[usView.metric]} · ${
    usView.metric === 'orders' ? '按履约单计' : usTimingLabel[usReport.basis]}`;
  $('#usDetailName').textContent = other ? '国家明细' : isRegion ? '业务区域明细' : '州级明细';
  $('#usDetailScope').textContent = `${source} · 占比为${countNote} · 点击地域查看渠道构成`;
  $('#usPlaceColumn').textContent = other ? '目的国家' : isRegion ? '业务区域' : '目的州';
  $('#usSearch').placeholder = other ? '搜索国家名称' : '搜索州名、代码或区域';
  $('#usChannelColumn').textContent = selectedChannel ? '所选渠道' : '单量最高的渠道';
  const metrics = (key, place) => {
    const data = selectedChannel ? place.channels?.find(row => row.label === selectedChannel) : place;
    const orders = data?.orders ?? 0;
    const share = usShare(orders, selectedChannel ? place.orders : national.orders);
    return {key, label: usPlaceLabel(key), region: isRegion ? key : usReport.geography[key]?.region || '未识别州',
      orders, share, avg: data?.avg, p90: data?.p90, p95: data?.p95, samples: data?.samples ?? 0,
      channel: selectedChannel || place.channels?.[0]?.label || '—',
      leadingShare: !selectedChannel && place.channels?.[0] ? usShare(place.channels[0].orders, place.orders) : null};
  };
  const placeMetrics = Object.entries(places).map(([key, place]) => metrics(key, place));
  const byPlace = new Map(placeMetrics.map(row => [row.key, row]));
  usDetailRows = placeMetrics;
  renderUsDetails();

  const mapEntries = Object.entries(usReport.geography).map(([code, state]) => [
    state.name, {key: isRegion ? state.region : code, state: state.label, code, region: state.region,
      row: byPlace.get(isRegion ? state.region : code)},
  ]);
  const names = new Set(), duplicateNames = new Set();
  for (const [name] of mapEntries) {
    if (names.has(name)) duplicateNames.add(name);
    names.add(name);
  }
  usMapPlaces = new Map(mapEntries.filter(([name]) => !duplicateNames.has(name)));
  drawUsMap();
  currentSegmentScope = scope;
  loadVisibleRegionSegments();
}

function loadVisibleRegionSegments() {
  if (regionSegmentsVisible && VIEW === 'us' && currentSegmentScope && usReport?.market === usView.market &&
      usReport.basis === usView.basis && usReport.dimension === usView.dimension) {
    void loadRegionSegments(currentSegmentScope);
  }
}

async function loadRegionSegments(scope) {
  const filters = {...regionalFilters, market: usReport.market, dimension: usReport.dimension, detail: 'segments',
    level: usView.place === null ? 'all' : usView.level, place: usView.place || '', focus: usView.channel};
  const path = '/api/regional-analysis?' + qs(filters);
  const generation = readGeneration;
  if (segmentPath === path && segmentGeneration === generation && reportFresh(reportRecord(reportPath(path)))) return;
  segmentPath = path;
  segmentGeneration = generation;
  const status = $('#regionalSegmentStatus');
  const selection = scope + ' · ' + (usView.channel || '全部渠道');
  if (!reportRecord(reportPath(path))) status.textContent = selection + ' · 正在统计各阶段…' +
    ($('#regionalSegmentContent').children.length ? '（下方为上次范围）' : '');
  try {
    return await presentReport('regionSegments', path, report => renderRegionSegments(report, path, selection),
      {signal: AbortSignal.timeout(25_000)});
  } catch (error) {
    if (segmentPath !== path || VIEW !== 'us') return;
    segmentPath = '';
    const retry = el('button', 'btn ghost sm', '重试');
    retry.type = 'button';
    retry.onclick = () => loadRegionSegments(scope);
    status.replaceChildren(selection + ' · 分段数据暂时无法加载。 ', retry);
  }
}

let renderedSegments = null, currentSegmentScope = '', regionSegmentsVisible = false;
function renderRegionSegments(report, path, selection) {
    if (!report || segmentPath !== path || VIEW !== 'us' || usView.market !== report.market) return;
    $('#regionalSegmentStatus').textContent = selection + ' · ' + fmt(report.total) + ' 单';
    if (renderedSegments === report) return;
    renderedSegments = report;
    const byKey = new Map(report.segments.map(row => [row.key, row]));
    $('#regionalSegmentContent').innerHTML = [
      ['库内时效', earlySegments], ['运输与全链路', lateSegments],
    ].map(([heading, keys]) => {
      const rows = keys.map(key => byKey.get(key));
      const max = Math.max(1, ...rows.flatMap(row => [row.avgMinutes || 0, row.p90Minutes || 0]));
      return `<section class="regional-segment-group"><h3>${heading}</h3>
        <div class="regional-segment-heading"><span>阶段</span><span class="regional-segment-bar-label">平均 / P90</span>
          <span>平均</span><span>P90</span><span class="regional-segment-samples">有效样本</span></div>
        ${rows.map(row => `<div class="regional-segment-row">
          <button type="button" class="order-link" data-segment="${row.key}">${usTimingLabel[row.key]}</button>
          <div class="regional-segment-bars" aria-hidden="true">${[row.avgMinutes, row.p90Minutes].map(value =>
            `<span><i style="width:${100 * (value || 0) / max}%"></i></span>`).join('')}</div>
          <span>${regionalDuration(row.avgMinutes, row.key)}</span><span>${regionalDuration(row.p90Minutes, row.key)}</span>
          <span class="regional-segment-samples">${fmt(row.samples)}
            <small class="cell-sub">${usPercent(usShare(row.samples, report.total))}</small></span></div>`).join('')}
      </section>`;
    }).join('');
}

function regionMapName(market) {
  return market === 'us' ? 'fulfillment-us' : 'fulfillment-world';
}

function sharedStateEdges(features) {
  const edges = new Map();
  const shared = [];
  for (const {properties, geometry} of features) {
    const name = properties.name;
    const polygons = geometry.type === 'Polygon' ? [geometry.coordinates] : geometry.coordinates;
    for (const rings of polygons) for (const ring of rings) {
      for (let i = 1; i < ring.length; i++) {
        const a = ring[i - 1], b = ring[i];
        const start = a.join(','), end = b.join(',');
        const key = start < end ? start + '|' + end : end + '|' + start;
        const neighbor = edges.get(key);
        if (neighbor && neighbor !== name) shared.push({a, b, left: neighbor, right: name});
        else edges.set(key, name);
      }
    }
  }
  return shared;
}

function drawUsRegionBorders(chart) {
  const children = [];
  for (const {a, b, left, right} of usSharedEdges) {
    if (usMapPlaces.get(left)?.region === usMapPlaces.get(right)?.region) continue;
    const [x1, y1] = chart.convertToPixel({seriesIndex: 0}, a) || [];
    const [x2, y2] = chart.convertToPixel({seriesIndex: 0}, b) || [];
    if (![x1, y1, x2, y2].every(Number.isFinite)) continue;
    children.push({type:'line', silent:true, shape:{x1, y1, x2, y2}, z:3,
      style:{stroke:chartTheme.accent, lineWidth:1.8, lineCap:'round'}});
  }
  if (children.length) chart.setOption({graphic: [{type:'group', silent:true, children}]});
}

function drawUsMap() {
  const chart = charts.usMap;
  if (!chart || !usReport || VIEW !== 'us' || !echarts.getMap(regionMapName(usReport.market))) return;
  const metric = usView.metric;
  const other = usReport.market === 'other';
  const byRegion = !other && usView.level === 'regions';
  const compact = chart.getWidth() < 560;
  const hourly = earlySegments.includes(usReport.basis);
  const format = metric === 'orders' ? n => fmt(n) + ' 单' : usDay;
  const mapValue = row => {
    const value = row?.[metric];
    if (!Number.isFinite(value) || value <= 0) return NaN;
    if (metric === 'orders') return value;
    return hourly ? Number((value * 24).toFixed(1)) / 24 : Number(value.toFixed(2));
  };
  const unique = [...new Set([...usMapPlaces.values()].map(place => mapValue(place.row)).filter(Number.isFinite))]
    .sort((a, b) => a - b);
  const usPalette = [1, 2, 3, 4, 5].map(band => themeColor(`--map-${band}`));
  const bands = Math.min(usPalette.length, unique.length);
  const cuts = Array.from({length: Math.max(0, bands - 1)}, (_, index) =>
    unique[Math.ceil((index + 1) * unique.length / bands) - 1]);
  const pieces = Array.from({length: bands}, (_, index) => {
    const color = usPalette[bands === 1 ? 2 : Math.round(index * (usPalette.length - 1) / (bands - 1))];
    const min = cuts[index - 1], max = cuts[index];
    if (bands === 1) return {value: unique[0], color, label: format(unique[0])};
    return {...(min == null ? {} : {gt: min}), ...(max == null ? {} : {lte: max}), color,
      label: min == null ? '≤ ' + format(max) : max == null ? '> ' + format(min) : `> ${format(min)} 至 ${format(max)}`};
  });
  $('#usLegend').innerHTML = [...pieces, {color: usBlank, label: '无数据或样本'}]
    .map(piece => `<span><i style="background:${piece.color}"></i>${piece.label}</span>`).join('');
  chart.setOption({
    animation: false,
    tooltip: {...chartTip, trigger: 'item', formatter: item => {
      const place = usMapPlaces.get(item.name);
      if (!place) return esc(item.name);
      const row = place.row;
      const title = byRegion ? place.region : other ? place.state : `${place.state}（${place.code}） · ${place.region}`;
      return `<strong>${esc(title)}</strong><br>${
        row ? `单量 ${fmt(row.orders)} · 占比 ${usPercent(row.share)}<br>平均 ${usDay(row.avg)} · P90 ${usDay(row.p90)} · P95 ${usDay(row.p95)}<br>有效样本 ${fmt(row.samples)} 单` : '当前范围无记录'}`;
    }},
    visualMap: [{type: 'piecewise', show: false, pieces, outOfRange: {color: usBlank}}],
    series: [{type: 'map', map: regionMapName(usReport.market), roam: false, layoutCenter: ['50%', '50%'], layoutSize: '140%',
      itemStyle: {areaColor: usBlank, borderColor: chartTheme.paper, borderWidth: byRegion ? 0.6 : 1},
      emphasis: {label: {show: false}, itemStyle: {borderColor: chartTheme.ink, borderWidth: 1.6}},
      data: [...usMapPlaces].map(([name, place]) => {
        const value = mapValue(place.row);
        const selected = place.key === usView.place;
        const anchor = byRegion ? usRegionLabels.has(place.code) : !other && usStateLabels.has(place.code) || selected;
        const caption = byRegion ? place.region : other || !compact ? place.state : place.code;
        const label = anchor && Number.isFinite(value) ? {show:true,
          formatter:`${caption}\n${format(value)}`, color:chartTheme.ink, fontSize:compact ? 10 : 12,
          fontWeight:700, lineHeight:compact ? 12 : 16, textBorderColor:chartTheme.paper, textBorderWidth:3} : undefined;
        return {name, value, label, emphasis:label ? {label} : undefined,
          itemStyle:selected ? {borderColor:chartTheme.ink, borderWidth:2} : undefined};
      }),
    }],
  }, {notMerge: true});
  if (byRegion) drawUsRegionBorders(chart);
  resizeVisibleCharts();
}

function prepareUsMap(market) {
  const mapName = regionMapName(market);
  if (!usMapLoads.has(market)) {
    const asset = market === 'us' ? '/static/us-states.geojson' : '/static/world-countries.geojson';
    usMapLoads.set(market, Promise.all([
      loadChartLibrary(),
      fetch(asset + '?v=1', {signal: AbortSignal.timeout(12_000), priority:'low'}).then(response => {
        if (!response.ok) throw new Error('地图读取失败');
        return response.json();
      }),
    ]).then(([, geo]) => {
      if (market === 'us') usSharedEdges = sharedStateEdges(geo.features);
      echarts.registerMap(mapName, geo, market === 'us' ? {
        Alaska: {left: -131, top: 25, width: 15}, Hawaii: {left: -110, top: 28, width: 5},
        'Puerto Rico': {left: -76, top: 26, width: 2},
      } : undefined);
    }).catch(error => { usMapLoads.delete(market); throw error; }));
  }
  return usMapLoads.get(market);
}

async function loadUsMap(market = usReport?.market) {
  if (!market) return;
  const mapName = regionMapName(market);
  const ready = prepareUsMap(market);
  if (!window.echarts || !echarts.getMap(mapName)) {
    charts.usMap?.clear();
    $('#usLegend').replaceChildren();
    $('#usMapStatus').hidden = false;
    $('#usMapStatus').textContent = '正在加载地图…';
  }
  try {
    await ready;
  } catch {
    if (usView.market !== market) return;
    const retry = el('button', 'btn ghost sm', '重试地图');
    retry.type = 'button';
    retry.onclick = () => loadUsMap(market);
    $('#usMapStatus').replaceChildren('地图暂时无法加载。 ', retry);
    return;
  }
  if (usReport?.market !== market || VIEW !== 'us') return;
  if (!charts.usMap) {
    const chart = initChart('usMap');
    chart.on('click', event => {
      const place = usMapPlaces.get(event.name);
      if (place) selectUsPlace(place.key);
    });
  }
  $('#usMapStatus').hidden = true;
  drawUsMap();
}

function selectUsPlace(key) {
  usView.place = usView.place === key ? null : key;
  renderUsReport();
}

function setupUsControls() {
  for (const [id, field] of [['usLevel', 'level'], ['usMetric', 'metric']]) {
    const container = document.getElementById(id);
    container.onclick = event => {
      const button = event.target.closest('button[data-value]');
      if (!button || usView[field] === button.dataset.value) return;
      usView[field] = button.dataset.value;
      container.querySelectorAll('button').forEach(item => setSwitchChoice(item, item === button));
      if (field === 'level') usView.place = null;
      renderUsReport();
    };
  }
  $('#usBasis').onchange = event => {
    usView.basis = event.target.value;
    syncFilterPreset(UF);
    run(loadUs);
  };
  $('#regionalSegmentContent').onclick = event => {
    const target = event.target.closest('[data-segment]');
    if (!target) return;
    usView.basis = $('#usBasis').value = target.dataset.segment;
    syncFilterPreset(UF);
    if (usView.metric === 'orders') {
      usView.metric = 'p90';
      $('#usMetric').querySelectorAll('button').forEach(button =>
        setSwitchChoice(button, button.dataset.value === 'p90'));
    }
    run(loadUs);
  };
  $('#regionMarkets').onclick = event => {
    const button = event.target.closest('button[data-value]');
    if (!button || usView.market === button.dataset.value) return;
    setRegionMarket(button.dataset.value);
    showView('us');
  };
  $('#usDimension').onchange = event => {
    usView.dimension = event.target.value;
    usView.channel = '';
    syncFilterPreset(UF);
    run(loadUs);
  };
  $('#usMixBody').onclick = event => {
    const button = event.target.closest('[data-us-channel]');
    if (!button) return;
    mapChannelPicker.value = button.dataset.usChannel;
    usView.channel = mapChannelPicker.value;
    renderUsReport();
  };
  $('#usDetailsBody').onclick = event => {
    const button = event.target.closest('[data-us-place]');
    if (!button) return;
    const key = button.dataset.usPlace;
    selectUsPlace(key);
    [...$('#usDetailsBody').querySelectorAll('[data-us-place]')].find(item => item.dataset.usPlace === key)?.focus({preventScroll: true});
  };
  $('#usDetailsHead').onclick = event => {
    const button = event.target.closest('[data-detail-sort]');
    if (!button) return;
    const key = button.dataset.detailSort;
    usDetailSort = {key, ascending:usDetailSort?.key !== key || !usDetailSort.ascending};
    renderUsDetails();
    $('#usDetailsBody').closest('.tblwrap').scrollTop = 0;
  };
  $('#usSearch').oninput = renderUsDetails;
  $('#usClear').onclick = () => selectUsPlace(null);
}

function setRegionMarket(market) {
  if (market === usView.market) return;
  regionDrilldown = null;
  regionTimingByMarket[usView.market] = {basis:usView.basis, dimension:usView.dimension};
  usView.market = market;
  UF = regionFiltersByMarket[market] || null;
  const timing = regionTimingByMarket[market] || {basis:'paid',dimension:'lastmile'};
  usView.basis = $('#usBasis').value = timing.basis;
  usView.dimension = $('#usDimension').value = timing.dimension;
  $('#usFilters').hidden = market !== 'us';
  $('#otherRegionFilters').hidden = market === 'us';
  usView.level = 'states';
  usView.place = null;
  usView.channel = '';
  $('#usSearch').value = '';
  $('#regionMarkets').querySelectorAll('button').forEach(button =>
    button.setAttribute('aria-pressed', String(button.dataset.value === market)));
  $('#usLevel').querySelectorAll('button').forEach(button =>
    setSwitchChoice(button, button.dataset.value === 'states'));
}
/* ================= 数据与规则 ================= */
let activeConfiguration = null;
let slaGroupFilter;
let slaFilters;

const syncRunStates = {
  running: ['blue', '同步中'], ok: ['ok', '同步成功'], idle: ['m', '无待查运单'],
  failed: ['e', '同步失败'],
};
const pushStates = { queued: ['blue', '待入库'], applied: ['ok', '已入库'], ignored: ['m', '已核对'] };
const syncReasons = {
  credentials: '请检查本机 17TRACK 凭据', prepare: '查询或准备数据失败', publish: '数据库切换失败',
  interrupted: '上次任务中断', unmatched: '待匹配履约单', postnet: '历史跳过记录（PostNet）',
  not_in_scope: '不在当前处理范围',
  outside_tracking_window: '出库超过五个月，已停止更新',
  different_carrier: '与已匹配的承运商代码不同', older: '本地已有更新的轨迹',
  notification_only: '通知已记录',
};
const verificationStatus = {
  verified: '已核对逐条轨迹', unmatched: 'API 账号登记未匹配', empty: '接口未返回可核对的逐条轨迹',
  read_error: '接口读取失败 · 待重试', carrier_conflict: '承运商不匹配 · 待核对',
  older: '接口结果较旧或缺少事件时间 · 保留已有轨迹',
};
const syncBadge = (tone, label) => `<span class="badge ${tone}">${esc(label)}</span>`;
const syncClock = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'short',
});
const syncTime = value => value && Number.isFinite(Date.parse(value)) ? syncClock.format(new Date(value)) : '—';
const sourceRows = rows => rows.map(([label, value]) =>
  `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join('');

const syncStatusPath = '/api/17track/sync-status';

async function loadSyncStatus() {
  return presentReport('trackSync', syncStatusPath, renderSyncStatus,
    {cache: 'no-store'}, {force: true, oldVisible: Boolean($('#pollSummary').children.length)});
}

let fullPullStarting = false;
let fullPullState = null;
let fullPullAvailable = false;

function renderFullPull(job, available) {
  fullPullState = job;
  fullPullAvailable = available;
  const button = $('#startFullPull');
  const progress = $('#fullPullProgress');
  const detail = job?.detail || {};
  const active = ['queued', 'running'].includes(job?.status);
  const resume = job?.status === 'failed' && detail.total != null;
  button.hidden = !can('sync');
  button.disabled = !can('sync') || !available || active || fullPullStarting;
  button.textContent = active ? '全量拉取中' : resume ? '继续拉取轨迹' : '全量拉取轨迹';
  progress.hidden = !detail.total;
  if (detail.total) {
    progress.max = detail.total;
    progress.value = detail.processed;
  }
  const reason = {credentials:'本机 17TRACK 凭据不可用', launch:'本机任务启动失败', batch:'批次处理失败'};
  const label = !job ? '暂无全量拉取任务' : job.status === 'queued' ? '已排队，等待本机运行' :
    job.status === 'running' ? '正在分批查询与入库' : job.status === 'ok' ? '本轮已完成' :
      reason[detail.reason] || '任务失败';
  const counts = detail.total == null ? '' :
    ` · 已处理 ${fmt(detail.processed)} / ${fmt(detail.total)} 个运单 · 取回逐条轨迹 ${fmt(detail.with_events)}`;
  const outcomes = [['账号未登记', detail.unmatched], ['承运商不匹配', detail.carrier_conflict],
    ['未返回轨迹', detail.empty], ['查询失败', detail.read_error], ['本地轨迹较新', detail.older],
    ['已不符合查询范围', detail.skipped]].filter(([, count]) => count)
    .map(([name, count]) => `${name} ${fmt(count)}`).join(' · ');
  const importSummary = detail.lastImportWaybills ? ` · ${detail.trigger === 'import' ? '入库自动触发' : '已并入入库更新'}` +
    ` · 最近导入有 ${fmt(detail.lastImportWaybills)} 个运单进入追踪范围` : '';
  const unavailable = available ? '' : '本站不执行本机批量拉取，请在数据源侧同步。';
  $('#fullPullStatus').textContent = [unavailable, job || available ? label + counts + importSummary + (outcomes ? ' · ' + outcomes : '') : ''].filter(Boolean).join(' ') +
    (job?.finished_at ? ' · ' + syncTime(job.finished_at) : '');
}

async function startFullPull() {
  if (!can('sync')) return;
  if (fullPullStarting || $('#startFullPull').disabled) return;
  fullPullStarting = true;
  $('#startFullPull').disabled = true;
  try {
    const job = await api('/api/17track/full-pull', {method:'POST', signal:AbortSignal.timeout(12_000)});
    renderFullPull(job, true);
    const previous = reportRecord(syncStatusPath);
    if (previous) persistReport(syncStatusPath, {...previous, data:{...previous.data, fullPull:job}});
    reportInflight.delete(syncStatusPath);
    await loadSyncStatus();
  } finally {
    fullPullStarting = false;
    renderFullPull(fullPullState, fullPullAvailable);
  }
}

function renderSyncStatus(state) {
  const { poll, webhook } = state;
  renderFullPull(state.fullPull || null, Boolean(state.fullPullAvailable));
  const run = poll.runs[0];
  const latest = poll.runs.find(r => r.status === 'ok' && r.detail?.coverage);
  const batch = latest?.detail;
  const metrics = batch?.coverage;
  const ratio = (checked,total) => total ? (checked * 100 / total).toFixed(1) + '% (' + fmt(checked) + '/' + fmt(total) + ')' : '暂无运单';
  let pollBadge = run ? syncRunStates[run.status] : ['gray', '等待首次同步'];
  if (poll.schedule?.state === 'Running' && run?.status !== 'running') pollBadge = syncRunStates.running;
  if (poll.schedule?.state === 'Ready' && poll.schedule.result && poll.schedule.result !== 267011) {
    pollBadge = ['e', '上次计划任务异常'];
  }
  if (poll.schedule?.state === 'Ready' && !poll.schedule.result && run &&
      new Date(state.now) - new Date(run.started_at) > 135 * 60 * 1000) {
    pollBadge = ['h', '已超过更新间隔'];
  }
  if (poll.schedule?.state === 'Disabled') pollBadge = ['h', '任务已停用'];
  if (run?.status === 'running' && new Date(state.now) - new Date(run.started_at) > 20 * 60 * 1000) {
    pollBadge = ['e', '任务长时间未完成'];
  }
  const [pollTone, pollLabel] = pollBadge || ['gray', '状态待确认'];
  $('#pollStatus').className = 'badge ' + pollTone;
  $('#pollStatus').textContent = pollLabel;
  $('#pollSummary').innerHTML = sourceRows([
    ['查询范围', '近 3 个月出库的合规运单，以及出库 3–5 个月且未签收的合规运单'],
    ['运行计划', poll.schedule?.hub ? '每 5 分钟筛选 · 每批最多 4,000 单 · 有积压连续查' : poll.schedule ? '每 2 小时检查 · 单批最多 4,000 运单' : '计划任务状态暂不可读'],
    ...(poll.schedule?.hub ? [
      ['复查目标', '出库首小时每 15 分钟 · 派送中及规则重点单每 30 分钟 · 普通活跃单每小时 · 历史未匹配低频复查'],
      ...(metrics ? [
        ['活跃运单查询覆盖率', `1 小时 ${ratio(metrics.checked60,metrics.active)} · 2 小时 ${ratio(metrics.checked120,metrics.active)}`],
        ['新出库及重点单', `新单 15 分钟 ${ratio(metrics.checked15,metrics.fresh)} · 重点 30 分钟 ${ratio(metrics.checked30,metrics.priority)}`],
        ['统计时点', `${syncTime(latest.started_at)} 批前 · 超过复查目标 ${fmt(metrics.late)} 单 · 待首查 ${fmt(metrics.firstPending)} 单，按运单号去重，含未匹配的查询`],
        ['接口请求成功率', `${ratio(batch.successful, batch.requests)} · 含重试，接口响应成功仍可能未匹配运单`],
        ['上批读取', `${fmt(batch.queried)} 单 · 读取错误 ${fmt(batch.read_error)} 单 · 请求 ${fmt(batch.requests)} 次 · 限流 ${fmt(batch.throttles)} 次 · 结束时上限 ${batch.rate} 次/秒${batch.slow ? ' · 已主动让行' : ''}`],
        ['上批入库', `复用承运商 ${fmt(batch.cached)} 单 · 跳过重复计算 ${fmt(batch.unchanged)} 单 · 待续查 ${fmt(batch.remaining)} 单`],
      ] : []),
      ...(poll.coverage?.recentCheckP95Hours != null ? [
        ['近 14 天出库', `已查单中 95% 在最近 ${poll.coverage.recentCheckP95Hours} 小时内查过 · 未首查 ${fmt(poll.coverage.recentUnchecked)} 单`],
      ] : []),
      ...(batch?.advanced ? [
        ['上批新轨迹从发生到查到', `${fmt(batch.advanced)} 单 · 中位 ${fmt(batch.eventMinutesP50)} 分钟 · 95% 在 ${fmt(batch.eventMinutesP95)} 分钟内（含承运商上报时间，不含首次查询）`],
      ] : []),
    ] : []),
    ...(poll.coverage ? [
      ['待持续核对范围', `${fmt(poll.coverage.orders)} 单 · 出库 3–5 个月 ${fmt(poll.coverage.olderOrders)} 单`],
      ['逐单核对进度', `近 24 小时成功 ${fmt(poll.coverage.verified24h)} 单 · 待首次核对 ${fmt(poll.coverage.uncheckedOrders)} 单 · 最近一次异常 ${fmt(poll.coverage.exceptionOrders)} 单`],
      ['出库 3–5 个月的未签收单', `近 24 小时成功 ${fmt(poll.coverage.olderVerified24h)} 单 · 待首次核对 ${fmt(poll.coverage.olderUnchecked)} 单`],
    ] : []),
    ['最近成功', syncTime(poll.lastSuccess)],
    ['最近一批', run?.detail?.queried != null ?
      `查询 ${fmt(run.detail.queried)} 个运单 · 取回 ${fmt(run.detail.with_events)} 个运单的逐条轨迹` :
      syncReasons[run?.detail?.reason] || syncRunStates[run?.status]?.[1] || '—'],
    ['下次计划', poll.schedule?.hub && run?.detail?.remaining ? '到期运单连续处理' : syncTime(poll.schedule?.next)],
  ]);
  const [pushTone, pushLabel] = !webhook.ready ? ['h', '待配置验签'] :
    !webhook.url ? ['h', '待接入公网'] :
      webhook.lastReceived ? ['ok', '已收到推送'] : ['blue', '等待首次推送'];
  $('#webhookStatus').className = 'badge ' + pushTone;
  $('#webhookStatus').textContent = pushLabel;
  $('#webhookSummary').innerHTML = sourceRows([
    ['公网回调地址', webhook.url || '尚未配置'],
    ['最近收到', syncTime(webhook.lastReceived)],
    ['最近入库', syncTime(webhook.lastApplied)],
    ['推送处理', `待入库 ${fmt(webhook.queued)} 条 · 已入库 ${fmt(webhook.applied)} 条`],
  ]);
  $('#webhookHelp').textContent = !webhook.url ?
    '需要将公网 HTTPS 回调地址配置到 17TRACK 后台。' : '验签通过后入队，本机每 5 分钟检查待入库的推送。';
  if (poll.schedule?.hub) {
    $('#webhookStatus').className = 'badge blue';
    $('#webhookStatus').textContent = '由 WMS 接收';
    $('#webhookSummary').innerHTML = sourceRows([
      ['运单注册', '由 WMS 负责'],
      ['中枢同步', '仅读取已注册运单的列表和详情'],
    ]);
    $('#webhookHelp').textContent = '中枢不自动注册，不调用付费实时查询。遇到限流自动等待并降速。';
  }
  $('#syncObserved').textContent = `状态读取于 ${syncTime(state.now)} · 此页每 30 秒刷新 · 北京时间`;
  $('#carrierConflicts').innerHTML = (poll.carrierConflicts || []).map(row =>
    `<tr><td>${esc(row.provider || '—')}</td><td>${esc(row.channel || '—')}</td><td>${esc(String(row.expectedCarrier ?? '—'))}</td><td>${esc(row.registeredCodes === '' ? '账号无登记' : row.registeredCodes ?? '尚未记录')}</td><td>${fmt(row.orders)}</td></tr>`
  ).join('') || blankRow(5, '暂无承运商匹配异常');
  $('#openCarrierConflicts').onclick = () => openTracking({coverage: 'carrier_conflict'});
  $('#pollHistory').innerHTML = poll.runs.map(row => {
    const [tone, label] = syncRunStates[row.status] || ['gray', '状态待确认'];
    return `<tr><td>${syncTime(row.started_at)}</td><td>${syncTime(row.finished_at)}</td>
      <td>${syncBadge(tone, label)}${row.detail?.reason ? `<small class="cell-sub">${esc(syncReasons[row.detail.reason] || '')}</small>` : ''}</td>
      <td>${fmt(row.detail?.queried)}</td><td>${fmt(row.detail?.with_events)}</td><td>${fmt(row.detail?.unmatched)}</td></tr>`;
  }).join('') || blankRow(6, '暂无同步记录');
  $('#webhookHistory').innerHTML = webhook.pushes.map(row => {
    const [tone, label] = pushStates[row.state] || ['gray', '状态待确认'];
    const reason = row.reason === 'unmatched' && row.state === 'ignored' ? '未匹配履约单' : syncReasons[row.reason];
    return `<tr><td>${syncTime(row.received_at)}</td><td>${esc(row.event)}</td>
      <td>${syncBadge(tone, label)}${reason ? `<small class="cell-sub">${esc(reason)}</small>` : ''}</td><td>${syncTime(row.processed_at)}</td></tr>`;
  }).join('') || blankRow(4, '暂无收到的推送');
}

function refreshSyncStatus() {
  loadSyncStatus().catch(() => {
    if (poll.schedule?.hub) {
    $('#webhookStatus').className = 'badge blue';
    $('#webhookStatus').textContent = '由 WMS 接收';
    $('#webhookSummary').innerHTML = sourceRows([
      ['运单注册', '由 WMS 负责'],
      ['中枢同步', '仅读取已注册运单的列表和详情'],
    ]);
    $('#webhookHelp').textContent = '中枢不自动注册，不调用付费实时查询。遇到限流自动等待并降速。';
  }
  $('#syncObserved').textContent = '暂时读不到同步状态，稍后会自动重试。';
  });
}

const winitSyncLabels = {fees:'履约费用', outbounds:'出库单关联', stock:'库存', age:'仓租与库龄'};
const winitScheduleStates = {
  running:['gray','同步中'], ok:['ok','已同步'], retrying:['h','等待重试'],
  waiting:['gray','等待同步'], unconfigured:['gray','待配置授权'],
};
let winitStatusRead;

function renderWinitSync(data) {
  const observed = $('#winitSyncObserved');
  if (data.status === 'restricted') {
    observed.textContent = '当前账号无法查看同步状态';
    return;
  }
  observed.textContent = `${syncTime(data.now)} 更新 · 北京时间`;
  $('#winitSyncSchedule').innerHTML = data.schedule.map(row => {
    const [tone, label] = winitScheduleStates[row.status] || winitScheduleStates.waiting;
    const interval = row.intervalMinutes >= 60 ? `${row.intervalMinutes / 60} 小时` : `${row.intervalMinutes} 分钟`;
    return `<tr><th scope="row">${winitSyncLabels[row.dataset]}</th><td>${syncBadge(tone, label)}</td>
      <td>${interval}</td><td>${syncTime(row.lastSuccessAt)}</td><td>${syncTime(row.nextAt)}</td>
      <td>${esc(row.dataDate) || '—'}</td></tr>`;
  }).join('');
  $('#winitSyncHistory').innerHTML = ['fees', 'outbounds', 'age'].map(dataset => {
    const row = data.history.find(item => item.dataset === dataset);
    if (!row) return '';
    return `<tr><th scope="row">${winitSyncLabels[dataset]}</th><td>${esc(row.start_day)} 至 ${esc(row.end_day)}</td>
      <td>${fmt(row.completed)} / ${fmt(row.days)} 天
        <progress class="winit-backfill-progress" aria-label="${winitSyncLabels[dataset]}历史回补进度" value="${row.completed}" max="${row.days}"></progress></td>
      <td>${fmt(row.rows)} 条</td><td>${row.retrying ? syncBadge('h', `${fmt(row.retrying)} 天`) : '—'}</td>
      <td>${syncTime(row.last_completed_at)}</td></tr>`;
  }).join('') || blankRow(6, '暂无历史回补计划');
  $('#winitSyncAge').innerHTML = sourceRows([
    ['计费日期', data.age?.date || '—'],
    ['有明细的仓库', data.age ? `${fmt(data.age.warehouses)} 个` : '—'],
    ['计费明细', data.age ? `${fmt(data.age.rows)} 条` : '—'],
  ]);
}

function refreshWinitSyncStatus() {
  if (!winitStatusRead) {
    winitStatusRead = api('/api/winit/sync-status', {cache:'no-store', signal:AbortSignal.timeout(10_000)})
      .then(renderWinitSync)
      .catch(() => { $('#winitSyncObserved').textContent = '读取同步状态失败，稍后重试'; })
      .finally(() => { winitStatusRead = null; });
  }
  return winitStatusRead;
}

function updateActivity(pending, importedAt, through) {
  $('#alertTabCount').textContent = fmt(pending);
  $('#pendingCount').textContent = `${fmt(pending)} 单`;
  lastImportAt = importedAt;
  setTopMeta(through);
}

async function loadActivity() {
  if (!allowedView('track')) return;
  return presentReport('activity', '/api/activity', d => updateActivity(d.pendingOrders, d.lastImportAt, META?.range.end),
    {priority:'low'});
}

let renderedHealth = null;
async function loadHealth() {
  return presentReport('health', '/api/health', renderHealth, {}, {oldVisible: Boolean($('#dataKpi').children.length)});
}

function renderHealth(d) {
  if (renderedHealth === d) return;
  renderedHealth = d;
  updateActivity(d.pendingOrders, d.recentImports[0]?.ingested_at, d.range.end);
  const t = d.tracking;
  $('#dataKpi').innerHTML = [
    ['ERP 履约单', fmt(d.orders), `${d.range.start} 至 ${d.range.end}`,'box','blue'],
    ['17TRACK 查询记录', fmt(t.records), '按运单号统计','route','cyan'],
    ['已有轨迹事件', fmt(t.withEvent), '有最新事件时间','check','green'],
    ['登记未匹配', fmt(t.unmatched), '历史详情查询返回未匹配','alert',t.unmatched ? 'warn' : 'green'],
    ['可查看逐条轨迹的运单', fmt(t.detailedNumbers), `${fmt(t.detailedEvents)} 条承运商事件`,'list','violet'],
  ].map(row => metricCard(...row)).join('');
  $('#sourceHealth').innerHTML = [
    ['ERP / WMS', `建单截止 ${d.range.end} · 最近导入 ${dt(lastImportAt)}`],
    ['17TRACK', `最近查询 ${dt(t.lastCheck)} · 历史回补 ${fmt(t.archiveNumbers)} 个运单 · 已查询无轨迹 ${fmt(t.empty)} 个运单`],
    ['业务预警', `${fmt(d.alerts)} 条规则命中 · ${fmt(d.pendingOrders)} 张单待跟进`],
    ['最近后台任务', d.lastJob ? `${d.lastJob.job} · ${dt(d.lastJob.started_at)} · ${d.lastJob.status}` : '暂无运行日志'],
  ].map(([label, value]) => `<div><dt>${label}</dt><dd>${esc(value)}</dd></div>`).join('');
  $('#importBody').innerHTML = d.recentImports.map(row =>
    `<tr><td>${esc(row.filename)}</td><td class="mono">${dt(row.ingested_at)}</td></tr>`).join('') ||
    blankRow(2, '暂无导入记录');
}

function setRulePane(pane, refresh = true) {
  document.querySelectorAll('#ruleTabs [data-rule-pane]').forEach(button => {
    const selected = button.dataset.rulePane === pane;
    button.setAttribute('aria-pressed', String(selected));
    $('#rules-' + button.dataset.rulePane).hidden = !selected;
  });
  $('#refreshRules').hidden = pane === 'definitions';
  $('#reportCacheStatus').hidden = true;
  if (refresh) {
    history.replaceState(null, '', pane === 'winit-sync' ? '#rules-winit-sync' : '#rules');
    run(loadRules);
  }
}

async function loadRuleReference() {
  const path = '/api/reference?v=1';
  const record = reportRecord(path) || await fetchReport(path);
  return record.data;
}

async function loadRules() {
  acceptUpdate();
  if (!$('#rules-definitions').hidden) {
    if (!$('#weekCalendarBody').rows.length) drawWeekCalendar((await loadRuleReference()).weeks);
    return;
  }
  if (!$('#rules-center').hidden) return refreshHubCenter();
  if (!$('#rules-data').hidden) return loadHealth();
  if (!$('#rules-sync').hidden) return refreshSyncStatus();
  if (!$('#rules-winit-sync').hidden) return refreshWinitSyncStatus();
  if (!$('#rules-channel-groups').hidden) return loadChannelGroups();
  if (!$('#rules-dictionary').hidden) {
    if ($('#dictionaryBody').rows.length) return;
    const {trackStatuses} = await loadRuleReference();
    $('#dictionaryBody').innerHTML = trackStatuses.map(row =>
      `<tr><td>${esc(row.label)}</td><td class="mono">${esc(row.status)}</td><td>${esc(row.sub_label)}</td>
        <td class="mono">${esc(row.sub)}</td></tr>`).join('') || blankRow(4, '暂无状态字典');
    return;
  }
  if (!$('#rules-sla').hidden && !slaGroupFilter) {
    await loadMeta();
    if (!slaGroupFilter) {
      slaGroupFilter = multiFilter({
        key: 'channel_group', label: '自定义渠道', options: META.filterOptions.channel_group || [],
      }, () => { syncFilterPreset(slaFilters); renderSLATable(); });
      const host = $('#slaGroupFilter');
      host.append(slaGroupFilter.root);
      slaFilters = {q:$('#slaSearch'), channel_group:slaGroupFilter};
      attachFilterPresets('sla', '渠道 SLA', host, slaFilters, {onApply:renderSLATable});
      renderSLATable();
    }
  }
  return presentReport('rules', '/api/rules', renderRules, {}, {oldVisible: Boolean(RULES)});
}

function renderRules(d) {
  if (RULES === d) return;
  RULES = d;
  $('#ruleAsof').textContent = `数据截止 ${d.asof} · 工作日：${d.workdayRule}`;
  $('#ruleList').innerHTML = (d.rules || []).map(r => `
    <div class="rule">
      <div class="rh">
      <span class="badge ${levelTone(r.level)}">${esc(r.level)}</span>
        <b>${esc(r.name)}</b>
        <span class="cat">${esc(r.category)}</span>
        <span class="badge ${r.enabled ? 'ok' : 'gray'}">${r.enabled ? '已启用' : '已停用'}</span>
        <span class="sp"></span>
        ${can('configure') ? `<button type="button" class="btn ghost sm" data-config-rule="${esc(r.key)}">配置</button>` : ''}
        <button type="button" class="btn ghost sm" data-rule-track="${esc(r.key)}">查看命中</button>
        <span class="hit">主预警 ${fmt(r.hits || 0)} 单</span>
      </div>
      <dl>
        <dt>触发条件</dt><dd>${esc(r.trigger)}</dd>
        <dt>判定依据</dt><dd>${esc(r.basis)}</dd>
        <dt>排除条件</dt><dd>${esc(r.exclude)}</dd>
        <dt>恢复方式</dt><dd>${esc(r.recovery)}</dd>
      </dl>
    </div>`).join('');

  renderSLATable();

  $('#notImpl').innerHTML = (d.notImplemented || []).map(x =>
    `<div class="note"><b>${esc(x.name)}</b><span> · 需要 ${esc(x.need)}</span></div>`).join('');

}

function renderSLATable() {
  const query = $('#slaSearch').value.trim().toLocaleLowerCase();
  const groups = slaGroupFilter?.value || [];
  $('#slaBody').innerHTML = (RULES?.channels || []).filter(row =>
    row.ch.toLocaleLowerCase().includes(query) && (!groups.length || groups.includes(row.channelGroup)))
    .map(r => `<tr>
      <td><b>${esc(r.ch)}</b></td><td>${fmt(r.n)}</td>
      <td>${TIMING_BASIS[r.basis].label}</td><td>${r.target} 天</td><td>${fmt(r.samples)} / ${fmt(r.signed)}</td>
      ${[3, 5, 6].map(day => {
        const target = r.targets[`d${day}`];
        const actual = r[`rate${day}`];
        const tone = actual == null ? 'gray' : actual >= target ? 'ok' : 'h';
        return `<td>${measure(target, '%')} / <span class="badge ${tone}">${measure(actual, '%')}</span></td>`;
      }).join('')}
      <td>${measure(r.avgDays, ' 天')}</td>
      <td><span class="badge ${r.customized ? 'blue' : 'gray'}">${r.customized ? '独立配置' : '沿用初始值'}</span>
        ${can('configure') ? `<button type="button" class="btn ghost sm" data-config-sla="${esc(r.ch)}">编辑</button>` : ''}</td>
    </tr>`).join('') || blankRow(10, '没有符合条件的当前渠道');
}

async function openConfiguration(kind, key) {
  if (!can('configure')) return;
  if (!reportFresh(reportRecord('/api/rules'))) {
    const record = await fetchReport('/api/rules', {}, true);
    renderRules(record.data);
  }
  const isRule = kind === 'rule';
  const item = isRule ? RULES.rules.find(row => row.key === key) : RULES.channels.find(row => row.ch === key);
  if (!item || !can('configure')) return;
  const numberField = (name, label, value, min, max, step = 1) =>
    `<label><span>${label}</span><input name="${name}" type="number" value="${value}" min="${min}" max="${max}" step="${step}" required></label>`;
  activeConfiguration = { isRule, key, hasThreshold: item.threshold != null };
  $('#settingsTitle').textContent = isRule ? item.name : item.ch;
  $('#settingsError').textContent = '';
  $('#settingsFields').innerHTML = isRule ? `
    <label class="settings-check"><input name="enabled" type="checkbox" ${item.enabled ? 'checked' : ''}>启用这条规则</label>
    <label><span>预警级别</span><select name="level">${['紧急', '高', '中'].map(level =>
      `<option${level === item.level ? ' selected' : ''}>${level}</option>`).join('')}</select></label>
    ${item.threshold != null ? numberField('threshold',
      `时效阈值（${esc(item.thresholdUnit)}）`, item.threshold, 0, 3650) : ''}
    <p class="muted settings-hint">${esc(item.basis)}</p>` : `
    <label><span>SLA 计时口径</span><select name="basis" aria-describedby="slaBasisNote">${Object.entries(SLA_TIMING_BASIS)
      .map(([value, option]) => `<option value="${value}"${value === item.basis ? ' selected' : ''}>${option.label}</option>`).join('')}</select></label>
    <p class="muted settings-hint" id="slaBasisNote">${TIMING_BASIS[item.basis].note}</p>
    ${numberField('days', '承诺时效（天）', item.target, 1, 3650)}
    ${[3, 5, 6].map(day => numberField(`d${day}`, `${day} 天达成率目标（%）`, item.targets[`d${day}`], 0, 100, 'any')).join('')}
    <p class="muted settings-hint">适用于履约单的当前渠道，保存后更新 SLA 对比和运输超时预警。</p>`;
  const basis = $('#settingsFields select[name="basis"]');
  if (basis) basis.onchange = () => $('#slaBasisNote').textContent = TIMING_BASIS[basis.value].note;
  $('#settingsDialog').showModal();
}

async function saveConfiguration(event) {
  event.preventDefault();
  if (!can('configure') || !activeConfiguration) return;
  const { isRule, key, hasThreshold } = activeConfiguration;
  const fields = new FormData(event.currentTarget);
  const body = isRule ? { enabled: fields.has('enabled'), level: fields.get('level'),
    threshold: hasThreshold ? Number(fields.get('threshold')) : null } :
    { channel: key, basis: fields.get('basis'), days: Number(fields.get('days')), targets: Object.fromEntries(
      ['d3', 'd5', 'd6'].map(day => [day, Number(fields.get(day))])
    ) };
  const button = $('#settingsSave');
  const cancel = $('#settingsCancel');
  const close = $('#settingsClose');
  [button, cancel, close].forEach(element => element.disabled = true);
  button.textContent = '正在重算…';
  $('#settingsError').textContent = '';
  try {
    await api(isRule ? `/api/rules/business/${encodeURIComponent(key)}` : '/api/rules/channel-sla', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    $('#settingsDialog').close();
    toast('配置已保存，预警已重算');
    await reloadRules();
  } catch (error) {
    if ($('#settingsDialog').open) $('#settingsError').textContent = error.message;
    else toast(error.message);
  } finally {
    [button, cancel, close].forEach(element => element.disabled = false);
    button.textContent = '保存并重算';
  }
}

async function reloadRules() {
  invalidatePages();
  await Promise.all([loadRules(), loadActivity()]);
}

/* ================= 详情抽屉 ================= */
let drawerTrigger = null;

const carrierEventLabels = {
  delivered: ['妥投', 'delivered', 'check'],
  dispatch: ['外出派送', 'dispatch', 'pin'],
  pickup: ['承运商已提取', 'pickup', 'box'],
  collection: ['待自提', 'pickup', 'pin'],
  customsHold: ['疑似卡关', 'attention', 'alert'],
  customsOpen: ['清关中', 'customs', 'globe'],
  customsReleased: ['清关放行', 'customs', 'globe'],
  failure: ['派送失败', 'attention', 'alert'],
  address: ['地址错误', 'attention', 'alert'],
};

function carrierEventLabel(stage, sub, description) {
  if (/(?:^|_)(?:invalid|incorrect|insufficient|incomplete|wrong)address$/i.test(sub) ||
      /\b(?:incorrect|insufficient|invalid|incomplete|wrong|missing|undeliverable)[ /-]+(?:(?:delivery|shipping|street|destination) )?address\b|\baddress (?:is |was )?(?:incorrect|insufficient|invalid|incomplete|wrong|not found|not recognized)\b|\bno such (?:street|number|address)\b|地址(?:错误|有误|不详|无效|不全|不完整|无法识别)/i.test(description)) {
    return carrierEventLabels.address;
  }
  if (sub === 'InTransit_CustomsRequiringInformation' ||
      /clearance delay|customs (?:delay|hold)|held by customs|held in customs|清关延误|海关扣留|清关需补充材料|等待清关资料/i.test(description)) {
    return carrierEventLabels.customsHold;
  }
  if (stage === 'DeliveryFailure' || sub.startsWith('DeliveryFailure_') ||
      /attempted delivery|delivery attempt (?:failed|unsuccessful|made)|delivery failed|not delivered|派送失败|投递失败|未妥投/i.test(description)) {
    return carrierEventLabels.failure;
  }
  if (stage === 'AvailableForPickup' || sub.startsWith('AvailableForPickup_') ||
      /available for (?:pickup|collection)|ready for (?:pickup|collection)|待自提|已到达取件点/i.test(description)) {
    return carrierEventLabels.collection;
  }
  if (stage === 'Delivered' || sub.startsWith('Delivered_') || /^delivered\b|^已签收|^已妥投/i.test(description)) {
    return carrierEventLabels.delivered;
  }
  if (stage === 'OutForDelivery' || sub.startsWith('OutForDelivery_') ||
      /out for delivery|外出派送|正在派送|^派送中/i.test(description)) return carrierEventLabels.dispatch;
  if (stage === 'PickedUp' || sub === 'InTransit_PickedUp' ||
      /^(?:shipment )?picked up\b|^shipment pickup\b|^已揽收|^承运商已提取/i.test(description)) {
    return carrierEventLabels.pickup;
  }
  if (sub === 'InTransit_CustomsReleased' ||
      /shipment release|cleared customs|customs clearance completed|清关完成|海关放行/i.test(description)) {
    return carrierEventLabels.customsReleased;
  }
  if (sub === 'InTransit_CustomsProcessing' || /清关中/i.test(description)) return carrierEventLabels.customsOpen;
  return null;
}

function carrierEventText(stage, sub, description) {
  const label = carrierEventLabel(stage, sub || '', description || '');
  const badge = label ? `<span class="event-label ${label[1]}">${icon(label[2])}${label[0]}</span>` : '';
  const text = description || (label ? '' : '承运商未提供事件描述');
  return `<div class="d carrier-event-text">${badge}${text === label?.[0] ? '' : esc(text)}</div>`;
}

let drawerOrder = null;
let drawerPrefetch = null;
let drawerIntentTimer;
const orderDetailsPath = no => '/api/orders/' + encodeURIComponent(no) +
  (ME.preview ? '?q=' + encodeURIComponent(lastTrackingQuery) : '');

function preloadOrder(no, priority = 'auto') {
  if (drawerPrefetch || drawerOrder || VIEW !== 'track' || document.hidden || navigator.connection?.saveData) return;
  const path = orderDetailsPath(no);
  const cached = pageResponses.get(path);
  if (cached && (!cached.until || cached.until > performance.now())) return;
  drawerPrefetch = readPage(path, {signal: AbortSignal.timeout(12_000), priority})
    .catch(() => {}).finally(() => { drawerPrefetch = null; });
}

function watchOrderIntent(event) {
  const button = event.target.closest('[data-order]');
  if (!button || (event.relatedTarget instanceof Node && button.contains(event.relatedTarget))) return;
  clearTimeout(drawerIntentTimer);
  drawerIntentTimer = setTimeout(() => {
    if (button.isConnected && button.matches(':hover, :focus-visible')) preloadOrder(button.dataset.order);
  }, 120);
}

function orderFields(fields) {
  return `<div class="kv">${fields.map(([label, value, detail]) =>
    `<div class="i">${esc(label)}<b>${esc(value) || '—'}</b>${detail ? `<span class="kv-detail">${esc(detail)}</span>` : ''}</div>`
  ).join('')}</div>`;
}

function orderTrackStatus(order) {
  if (order.轨迹子状态 === 'PostNet_ReceiptDelivered') return '已妥投（PostNet 签收）';
  if (order.轨迹子状态 === 'PostNet_StationDelivered') return '已妥投（PostNet 到站）';
  return order.状态标签 || order.轨迹状态中文 || (order.核对结果 === 'carrier_conflict' ? '承运商待核对' :
    order.WMS签收异常 ? 'WMS 签收时间异常' : order.未注册 ? 'API 账号登记未匹配' :
    order.回补状态 === 'empty' ? '已查询 · 未返回轨迹' :
    order.已签收 ? 'WMS 已签收 · 待核实' : order.签出时间 ? '已出库 · 待同步轨迹' : '无本地查询结果');
}

function setDrawerOrderLink(no) {
  const link = $('#dWmsOrder');
  link.href = 'https://bit.htwig.com/wms/outboard/#/perform/detail?performOrderNo=' + encodeURIComponent(no);
  link.setAttribute('aria-label', `在 WMS 查看履约单 ${no}（新标签页）`);
  link.title = '在 WMS 查看（新标签页）';
  $('#dOrderNo').textContent = no;
}

function showOrderSummary(no, trigger) {
  const special = trackMode === 'special-tracking' ? exceptionRows.find(row => row.order_no === no) : null;
  const alert = ['alerts','archive'].includes(trackMode) ? alertRows.find(row => row.order_no === no) : null;
  const order = trackMode === 'tracking' ? trackRows.find(row => row.履约单号 === no) : null;
  const channel = special?.channel || order?.当前渠道 || alert?.current_channel || order?.物流商 || alert?.carrier;
  const country = order?.目的国中文 || alert?.country;
  const shipped = special?.shipped_at || order?.签出时间 || alert?.shipped_at || alert?.shipped_date;
  const platform = order && (order.平台名称 || (order.平台 && platformName(order.平台)));
  const officialStatus = order ? orderTrackStatus(order) : alert?.track_status &&
    (trackingGroups().find(row => row.v === alert.track_status)?.t || alert.track_status);
  setDrawerOrderLink(no);
  $('#dSub').textContent = [platform, special?.warehouse || order?.仓库 || alert?.warehouse, channel, country].filter(Boolean).join(' · ');
  const fields = [
    ['运单号', special?.waybill || order?.快递单号 || alert?.tracking_no], ['当前物流渠道', channel], ['收货国家', country],
    ['出库（北京时间）', shipped && dt(shipped)], ['轨迹状态', officialStatus],
    ['C 端承运商', order?.C端承运商 || alert?.last_mile || special?.lastmile],
    ['命中规则', special?.name || alert?.rule_cn],
    ...(!ME.preview ? [['履约单创建', (order?.创建时间 || alert?.created_at) && dt(order?.创建时间 || alert?.created_at)], ['客户下单（支付）', (order?.支付时间 || alert?.paid_at) && dt(order?.支付时间 || alert?.paid_at)]] : []),
    ...(!ME.preview && order?.订单号 ? [['订单号', order.订单号]] : []),
  ].filter(([, value]) => value);
  const recent = order?.最新描述 ? `<section class="timeline-panel carrier-timeline" aria-label="最新物流轨迹">
    <h4>${icon('route')}最新物流轨迹 · 当地时间</h4>
    <div class="t">${esc(trackTime(order.最新事件当地时间, order.最新事件时间))}</div>
    ${carrierEventText(order.轨迹状态, order.轨迹子状态, order.最新描述)}
  </section>` : '';
  const body = $('#dBody');
  body.innerHTML = `${fields.length ? orderFields(fields) : ''}${recent}
    <div class="note" id="drawerProgress" role="status">正在加载完整轨迹和履约明细…</div>`;
  body.scrollTop = 0;
  drawerOrder = no;
  drawerTrigger = trigger;
  $('#mask').classList.add('on');
  $('#drawer').classList.add('on');
  $('#drawer').inert = false;
  $('.app').inert = true;
  $('#dClose').focus({preventScroll: true});
}

async function openOrder(no, trigger) {
  if (!allowedView('track')) return toast('当前账号未开通轨迹监控');
  clearTimeout(drawerIntentTimer);
  showOrderSummary(no, trigger);
  await loadOrderDetail(no, orderDetailsPath(no));
}

async function refreshOrder(no) {
  const path = orderDetailsPath(no);
  pageResponses.delete(path);
  if (drawerOrder === no) await loadOrderDetail(no, path, true);
}

async function loadWinitFees(no, host) {
  if (!host || !allowedView('fees')) return;
  try {
    const fees = await api(`/api/winit/orders/${encodeURIComponent(no)}/fees`, {cache:'no-store'});
    if (!host.isConnected || drawerOrder !== no) return;
    const message = winitStatusText[fees.status];
    const amount = totals => Object.entries(totals || {}).map(([currency, value]) =>
      `${esc(currency)} ${esc(value)}`).join(' · ') || '—';
    host.innerHTML = `
      ${message ? `<p class="tip">${message}</p>` : ''}
      ${fees.outbound ? `<p class="tip">万邑通出库单 ${esc(fees.outbound)}</p>` : ''}
      ${fees.firstSeen ? `<p class="tip">首次查到费用 ${syncTime(new Date(fees.firstSeen * 1000).toISOString())}
        ${fees.delaySeconds == null ? '' : ' · ' + (fees.delaySeconds < 0 ? '出库前 ' : '出库后 ') + (Math.abs(fees.delaySeconds)/3600).toFixed(2) + ' 小时'}</p>` : ''}
      ${fees.syncFailed ? '<p class="winit-sync-warning">同步异常，数据截至最近成功同步</p>' : ''}
      ${fees.status === 'billed' ? `<dl class="winit-fee-totals">
        <div><dt>尾程运费</dt><dd>${amount(fees.shipping)}</dd></div>
        <div><dt>已归属费用合计</dt><dd>${amount(fees.totals)}</dd></div>
      </dl>` : ''}
      ${fees.rows?.length ? `<div class="tblwrap drawer-table"><table class="tbl">
        <thead><tr><th scope="col">费用项</th><th scope="col">包裹</th><th scope="col">扣费时间（北京时间）</th><th scope="col">原币金额</th></tr></thead>
        <tbody>${fees.rows.map(row => `<tr><td>${esc(row.name) || '—'}${row.adjustment ? ' · 调整' : ''}
          ${row.source ? `<div class="cell-sub">${esc(feeSourceName(row.source))}</div>` : ''}
          ${row.shared ? '<div class="cell-sub">待拆分，未计入本单</div>' : ''}</td><td>${esc(row.package) || '—'}</td>
          <td>${esc(row.chargedAt) || '—'}</td><td>${esc(row.currency)} ${esc(row.amount)}</td></tr>`).join('')}</tbody>
      </table></div>` : ''}
    `;
  } catch {
    if (host.isConnected && drawerOrder === no) host.textContent = '履约费用读取失败，请重新打开详情重试';
  }
}

function postnetNode(o) {
  if (o.轨迹子状态 === 'PostNet_ReceiptDelivered') return 'PostNet 明确签收';
  if (o.轨迹子状态 === 'PostNet_StationDelivered') return 'PostNet 到站妥投';
  return '';
}

function drawerKeyValues(o, d) {
  const verification = d.verification;
  let lastSuccess;
  if (verification && verification.lastVerified !== verification.lastAttempt) {
    lastSuccess = verification.lastVerified ? `最近成功核对 ${dt(verification.lastVerified)}` : '暂无成功核对';
  }
  const kv = [
    ...(!ME.preview ? [['订单号', o.订单号], ['平台订单号', o.平台订单号]] : []),
    ['运单号', o.快递单号],
    ...(!ME.preview ? [
      ['履约单创建人', o.履约单创建人], ['履约单创建原因', o.履约单创建原因],
      ['签出重', o['签出重/g'] == null ? '—' : `${o['签出重/g'].toLocaleString('zh-CN')} g`],
    ] : []),
    ...(!ME.preview && !ME.openTest && ME.siteAccess ? [['收件人姓名', o.收件人姓名]] : []),
    ['收货国家', o.目的国中文 || o.目的国],
    ...(!ME.preview ? [['州 / 省', o.目的州省], ['城市', o.目的城市], ['邮编', o.目的邮编]] : []),
    ['当前库内节点', ['已取消', '仓库异常'].includes(o.状态) ? o.状态 : o.签出时间 ? '已出库' : o.状态],
    ['ERP 出库单状态', o.状态],
    ...(!ME.preview ? [[`ERP / WMS 妥投（${o.WMS时间口径 || '原始值'}）`, dt(o.WMS妥投时间 || o.签收时间)]] : []),
    ...(!ME.preview && o.WMS签收异常 ? [['WMS 签收校验', '时间异常 · 不计入时效']] : []),
    [postnetNode(o) || '17TRACK 妥投', o.签收当地时间 || o.承运商签收时间 ?
      trackTime(o.签收当地时间, o.承运商签收时间) : '—'],
    ['C 端承运商', o.C端承运商],
    ...(!ME.preview ? [['转单号', o.转单号]] : []),
    ...(postnetNode(o) ? [
      ['妥投判定', postnetNode(o)],
      ['17TRACK 主状态', o.官方主状态 || '—'],
      ['17TRACK 子状态', o.官方子状态 || '—'],
      ...(o.统计妥投北京时间 && o.签出时间 && o.统计妥投北京时间 < o.签出时间 ?
        [['时间核对', '妥投早于出库，不计出库用时']] : []),
    ] : [['17TRACK 主状态', orderTrackStatus(o)], ['17TRACK 子状态', o.轨迹子状态]]),
    ...(verification ? [
      ['最近核对（北京时间）', dt(verification.lastAttempt), lastSuccess],
      ['核对结果', verificationStatus[verification.outcome] || verification.outcome],
    ] : [['最近查询', dt(o.查询时间)]]),
  ];

  return kv;
}

const detailTimings = [];
async function loadOrderDetail(no, path, refresh = false) {
  const started = performance.now();
  const body = $('#dBody');
  let d;
  try {
    d = await latest('drawer', path, {signal: AbortSignal.timeout(12_000), priority: 'high'});
    if (!d) return;
    if (!d.order || d.order.履约单号 !== no) throw new Error('详情数据不完整');
  } catch (error) {
    pageResponses.delete(path);
    if (refresh) throw error;
    const progress = $('#drawerProgress');
    if (!progress || drawerOrder !== no) return;
    progress.textContent = error.name === 'TimeoutError' ? '完整详情加载超时。' : '完整详情加载失败。' + error.message;
    const retry = el('button', 'btn ghost sm', '重试加载详情');
    retry.type = 'button';
    retry.onclick = () => {
      progress.textContent = '正在加载完整轨迹和履约明细…';
      $('#dClose').focus({preventScroll: true});
      run(() => loadOrderDetail(no, path));
    };
    progress.append(' ', retry);
    return;
  }
  const oldScroll = body.scrollTop;
  const o = d.order;
  setDrawerOrderLink(o.履约单号);
  $('#dSub').textContent = [o.平台名称 || platformName(o.平台), o.仓库, o.当前渠道 || o.物流商, o.目的国中文 || o.目的国].filter(Boolean).join(' · ');

  const kv = drawerKeyValues(o, d);
  const isPending = a => a.is_current && ['open', 'claimed', 'handling'].includes(a.state);
  const orderAlerts = d.alerts || [];
  const drawerActions = allowedActions();
  const alertButtons = (a, pending) => {
    const buttons = pending ? drawerActions : drawerActions.filter(([key]) =>
      a.state === (key === 'archive' ? 'archived' : 'resolved'))
      .map(([key]) => ['undo_' + key, key === 'archive' ? '撤销归档' : '撤销标记解决']);
    return buttons.length ? `<div class="actrow">${buttons.map(([key, label]) =>
      `<button type="button" class="btn ghost sm" data-alert-row="${orderAlerts.indexOf(a)}" data-act="${key}">${label}</button>`
    ).join('')}</div>` : '';
  };
  const alertCard = (a, pending) => `
    <div class="note">
      <div class="alert-detail">
        ${a.level ? `<span class="badge ${levelTone(a.level)}">${esc(a.level)}</span>` : ''}
        ${statusPill(a.rule_cn || a.rule, alertStyle(a.rule))}
        <small>${a.is_main == null ? '' : a.is_main ? '主预警' : '次预警'}${a.days == null ? '' : ` · ${measure(a.days, ' 天')}`}</small>
        ${pending ? '' : stateBadge(a.state)}
      </div>
      ${a.evidence && !(a.rule === 'signout_timeout' && a.evidence === 'FS') ? `<p>${esc(a.evidence)}</p>` : ''}
      ${a.handled_by ? `<p>处理人 ${esc(a.handled_by)} · ${esc(syncTime(a.handle_at))}</p>` : ''}
      ${!pending && a.first_seen_at ? `<p>首次留痕 · ${esc(dt(a.first_seen_at))}</p>` : ''}
      ${a.cleared_at ? `<p>不再命中 · ${esc(syncTime(a.cleared_at))}</p>` : ''}
      ${a.handle_note ? `<p>${esc(a.handle_note)}</p>` : ''}
      ${alertButtons(a, pending)}
    </div>`;
  const activeAlerts = orderAlerts.filter(isPending).map(a => alertCard(a, true)).join('');
  const pastAlerts = orderAlerts.filter(a => !isPending(a)).map(a => alertCard(a, false)).join('');

  const milestoneLabels = { InfoReceived: '收到运单信息', Departure: '起运', Arrival: '到达',
    Returning: '退运中', Returned: '已退回' };
  const events = d.events || [];
  const ms = (d.milestones || []).map(m =>
    `<div class="e"><div class="t">${esc(trackTime(m.当地时间, m.时间))}</div>${carrierEventText(m.节点, '', milestoneLabels[m.节点])}</div>`).join('');
  const timeline = events.length ? events.map(event => `
    <div class="e">
      <div class="t">${esc(trackTime(event.当地时间, event.事件时间))}
        ${event.事件承运商 ? ` · ${esc(event.事件承运商)}` : ''}</div>
      ${carrierEventText(event.主状态, event.子状态, event.描述 || milestoneLabels[event.主状态])}
      ${event.地点 ? `<div class="cell-sub">${esc(event.地点)}</div>` : ''}
    </div>`).join('') : ms;
  const timelineLabel = events.length ? `${d.eventSource === 'archive' ? '17TRACK 历史回补' : '承运商逐条事件'} · ${fmt(events.length)} 条 · 当地时间` :
    ms ? '已入库关键节点 · 当地时间' : '暂无已入库的 17TRACK 事件';
  const cancelStamp = o.取消时间 || o.已取消出库单更新时间 || o.取消首次确认时间;
  const cancelLabel = o.取消时间 ? '已取消' : o.已取消出库单更新时间
    ? '已取消（WMS 出库单更新时间）' : '已取消（中枢首次确认）';
  const fulfillmentTimeline = [
    ['客户下单（支付）', o.支付时间], ['创建履约单', o.创建时间],
    ['库内分配', o.分配时间], ['打包', o.打包时间], ['出库（签出）', o.签出时间],
    ...(postnetNode(o) ? [[postnetNode(o), o.统计妥投北京时间]] : []),
    ...(o.状态 === '已取消' ? [[cancelLabel, cancelStamp]] : []),
  ].filter(([, time]) => time).sort((a, b) => String(a[1]).localeCompare(String(b[1])))
    .map(([label, time]) => `<li><b>${label}</b><time datetime="${esc(time)}">${label === cancelLabel ? esc(String(time).replace('T', ' ').slice(0,19)) : dt(time)}</time></li>`).join('');

  const missingCancelTime = o.状态 === '已取消' && !cancelStamp
    ? '<li><b>已取消</b><span>历史取消时间未提供</span></li>' : '';
  const skus = (d.skus || []).map(s =>
    `<tr><td class="mono">${esc(s.sku)}</td><td>${esc(s.商品名称) || '—'}</td><td>${fmt(s.数量)}</td><td>${esc(s.类目) || '—'}</td></tr>`).join('');

  const notes = (d.notes || []).map(n =>
    `<div class="note"><div class="tip">${dt(n.ts)} · ${esc(n.actor)}</div>${esc(n.body)}</div>`).join('')
    || '<div class="tip">暂无备注</div>';

  $('#dBody').innerHTML = `
    ${ME.siteAccess && !ME.preview ? `<div id="localOrderSource" class="drawer-section" style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:8px">
      <span class="tip" role="status">中枢本地数据 · 后台自动同步</span><button class="btn ghost sm" type="button">刷新本地数据</button></div>` : ''}
    <div id="drawerFields">${orderFields(kv)}</div>
    ${ME.preview ? '' : `<div class="sect">待处理预警</div>${activeAlerts || '<p class="note">当前没有待处理预警</p>'}
      ${pastAlerts ? `<div class="sect">历史预警</div>${pastAlerts}` : ''}`}
    <div class="sect drawer-section">
      <span>物流时间线</span>
      ${o.单号归一 ? `<a href="https://t.17track.net/zh-cn#nums=${encodeURIComponent(o.单号归一)}" target="_blank" rel="noopener noreferrer">在 17TRACK 查看 ↗</a>` : ''}
    </div>
    ${fulfillmentTimeline || missingCancelTime ? `<section class="timeline-panel fulfillment-timeline" aria-labelledby="fulfillmentTimelineTitle">
      <h4 id="fulfillmentTimelineTitle">${icon('warehouse')}履约节点（北京时间）</h4><ol>${fulfillmentTimeline}${missingCancelTime}</ol>
    </section>` : ''}
    <section class="timeline-panel carrier-timeline" aria-label="承运商轨迹">
      <h4>${icon('truck')}${timelineLabel}</h4>
      ${!events.length && o.最新描述 ? `<div class="note"><b>最新轨迹</b> · ${esc(trackTime(o.最新事件当地时间, o.最新事件时间))}
        ${carrierEventText(o.轨迹状态, o.轨迹子状态, o.最新描述)}${o.地点 ? `<div class="cell-sub">${esc(o.地点)}</div>` : ''}</div>` : ''}
      ${timeline ? `<div class="tl">${timeline}</div>` : ''}
    </section>
    ${ME.preview ? '' : `<div class="sect">SKU 明细</div>
    <div class="tblwrap drawer-table"><table class="tbl"><thead><tr><th>SKU</th><th>商品名称</th><th>数量</th><th>类目</th></tr></thead>
    <tbody>${skus || blankRow(4, '暂无 SKU 明细')}</tbody></table></div>
    <div class="sect">备注</div>${notes}`}
    ${ME.can_edit ? `<form class="note-form" id="noteForm">
      <input id="noteIn" aria-label="履约备注" placeholder="写一条备注…" maxlength="2000" required>
      <button class="btn sm" type="submit" id="noteSave">保存备注</button>
    </form>` : ''}
    ${ME.preview || !allowedView('fees') ? '' : `<section class="drawer-fees" aria-labelledby="winitFeeTitle">
      <h3 class="sect" id="winitFeeTitle">履约费用</h3>
      <div id="winitFeeContent" aria-live="polite">正在读取费用…</div>
    </section>`}`;
  const localRefresh = $('#localOrderSource button');
  if (localRefresh) localRefresh.onclick = () => run(async () => {
    localRefresh.disabled = true;
    try { await refreshOrder(no); }
    finally { localRefresh.disabled = false; }
  });
  loadWinitFees(no, $('#winitFeeContent'));

  const form = $('#noteForm');
  if (form) form.onsubmit = event => {
    event.preventDefault();
    run(async () => {
      const v = $('#noteIn').value.trim();
      if (!v) return toast('备注不能为空');
      const save = $('#noteSave');
      save.disabled = true;
      try {
        await jsonPost(`/api/orders/${encodeURIComponent(no)}/notes`, { body: v });
        toast('已保存备注');
        await refreshOrder(no);
      } finally { save.disabled = false; }
    });
  };
  $('#dBody').querySelectorAll('button[data-act]').forEach(b => {
    b.onclick = () => run(async () => {
      b.disabled = true;
      try {
        await changeAlerts(b.dataset.act, [alertTarget(orderAlerts[Number(b.dataset.alertRow)])]);
      } finally { b.disabled = false; }
    });
  });
  body.scrollTop = oldScroll;
  if (!refresh) {
    detailTimings.push(performance.now() - started);
    if (detailTimings.length > 20) detailTimings.shift();
  }
}

function closeDrawer() {
  drawerOrder = null;
  pendingRequests.delete('drawer');
  $('#mask').classList.remove('on');
  $('#drawer').classList.remove('on');
  $('#drawer').inert = true;
  $('.app').inert = false;
  if (drawerTrigger?.isConnected) drawerTrigger.focus({preventScroll: true});
}

function setupAccountMenu(root) {
  const trigger = $('#accountTrigger'), panel = $('#accountPanel');
  const items = () => [...panel.querySelectorAll('[role="menuitem"]:not([hidden])')];
  let typed = '', lastKey = 0;
  const place = () => {
    if (panel.hidden) return;
    const box = trigger.getBoundingClientRect();
    panel.dataset.above = String(box.bottom + panel.offsetHeight + 8 > window.innerHeight && box.top > panel.offsetHeight + 8);
  };
  const close = (restore = false) => {
    if (panel.hidden) return;
    panel.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    if (restore) trigger.focus();
  };
  function open(last = false) {
    const available = items();
    if (!available.length) return;
    typed = '';
    panel.hidden = false;
    trigger.setAttribute('aria-expanded', 'true');
    place();
    available[last ? available.length - 1 : 0].focus();
  }
  trigger.addEventListener('click', () => panel.hidden ? open() : close(true));
  trigger.addEventListener('keydown', event => {
    if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    open(event.key === 'ArrowUp');
  });
  panel.addEventListener('keydown', event => {
    const available = items(), index = available.indexOf(document.activeElement);
    if (event.key === 'Tab') { close(true); return; }
    if (event.key === 'Escape') { event.preventDefault(); close(true); return; }
    let next;
    if (event.key === 'ArrowDown') next = (index + 1) % available.length;
    else if (event.key === 'ArrowUp') next = (index + available.length - 1) % available.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = available.length - 1;
    else if (event.key === ' ' && document.activeElement.matches('a')) {
      event.preventDefault(); document.activeElement.click(); return;
    } else if (event.key.length === 1 && event.key !== ' ' && !event.ctrlKey && !event.metaKey && !event.altKey) {
      const now = Date.now();
      typed = (now - lastKey < 500 ? typed : '') + event.key.toLocaleLowerCase();
      lastKey = now;
      const order = [...available.slice(index + 1), ...available.slice(0, index + 1)];
      const candidate = order.find(item => item.textContent.trim().toLocaleLowerCase().startsWith(typed));
      next = available.indexOf(candidate);
    } else return;
    event.preventDefault();
    if (next >= 0) available[next]?.focus();
  });
  panel.addEventListener('click', event => {
    if (event.target.closest('[role="menuitem"]')) close(true);
  });
  document.addEventListener('pointerdown', event => { if (!root.contains(event.target)) close(); });
  document.addEventListener('focusin', event => { if (!root.contains(event.target)) close(); });
  window.addEventListener('resize', place);
}

/* ================= 启动 ================= */
const themedCharts = {
  dash: loadOverviewCharts,
  channels: renderChannelTrend,
  inventory: renderWinitAgeTrends,
  fees: renderWinitFeeTrends,
  complaints: () => {
    void drawComplaintCharts();
    void drawComplaintMom();
  },
  us: () => {
    drawUsMap();
    if (attainmentReport) void drawAttainmentCurve(attainmentReport);
  },
  sku: () => {
    if (skuView.mode === 'product_line') {
      if (skuReport?.comparison) void drawSkuLineChart(skuReport);
      return;
    }
    if (skuReport) void drawSkuTrend(skuReport);
    if (skuCompareResult) void drawSkuComparison(skuCompareResult);
  },
};
const staleThemeCharts = new Set();
function refreshThemedCharts() {
  if (staleThemeCharts.delete(VIEW)) void themedCharts[VIEW]();
}
document.addEventListener('accentchange', () => {
  paintedOverview = null;
  for (const view of Object.keys(themedCharts)) staleThemeCharts.add(view);
  refreshThemedCharts();
});

let todayRunning = false;
function setupTodaySync() {
  const button = $('#todaySync'), status = $('#todayProgress');
  button.hidden = false;
  const clock = ms => new Date(ms).toLocaleTimeString('zh-CN', {timeZone:'Asia/Shanghai',hour12:false,hour:'2-digit',minute:'2-digit'});
  let pause = false;
  button.onclick = async () => {
    if (todayRunning) {
      pause = true;
      status.textContent = '当前时段完成后暂停';
      return;
    }
    todayRunning = true;
    pause = false;
    button.textContent = '暂停同步';
    status.textContent = '正在核对今天最新的履约单…';
    let first = true, day;
    try {
      do {
        const result = await api('/api/wms/today', {method:'POST'});
        day = result.day;
        status.textContent = day + ' 已核对 ' + result.checked + ' 单 · ' +
          (result.done ? '截至 ' + clock(result.high) : '已回溯至 ' + clock(result.fromMs));
        if (first || result.done || pause) {
          pageResponses.clear();
          await revalidateMeta(true).catch(() => {});
          if (VIEW === 'track' && trackMode === 'tracking') {
            if (first) openTracking({date_basis:'created', sort:'创建时间', start:day, end:day});
            else run(loadTrack);
          }
        }
        if (result.done) return;
        first = false;
        if (!pause) await new Promise(resolve => setTimeout(resolve, 1500));
      } while (!pause && VIEW === 'track' && trackMode === 'tracking' &&
        new Date(Date.now()+28800000).toISOString().slice(0,10) === day);
      status.textContent += ' · 已暂停，可继续';
    } catch (error) {
      status.textContent = '同步中断 · ' + error.message;
    } finally {
      todayRunning = false;
      button.textContent = '同步今日新单';
    }
  };
}

function renderFeeIntegrity(snapshot, when) {
  $('.fee-check').hidden = !allowedView('fees');
  if ($('.fee-check').hidden) return;
  const start = $('#feeCheckFrom'), end = $('#feeCheckTo'), body = $('#feeCheckRows');
  const dates = snapshot?.days || [];
  const note = $('#feeCheckNote');
  if (!dates.length) {
    note.textContent = '等待首次核对';
    body.innerHTML = blankRow(7, '暂无已核对的出库数据');
    return;
  }
  const today = new Date(snapshot.at * 1000 + 28800000).toISOString().slice(0,10);
  const back = n => new Date(Date.parse(today) - n*86400000).toISOString().slice(0,10);
  if (!start.value && !end.value) {
    start.value = back(6);
    end.value = today;
  }
  function draw() {
    note.textContent = '按北京时间出库日 · 更新于 ' + when(snapshot.at) +
      (Date.now() / 1000 - snapshot.at > 1800 ? ' · 数据待更新' : '');
    if (start.value && end.value && start.value > end.value) {
      body.innerHTML = blankRow(7, '结束日期不能早于开始日期');
      return;
    }
    const rows = dates.filter(d => (!start.value || d.day >= start.value) && (!end.value || d.day <= end.value));
    body.innerHTML = ['winit', 'yunexpress'].map(source => {
      const group = rows.filter(row => row.source === source);
      const sum = field => group.reduce((n, row) => n + row[field], 0);
      const total = sum('shipped'), matched = sum('matched'), conflict = sum('conflict');
      const rerouted = sum('redirected');
      return `<tr><th scope="row">${esc(feeSourceName(source))}</th>
        <td>${fmt(total)}</td><td>${fmt(matched)}${rerouted ? '<small class="cell-sub">包裹号补配 ' + fmt(rerouted) + '</small>' : ''}</td>
        <td>${fmt(sum('pending'))}</td><td>${fmt(sum('missing'))}</td>
        <td>${conflict ? '<span class="sc-tag sc-warn">' + fmt(conflict) + '</span>' : '0'}</td>
        <td><b>${total ? (matched * 100 / total).toFixed(3) + '%' : '—'}</b></td></tr>`;
    }).join('');
  }
  start.onchange = end.onchange = draw;
  $('#feeCheckWeek').onclick = () => { start.value = back(6); end.value = today; draw(); };
  draw();
}

function renderIntegrity(data, when) {
  const days = $('#integrityDays'), diff = $('#integrityDiff');
  const history = data.integrity || [];
  const changed = r => r.upstream != null && (r.upstream !== r.total || r.upstreamCanceled !== r.canceled);
  const count = (r, n, filter = '') => {
    if (!allowedView('track') || !n) return fmt(n);
    return `<button type="button" class="wi-count" data-day="${esc(r.day)}" data-filter="${filter}">${fmt(n)}</button>`;
  };
  const result = r => {
    if (r.failed) return '<span class="sc-tag sc-err">重试中</span>';
    if (r.upstream == null) return '<span class="tip">待核对</span>';
    if (!changed(r)) return '<span class="sc-tag sc-ok">数量一致</span>';
    const delta = (label, n) => n ? label + (n > 0 ? '少 ' : '多 ') + fmt(Math.abs(n)) : '';
    return '<span class="sc-tag sc-warn">' +
      [delta('中枢总数', r.upstream - r.total), delta('取消', r.upstreamCanceled - r.canceled)].filter(Boolean).join(' · ') + '</span>';
  };
  const root = $('#integrityRows');
  function draw() {
    const selected = history.slice(0, Number(days.value));
    const rows = selected.filter(r => !diff.checked || changed(r) || r.failed);
    $('#integrityNote').textContent = history.length ?
      '已核对 ' + selected.filter(r => r.checked && !r.failed).length + ' / ' + selected.length + ' 天 · ' +
      selected.filter(changed).length + ' 天有差异 · 中枢统计更新于 ' + when(history[0].updated) :
      '等待后台首次核对';
    root.innerHTML = rows.length ? rows.map(r => {
      const time = when(r.cutoff / 1000).slice(-5);
      return `<tr><td>${esc(r.day)}${time === '00:00' ? '' : '<small class="cell-sub">截止 ' + time + '（不含）</small>'}</td>
        <td>${count(r,r.total)}</td><td>${count(r,r.total-r.canceled,'active')}</td>
        <td>${count(r,r.canceled,'canceled')}</td><td>${count(r,r.pending,'unshipped')}</td>
        <td>${fmt(r.upstream)}</td><td>${fmt(r.upstreamCanceled)}</td>
        <td>${result(r)}</td><td>${when(r.checked)}</td></tr>`;
    }).join('') : blankRow(9, history.length ? '当前范围暂无已发现的差异' : '等待后台首次核对');
  }
  root.onclick = event => {
    const button = event.target.closest('[data-day]');
    if (!button) return;
    const {day, filter} = button.dataset;
    const row = history.find(r => r.day === day);
    const last = new Date(row.cutoff - 60000 + 8 * 3600000).toISOString().slice(0,16);
    if (!last.startsWith(day)) return;
    openTracking({date_basis:'created', start:day, end:last, ...(filter === 'unshipped' ?
      {coverage:'unshipped'} : {fulfillment:filter})});
  };
  days.onchange = diff.onchange = draw;
  draw();
}

function renderHubCenter(data) {
  const rows = Object.fromEntries(data.tasks.map(row => [row.job, row]));
  const when = seconds => seconds ? syncTime(new Date(seconds * 1000).toISOString()).slice(5) : '—';
  const span = seconds => seconds < 3600 ? Math.ceil(seconds/60) + ' 分钟' :
    Number((seconds/3600).toFixed(1)) + ' 小时';
  renderIntegrity(data, when);
  renderFeeIntegrity(data.feeIntegrity, when);
  const states = {ok:'正常', check:'待核对', behind:'积压', partial:'部分失败', failed:'失败', stale:'超时',
    waiting:'等待写入', running:'执行中', unknown:'未运行'};
  const needs = job => !['ok','running'].includes(job.status);
  const issues = data.channels.flatMap(group => group.jobs).filter(needs).length;
  const health = $('#scHealth');
  health.textContent = (data.worker ? '后台在线' : '未检测到后台心跳') +
    (issues ? ' · ' + issues + ' 项需关注' : data.worker ? ' · 任务运行正常' : '');
  health.classList.toggle('sc-offline', !data.worker);
  $('#scTime').textContent = '北京时间 ' + when(data.now) + ' 更新 · 同步进度每 30 秒更新';
  if (detailTimings.length) {
    const fast = detailTimings.filter(ms => ms <= 2000).length;
    $('#scTime').textContent += ` · 本页最近 ${detailTimings.length} 次成功加载履约详情，${fast} 次在 2 秒内`;
  }
  const audit = $('#scAudit'), a = data.audit;
  audit.hidden = !a;
  if (a) {
    const days = values => values.length ? values.slice(0, 4).join('、') + (values.length > 4 ? ' 等 ' + values.length + ' 天' : '') : '无';
    audit.querySelector('summary').textContent = '历史数据核对 · ' + when(a.at);
    const tasks = data.channels.flatMap(c => c.jobs);
    const review = tasks.find(j => j.job === 'wms_review')?.review;
    const late = tasks.find(j => j.job === 'wms_late')?.late;
    audit.querySelector('p').textContent = [
      late && ('近 72 小时按创建、签出、签收分时段核对 · 上游多 ' + fmt(late.missing) + ' 条 · 站内多 ' + fmt(late.extra) + ' 条，按各时段最近一次检查统计'),
      review && ('WMS 未返回 ' + fmt(review.missing || 0) + ' 单，独立重试'),
      review && ('近 30 天未出库单 · 本批开始前待查 ' + fmt(review.eligible) + ' 单，其中未轮查 ' + fmt(review.unseen) + ' 单，最早复核 ' + when(review.oldest)),
      '履约件数或明细行数不符 ' + a.items + ' 单', '预警单号或规则不符 ' + a.alerts + ' 条',
      'WMS 签收时间异常 ' + a.anomalies + ' 单，其中 17TRACK 已确认妥投 ' + a.supported + ' 单',
      '超过 5 个月的轨迹待复核 ' + fmt(a.historical) + ' 单', '库存快照缺日 ' + days(a.stock), '万邑通账单无记录日期 ' + days(a.fees),
      '账单待重试 ' + days(a.retry), '只核对站内数据及首末日期之间的缺口，无账单日可能没有业务'
    ].filter(Boolean).join('\n');
  }
  const filter = $('#scFilter'), root = $('#scRows');
  function coverage(job, row) {
    if (job.job === 'track17') {
      const m = job.tracking;
      const label = m?.active ? '批前 1 小时覆盖 ' + (100*m.checked60/m.active).toFixed(1) + '%' : '活跃单每小时复查';
      return label + (row.due ? ' · 待续查 ' + fmt(row.due) : '');
    }
    if (job.job === 'wms_late') return job.late ? '核对 ' + job.late.windows + ' / 216 时段 · 差 ' + (job.late.missing + job.late.extra) : '近 72 小时';
    if (job.job === 'yunexpress') return job.checked ? '上次查单 ' + when(job.checked) : '暂无查单';
    if (job.job === 'track17_history') return row.due == null ? '—' : row.due + ' 单待复核';
    if (job.job === 'yunexpress_history') return '30 天前 · 到期复核';
    if (job.job === 'daily_check') return '历史数据核对';
    if (job.job === 'winit_recent') return '近 1 小时 · 新增及补录';
    if (job.day) return job.day;
    if (job.job === 'wms_completion') return '仅确认已完成 · 每批最多 120 单';
    if (job.job === 'wms_cancel_times') return '从新到旧 · 每批最多 50 单';
    if (job.job === 'wms_integrity') return row.due ? fmt(row.due) + ' 天有差异' : '近 30 天 · 逐日轮查';
    if (job.job === 'wms_review') return job.review ? '本批前待查 ' + fmt(job.review.eligible) + ' · 批后待查 ' + fmt(row.due ?? job.review.eligible) + ' · 未返回 ' + fmt(job.review.missing || 0) : '近 30 天 · 未出库';
    return when(row.cursor_ms / 1000);
  }
  function draw() {
    const body = data.channels.map(group => {
      const jobs = group.jobs.filter(j => !filter.checked || needs(j));
      if (!jobs.length) return '';
      const details = jobs.some(j => j.job === 'track17') ? '<button type="button" data-open="sync">轨迹详情 →</button>' :
        jobs.some(j => j.job.startsWith('winit_')) && allowedView('inventory') ?
          '<button type="button" data-open="winit-sync">海外仓详情 →</button>' : '';
      const label = '<div class="sc-group">' + esc(group.name) + details + '</div>';
      return '<div class="sc-section">' + label + '<div>' + jobs.map(job => {
        const row = rows[job.job] || {};
        const tone = ['failed','partial','stale'].includes(job.status) ? 'err' :
          needs(job) ? 'warn' : job.status === 'running' ? 'run' : 'ok';
        const count = row.processed == null || row.state === 'failed' ? '—' : row.processed.toLocaleString('zh-CN');
        const lag = job.lag ? ' · ' + span(job.lag) : '';
        return '<div class="sc-line"><strong>' + esc(job.label) + '</strong>' +
          '<span class="sc-tag sc-' + tone + '">' + esc((states[job.status] || '未知') + lag) + '</span>' +
          '<span data-title="数据进度">' + esc(coverage(job,row)) + '</span>' +
          '<span data-title="最近成功">' + when(row.success) + '</span>' +
          '<span data-title="本批处理" title="' + (row.duration == null || row.state === 'running' ? '' : '耗时 ' + Number(row.duration) + ' 秒') +
          '">' + esc(count) + '</span><span data-title="检查间隔">' + (job.seconds ? span(job.seconds) : '—') + '</span></div>';
      }).join('') + '</div></div>';
    }).join('');
    root.innerHTML = body ? '<div class="sc-section sc-label"><div>渠道</div><div class="sc-line"><span>任务</span><span>状态</span><span>数据进度</span><span>最近成功</span><span>本批处理</span><span>检查间隔</span></div></div>' + body :
      '<p class="tip">' + (data.worker ? '当前没有需关注的任务' : '后台心跳中断，以上次执行结果为准') + '</p>';
  }
  filter.onchange = draw;
  root.onclick = event => {
    const pane = event.target.closest('[data-open]')?.dataset.open;
    if (pane === 'sync' || (pane === 'winit-sync' && allowedView('inventory'))) setRulePane(pane);
  };
  draw();
}

let refreshHubCenter;
function setupHubSync() {
  refreshHubCenter = async () => {
    try {
      renderHubCenter(await api('/api/wms/sync-status', {cache:'no-store'}));
    } catch (error) {
      $('#scHealth').textContent = '状态读取失败，请稍后刷新';
      $('#scTime').textContent = '';
      $('#scRows').replaceChildren();
      $('#integrityNote').textContent = '核对结果暂时无法读取';
      $('#integrityRows').replaceChildren();
      throw error;
    }
  };
  $('[data-rule-pane="center"]').hidden = false;
  for (const key of ['sync','winit-sync']) {
    $('[data-rule-pane="' + key + '"]').hidden = true;
    const back = $('#rules-' + key + ' .sc-back');
    back.hidden = false;
    back.querySelector('button').onclick = () => setRulePane('center');
  }
  setRulePane('center', false);
}

run(async function boot() {
  setupReportNotes();
  setupSegmentedSwitches();
  $('#breadcrumbHome').onclick = event => {
    if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    event.preventDefault();
    showView('dash');
  };
  ME = await api('/api/me');
  let v = location.hash.slice(1);
  if (ME.rights) {
    for (const button of document.querySelectorAll('#nav [data-v]')) button.hidden = !allowedView(button.dataset.v);
    $('#openPending').hidden = !allowedView('track');
    $('[data-rule-pane="winit-sync"]').hidden = !allowedView('inventory');
    if (v === 'rules-winit-sync' && !allowedView('inventory')) v = 'rules';
    if (!allowedView(routeView(v))) v = Object.keys(VIEW_META).find(allowedView);
    if (!v && !allowedView('dash')) return location.replace('/my-access');
  }
  if (v === 'complaints-mom') {
    complaintMode = 'mom';
    jumpToComplaintMom = true;
  }
  const fromPatrol = v === 'patrol';
  if (fromPatrol) v='track';
  if (ME.logisticsAgent && !ME.preview && allowedView('track')) {
    window.logisticsChat(api, () => drawerOrder, (no,trigger) => {
      if (drawerOrder && drawerOrder !== no) closeDrawer();
      if (drawerOrder !== no) run(() => openOrder(no,trigger));
    }, () => VIEW === 'channels' ? '渠道时效' : VIEW === 'track' && trackMode === 'alerts' ? '预警处理' : '轨迹监控');
  }
  if (['alerts','archive','special-tracking','channel-exceptions'].includes(v))
    setTrackMode(v === 'channel-exceptions' ? 'special-tracking' : v);
  if (v === 'regions-other') setRegionMarket('other');
  if (v === 'complaints-mom') {complaintMode='mom';jumpToComplaintMom=true;}
  if (!['complaints','inventory','fees'].includes(routeView(v))) displayView(routeView(v));
  if (['channels-lastmile','channels-group'].includes(v)) {
    channelTabOverride = v.slice('channels-'.length);
    setChannelDimension(channelTabOverride);
  }
  if (v === 'fees' && !defaultFilterPreset('fulfillment-fees')) {
    const path = defaultFeePath(winitFeePage, winitFeePageSize);
    const controller = new AbortController();
    const response = fetchFeeResponse(path, controller.signal);
    response.catch(() => {});
    initialFeeRead = {path, controller, response, summary:requestInitialFeeSummary(controller.signal)};
  }
  if (ME.wmsFulfillmentSync && allowedView('rules')) {
    setupHubSync();
    if (allowedView('track')) setupTodaySync();
  }
  if (ME.preview) {
    initialFeeRead?.controller.abort();
    initialFeeRead = null;
  }
  $('#updateReport').hidden = Boolean(ME.preview);
  $('#updateReport').onclick = () => run(updateReport);
  if (ME.dataRevision) {
    dataRevision = ME.dataRevision;
    revisionCheckedAt = performance.now();
  }
  setTrackMode(v === 'channel-exceptions' ? 'special-tracking' :
    (['alerts', 'archive', 'special-tracking'].includes(v) ? v : 'tracking'));
  for (const view of ['complaints','inventory','fees']) $(`[data-v="${view}"]`).hidden = ME.businessReports?.[view] !== true;
  const accountMenu = $('#accountMenu');
  const accessLink = $('#siteAccess');
  $('#accessShortcut').hidden = !(ME.siteAccess && ME.role === 'admin');
  $('#accountAvatar').textContent = Array.from(ME.display_name || '我')[0];
  const canSignOut = !ME.preview && !ME.openTest;
  accessLink.hidden = !ME.siteAccess;

  $('#cloudSharing').hidden = !ME.cloudSharing;
  $('#logout').hidden = !canSignOut;
  accountMenu.hidden = !(ME.siteAccess || ME.cloudSharing || canSignOut);
  $('#accountDivider').hidden = !(canSignOut && (ME.siteAccess || ME.cloudSharing));
  setupAccountMenu(accountMenu);
  $('#openChannelGroups').hidden = !can('configure');
  $('#channelGroupAction').hidden = !can('configure');
  for (const id of ['exportTrack', 'exportAlerts', 'exportTrackZip', 'exportAlertsZip', 'exportChannels', 'exportChannelRates', 'exportChannelGroups']) {
    document.getElementById(id).hidden = !can('export');
  }
  if (!ME.preview) $('#currentChannelTip').textContent += ' · 点击渠道查看履约单';
  if (ME.preview) {
    for (const selector of ['[data-v="rules"]', '[data-v="us"]', '[data-v="sku"]', '[data-v="inventory"]', '[data-v="fees"]', '[data-v="complaints"]', '#openPending',
      '#trackTabs', '#trackExport', '#trackAlertHeading']) {
      $(selector).hidden = true;
    }
    $('#trackIntro').textContent = '输入完整单号查看物流状态和时间线';
  }
  $('#who').textContent = ME.preview || ME.openTest ? ME.display_name : `${ME.display_name} · ${ME.role === 'admin' ? '管理员' : ME.role_label}`;
  $('#batchAction').append(...allowedActions().map(([key, label]) => new Option(label, key)));
  $('#batchAction').hidden = !ME.can_edit;
  $('#applyBatch').hidden = !ME.can_edit;
  document.querySelectorAll('#nav button').forEach(b => b.onclick = () => showView(b.dataset.v));
  channelTrendPicker = setupChannelSearch($('#channelTrendKey'), '趋势渠道', () => run(loadChannelTrend));
  mapChannelPicker = setupChannelSearch($('#usMapChannel'), '地图渠道', channel => {
    usView.channel = channel;
    renderUsReport();
  });
  setupUsControls();
  setupSkuControls();
  setupWinitControls(v);
  setupAttainmentControls();
  new IntersectionObserver(([entry]) => {
    regionSegmentsVisible = entry.isIntersecting;
    if (regionSegmentsVisible) loadVisibleRegionSegments();
  }, {rootMargin:'120px 0px'}).observe($('#regionSegmentsPanel'));
  setupTrackExceptionControls();
  new IntersectionObserver(([entry]) => {
    channelTrendVisible = entry.isIntersecting;
    if (channelTrendVisible) run(loadChannelTrend);
  }, {rootMargin:'100px 0px'}).observe($('#channelTrend'));
  $('#dashTimingBasis').onclick = event => {
    const selected = event.target.closest('[data-basis]');
    if (!selected || selected.dataset.basis === overviewTimingBasis) return;
    overviewTimingBasis = selected.dataset.basis;
    $('#dashTimingBasis').querySelectorAll('button').forEach(button => setSwitchChoice(button, button === selected));
    void loadOverviewTiming();
  };
  channelMemberPicker = setupChannelMemberPicker();
  $('#channelMemberDimension').onclick = event => {
    const button = event.target.closest('[data-member-dimension]');
    if (!button || channelMemberDimension === button.dataset.memberDimension) return;
    channelMemberDimension = button.dataset.memberDimension;
    $('#channelMemberDimension').querySelectorAll('button').forEach(item =>
      setSwitchChoice(item, item === button));
    channelMemberPicker.close();
    if (channelMemberDimension === 'current') channelMemberSelection.channel = '';
    renderChannelMembers();
  };
  $('#channelTrendPeriod').onclick = event => {
    const selected = event.target.closest('[data-period]');
    if (!selected || selected.dataset.period === channelTrendPeriod) return;
    channelTrendPeriod = selected.dataset.period;
    $('#channelTrendPeriod').querySelectorAll('button').forEach(button =>
      setSwitchChoice(button, button === selected));
    renderChannelTrend();
  };
  const periods = [...document.querySelectorAll('#dailyPeriod button')];
  periods.forEach(button => button.onclick = () => {
    if (trend.span === Number(button.dataset.days)) return;
    trend.span = Number(button.dataset.days);
    periods.forEach(item => setSwitchChoice(item, item === button));
    drawDailyVolume();
  });
  const dailyBases = [...document.querySelectorAll('#dailyBasis button')];
  dailyBases.forEach(button => button.onclick = () => {
    const basis = button.dataset.dateBasis;
    if (trend.basis === basis) return;
    trend.basis = basis;
    dailyBases.forEach(item => setSwitchChoice(item, item === button));
    drawDailyVolume();
  });
  document.querySelectorAll('#trackTabs [data-mode]').forEach(btn => btn.onclick = () => {
    setTrackMode(btn.dataset.mode);
    showView('track');
  });
  document.querySelectorAll('#ruleTabs [data-rule-pane]').forEach(btn => btn.onclick = () => setRulePane(btn.dataset.rulePane));
  $('#winitSyncAgeLink').onclick = event => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    setWinitMode('age');
    showView('inventory');
  };
  $('#startFullPull').onclick = () => run(startFullPull);
  setInterval(() => {
    if (VIEW !== 'rules' || document.hidden) return;
    if (!$('#rules-center').hidden) run(refreshHubCenter);
    if (!$('#rules-sync').hidden) refreshSyncStatus();
    if (!$('#rules-winit-sync').hidden) refreshWinitSyncStatus();
  }, 30_000);
  setInterval(() => { if (!ME.preview && !document.hidden) refreshDataRevision(); }, 15_000);
  if (!ME.preview && !dataRevision) refreshDataRevision();
  $('#openPending').onclick = () => run(async () => {
    await loadMeta();
    setTrackMode('alerts');
    prepareAlerts();
    showView('track');
  });
  $('#trackChips').onclick = event => {
    const target = event.target.closest('[data-track-status]');
    if (target) toggleTrackStatus(target.dataset.trackStatus);
  };
  $('#alertChips').onclick = event => {
    const target = event.target.closest('[data-alert-rule]');
    if (target) {
      AF.rule.value = AF.rule.value === target.dataset.alertRule ? '' : target.dataset.alertRule;
      syncFilterPreset(AF);
      run(loadAlerts);
    }
  };
  const orderClick = event => {
    const button = event.target.closest('[data-order]');
    if (button) openOrder(button.dataset.order, button).catch(error => toast(error.message));
  };
  for (const list of [$('#trackBody'), $('#alertBody'), $('#trackExceptionBody')]) {
    list.onclick = orderClick;
    list.addEventListener('pointerover', watchOrderIntent);
    list.addEventListener('focusin', watchOrderIntent);
  }
  $('#openTrackAnalysis').hidden = ME.preview;
  $('#openTrackAnalysis').onclick = () => run(async () => {
    await loadTrackFilters();
    if (TF && VIEW === 'track' && trackMode === 'tracking') openTrackAnalysis();
  });
  $('#refreshTrackAnalysis').onclick = () => run(analyzeTrack);
  $('#interpretTrackAnalysis').onclick = () => run(() => analyzeTrack({interpret: true}));
  $('#trackAnalysisDialog').addEventListener('close', () => trackAnalysisRequest?.abort());
  $('#trackAnalysisResult').onclick = event => {
    const button = event.target.closest('[data-track-analysis-order]');
    if (!button) return;
    $('#trackAnalysisDialog').close();
    run(() => openOrder(button.dataset.trackAnalysisOrder, $('#openTrackAnalysis')));
  };
  $('#alertBody').onchange = refreshSelection;
  $('#batchAction').onchange = refreshSelection;
  $('#applyBatch').onclick = () => run(applyBatch);
  $('#selectPage').onchange = event => {
    $('#alertBody').querySelectorAll('[data-alert-index]').forEach(box => box.checked = event.target.checked);
    refreshSelection();
  };
  $('#channelResults').onclick = event => {
    const button = event.target.closest('[data-channel-track]');
    if (button) {
      const dimension = renderedChannels?.dimension === 'group' ? 'channel_group' : 'lastmile';
      openTracking({...renderedChannelFilters, fulfillment:'channel_coverage', [dimension]:button.dataset.channelTrack});
    }
  };
  $('#channelDimension').onclick = event => {
    const button = event.target.closest('button[data-dimension]');
    if (!button || channelDimension === button.dataset.dimension) return;
    if (!CF) channelTabOverride = button.dataset.dimension;
    setChannelDimension(button.dataset.dimension);
    if (CF) syncFilterPreset(CF);
    showView('channels');
  };
  $('#dispatchClock').onclick = event => {
    const button = event.target.closest('button[data-clock]');
    if (!button || button.dataset.clock === dispatchClock || !renderedChannels) return;
    dispatchClock = button.dataset.clock;
    $('#dispatchClock').querySelectorAll('button').forEach(item => setSwitchChoice(item, item === button));
    renderDispatchReport(renderedChannels, channelRows);
  };
  $('#channelDayMode').onclick = event => {
    const button = event.target.closest('button[data-day-mode]');
    if (!button || channelDayMode === button.dataset.dayMode) return;
    channelDayMode = button.dataset.dayMode;
    syncChannelTimingControls();
    syncFilterPreset(CF);
    if (renderedChannels) renderChannelRates(renderedChannels, channelRows);
    renderChannelTrend();
    renderChannelMembers();
  };
  $('#channelBasis').onclick = event => {
    const button = event.target.closest('button[data-basis]');
    if (!CF || !button || channelBasis === button.dataset.basis) return;
    channelBasis = button.dataset.basis;
    syncChannelTimingControls();
    syncFilterPreset(CF);
    scheduleReport('channels', loadChannels);
  };
  $('#ruleList').onclick = event => {
    const config = event.target.closest('[data-config-rule]');
    if (config) return run(() => openConfiguration('rule', config.dataset.configRule));
    const button = event.target.closest('[data-rule-track]');
    if (button) run(async () => {
      await loadMeta();
      setTrackMode('alerts');
      prepareAlerts();
      AF.rule.value = button.dataset.ruleTrack;
      syncFilterPreset(AF);
      showView('track');
    });
  };
  $('#slaSearch').oninput = () => { syncFilterPreset(slaFilters); renderSLATable(); };
  $('#slaBody').onclick = event => {
    const config = event.target.closest('[data-config-sla]');
    if (config) run(() => openConfiguration('sla', config.dataset.configSla));
  };
  $('#settingsForm').onsubmit = saveConfiguration;
  $('#openChannelGroups').onclick = event => {
    const button = event.currentTarget;
    run(() => openChannelGroups(button));
  };
  $('#exportChannelGroups').onclick = function () { run(() => downloadReport(this, 'channel-groups')); };
  $('#channelGroupRulesBody').onclick = event => {
    const button = event.target.closest('[data-edit-group]');
    if (button) run(() => openChannelGroups(button, button.dataset.editGroup));
  };
  $('#channelGroupsClose').onclick = () => $('#channelGroupsDialog').close();
  $('#channelGroupChoice').onchange = editChannelGroup;
  $('#channelGroupSearch').oninput = renderChannelGroupOptions;
  $('#channelGroupsForm').onsubmit = event => { event.preventDefault(); run(() => saveChannelGroup(false)); };
  $('#channelGroupRemove').onclick = () => run(() => saveChannelGroup(true));
  $('#channelGroupsDialog').oncancel = event => { if ($('#channelGroupSave').disabled) event.preventDefault(); };
  $('#settingsCancel').onclick = $('#settingsClose').onclick = () => $('#settingsDialog').close();
  $('#settingsDialog').addEventListener('cancel', event => {
    if ($('#settingsSave').disabled) event.preventDefault();
  });
  $('#refreshRules').onclick = () => run(async () => {
    await reloadRules();
    toast('已刷新数据与规则');
  });
  $('#exportTrack').onclick = function () {
    run(() => trackExportQuery ? downloadReport(this, 'track', trackExportQuery) : toast('当前没有可导出的数据'));
  };
  $('#exportTrackZip').onclick = function () {
    run(() => trackExportQuery ? downloadReport(this, 'track', trackExportQuery + '&tracks=true') : toast('当前没有可导出的数据'));
  };
  $('#exportAlerts').onclick = function () {
    run(() => alertsExportQuery ? downloadReport(this, 'alerts', alertsExportQuery) : toast('当前没有可导出的数据'));
  };
  $('#exportAlertsZip').onclick = function () {
    run(() => alertsExportQuery ? downloadReport(this, 'alerts', alertsExportQuery + '&tracks=true') : toast('当前没有可导出的数据'));
  };
  for (const id of ['exportChannels','exportChannelRates']) document.getElementById(id).onclick = function () {
    run(() => {
      if (!channelsExportQuery) return toast('当前没有可导出的数据');
      const query = new URLSearchParams(channelsExportQuery);
      query.set('day_mode', channelDayMode);
      if (id === 'exportChannelRates') query.set('report_type','rates');
      return downloadReport(this, 'channels', query);
    });
  };
  $('#dClose').onclick = closeDrawer;
  $('#mask').onclick = closeDrawer;
  $('#drawer').addEventListener('keydown', event => keepFocusInside(event, $('#drawer')));
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || $('#logisticsPatrol').open) return;
    if ($('#drawer').classList.contains('on')) closeDrawer();
    for (const filter of document.querySelectorAll('.multi-filter[open]')) {
      filter.open = false;
      filter.querySelector('summary').focus();
    }
  });
  document.addEventListener('click', event => {
    for (const filter of document.querySelectorAll('.multi-filter[open]')) {
      if (!filter.contains(event.target)) filter.open = false;
    }
  });
  $('#logout').onclick = () => run(async () => { await api('/api/logout', { method: 'POST' }); location.replace('/login?signed_out=1'); });
  if (v === 'rules-winit-sync') setRulePane('winit-sync', false);
  if (v === 'detailed') openTracking({ coverage: 'detailed', sort: '逐条事件数' });
  else showView(routeView(v));
  if (fromPatrol && !$('#askLogistics').hidden) $('#askLogistics').click();
  window.addEventListener('resize', resizeVisibleCharts);
  document.addEventListener('densitychange', resizeVisibleCharts);
});
