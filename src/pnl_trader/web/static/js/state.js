// Centralized UI State, Shared Formatters, Render Cache, and Core DOM Helpers

export const PERIOD_LABELS = { '24h': '24 小时', '7d': '7 天', '30d': '30 天' };
export const DRAWDOWN_PERIOD_LABELS = { '24h': '最近 24 小时', '7d': '最近 7 天', '30d': '最近 30 天' };

export const VALID_PERIODS = new Set(['24h', '7d', '30d']);
export const VALID_VIEWS = new Set(['positions', 'fills', 'ranking']);
export const VALID_TIER_FILTERS = new Set(['ALL', 'T1', 'T2', 'T3', 'REDUCING', 'CLOSING']);
export const VALID_PNL_FILTERS = new Set(['ALL', 'PROFIT', 'LOSS']);
export const VALID_FILLS_LIMITS = new Set([12, 50, 200]);
export const VALID_SORT_KEYS = new Set([
  'symbol',
  'tier',
  'scan_price',
  'tp_distance_pct',
  'risk_distance_pct',
  'entry_notional',
  'estimated_unrealized_pnl',
  'pnl_pct',
]);
export const VALID_SORT_DIRECTIONS = new Set(['asc', 'desc']);

export const DEFAULT_PREFS = {
  period: '7d',
  view: 'positions',
  tier: 'ALL',
  pnl: 'ALL',
  sort: 'tier',
  dir: 'desc',
  limit: 12,
  q: '',
};

const PREFS_STORAGE_KEY = 'pnl_dashboard_prefs_v1';

export const state = {
  allPositions: [],
  rankingSymbols: [],
  pendingCloseFills: 0,
  currentTierFilter: DEFAULT_PREFS.tier,
  currentPnlFilter: DEFAULT_PREFS.pnl,
  currentPeriod: DEFAULT_PREFS.period,
  displayedPeriod: DEFAULT_PREFS.period,
  lastSyncedAtMs: null,
  lastSnapshotCapturedAtMs: null,
  lastSnapshotIsCurrentSlot: true,
  chartHistoryPoints: [],
  ledgerAvailable: false,
  tradingUptimeBaseSeconds: null,
  tradingUptimeUpdatedAt: 0,
  currentView: DEFAULT_PREFS.view,
  rawBuyFills: [],
  rawSellFills: [],
  fillsLimit: DEFAULT_PREFS.limit,
  currentSortKey: DEFAULT_PREFS.sort,
  currentSortDirection: DEFAULT_PREFS.dir,
  searchQuery: DEFAULT_PREFS.q,
  highlightedSymbol: null,
  expandedSymbols: new Set(),
};

function sanitizePrefs(raw) {
  if (!raw || typeof raw !== 'object') return {};
  const next = {};
  if (VALID_PERIODS.has(raw.period)) next.period = raw.period;
  if (VALID_VIEWS.has(raw.view)) next.view = raw.view;
  if (VALID_TIER_FILTERS.has(raw.tier)) next.tier = raw.tier;
  if (VALID_PNL_FILTERS.has(raw.pnl)) next.pnl = raw.pnl;
  if (VALID_SORT_KEYS.has(raw.sort)) next.sort = raw.sort;
  if (VALID_SORT_DIRECTIONS.has(raw.dir)) next.dir = raw.dir;
  const parsedLimit = Number(raw.limit);
  if (VALID_FILLS_LIMITS.has(parsedLimit)) next.limit = parsedLimit;
  if (typeof raw.q === 'string') {
    next.q = raw.q.trim().toUpperCase().slice(0, 32);
  }
  return next;
}

export function hydratePersistedState() {
  let stored = {};
  try {
    const raw = window.localStorage.getItem(PREFS_STORAGE_KEY);
    if (raw) stored = sanitizePrefs(JSON.parse(raw));
  } catch {
    stored = {};
  }

  const params = new URLSearchParams(window.location.search);
  const fromUrl = sanitizePrefs({
    period: params.get('period'),
    view: params.get('view'),
    tier: params.get('tier'),
    pnl: params.get('pnl'),
    sort: params.get('sort'),
    dir: params.get('dir'),
    limit: params.get('limit'),
    q: params.has('q') ? params.get('q') : undefined,
  });

  const merged = { ...DEFAULT_PREFS, ...stored, ...fromUrl };
  state.currentPeriod = merged.period;
  state.displayedPeriod = merged.period;
  state.currentView = merged.view;
  state.currentTierFilter = merged.tier;
  state.currentPnlFilter = merged.pnl;
  state.currentSortKey = merged.sort;
  state.currentSortDirection = merged.dir;
  state.fillsLimit = merged.limit;
  state.searchQuery = merged.q;
}

export function persistViewState() {
  const snapshot = {
    period: state.currentPeriod,
    view: state.currentView,
    tier: state.currentTierFilter,
    pnl: state.currentPnlFilter,
    sort: state.currentSortKey,
    dir: state.currentSortDirection,
    limit: state.fillsLimit,
    q: state.searchQuery,
  };

  try {
    window.localStorage.setItem(PREFS_STORAGE_KEY, JSON.stringify(snapshot));
  } catch {
    // Ignore storage unavailability in restricted browser contexts.
  }

  if (typeof window.history?.replaceState !== 'function') return;
  const params = new URLSearchParams(window.location.search);
  for (const [key, defaultVal] of Object.entries(DEFAULT_PREFS)) {
    const val = snapshot[key];
    if (val === defaultVal || val === '' || val === null || val === undefined) {
      params.delete(key);
    } else {
      params.set(key, String(val));
    }
  }
  const qs = params.toString();
  const nextUrl = `${window.location.pathname}${qs ? `?${qs}` : ''}${window.location.hash}`;
  const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`;
  if (nextUrl !== currentUrl) {
    window.history.replaceState(null, '', nextUrl);
  }
}

const BEIJING_TIMEZONE = 'Asia/Shanghai';

const beijingDateTimeFmt = new Intl.DateTimeFormat('zh-CN', {
  timeZone: BEIJING_TIMEZONE,
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false,
});

const beijingDateHmFmt = new Intl.DateTimeFormat('zh-CN', {
  timeZone: BEIJING_TIMEZONE,
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
});

const beijingShortDateTimeFmt = new Intl.DateTimeFormat('zh-CN', {
  timeZone: BEIJING_TIMEZONE,
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
});

const beijingTimeFmt = new Intl.DateTimeFormat('zh-CN', {
  timeZone: BEIJING_TIMEZONE,
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false,
});

const beijingHmFmt = new Intl.DateTimeFormat('zh-CN', {
  timeZone: BEIJING_TIMEZONE,
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
});

export function formatBeijingDateTime(epochMs) {
  return beijingDateTimeFmt.format(new Date(epochMs));
}

export function formatBeijingDateHm(epochMs) {
  return beijingDateHmFmt.format(new Date(epochMs));
}

export function formatBeijingShortDateTime(epochMs) {
  return beijingShortDateTimeFmt.format(new Date(epochMs));
}

export function formatBeijingTime(epochMs) {
  return beijingTimeFmt.format(new Date(epochMs));
}

export function formatBeijingHm(epochMs) {
  return beijingHmFmt.format(new Date(epochMs));
}

export const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
const renderCache = new WeakMap();

export function isRenderUnchanged(container, key) {
  const cached = renderCache.get(container);
  return cached !== undefined
    && cached.key === key
    && container.firstElementChild === cached.firstChild
    && container.childElementCount === cached.childCount;
}

export function saveRenderSnapshot(container, key) {
  renderCache.set(container, {
    key,
    firstChild: container.firstElementChild,
    childCount: container.childElementCount,
  });
}

export function normalizeRoundedZero(amount, decimals = 2) {
  const factor = 10 ** decimals;
  const rounded = Math.round(amount * factor) / factor;
  return rounded === 0 ? 0 : rounded;
}

export function formatSignedUsd(value) {
  if (value === null || value === undefined || value === '') return '—';
  const amount = Number(value);
  if (!Number.isFinite(amount)) return '—';
  const clean = normalizeRoundedZero(amount, 2);
  const sign = clean > 0 ? '+' : clean < 0 ? '-' : '';
  return `${sign}$${Math.abs(clean).toLocaleString('en-US', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

export function formatUsd(value) {
  if (value === null || value === undefined || value === '') return '—';
  const amount = Number(value);
  if (!Number.isFinite(amount)) return '—';
  const clean = normalizeRoundedZero(amount, 2);
  const sign = clean < 0 ? '-' : '';
  return `${sign}$${Math.abs(clean).toLocaleString('en-US', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

export function formatSignedPercent(value, decimals = 2) {
  if (value === null || value === undefined || value === '') return '—';
  const amount = Number(value);
  if (!Number.isFinite(amount)) return '—';
  const clean = normalizeRoundedZero(amount, decimals);
  const sign = clean > 0 ? '+' : clean < 0 ? '-' : '';
  return `${sign}${Math.abs(clean).toLocaleString('en-US', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  })}%`;
}

function formatPrice(value) {
  if (value === null || value === undefined || value === '') return '—';
  const amount = Number(value);
  if (!Number.isFinite(amount)) return '—';
  if (amount === 0) return '0';
  const magnitude = Math.abs(amount);
  if (magnitude < 1e-20) return amount.toExponential(6);
  const fractionDigits = Math.min(20, Math.max(4, 5 - Math.floor(Math.log10(magnitude))));
  return amount.toLocaleString('en-US', { maximumFractionDigits: fractionDigits });
}

export function formatUsdPrice(value) {
  const formatted = formatPrice(value);
  return formatted === '—' ? '—' : `$${formatted}`;
}

export function formatQty(value) {
  return formatPrice(value);
}

export function formatCommission(value, asset) {
  if (value === null || value === undefined || value === '') return null;
  const amount = Number(value);
  if (!Number.isFinite(amount)) return null;
  if (asset === 'USDT') {
    const clean = normalizeRoundedZero(amount, 4);
    const sign = clean < 0 ? '-' : '';
    return `${sign}$${Math.abs(clean).toLocaleString('en-US', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 4,
    })}`;
  }
  const formattedQty = formatPrice(amount);
  return asset ? `${formattedQty} ${asset}` : formattedQty;
}

export function pnlColorClass(value, { zeroClass = 'text-ink-secondary', nullClass = 'text-ink-muted' } = {}) {
  if (value === null || value === undefined || value === '') return nullClass;
  const amount = Number(value);
  if (!Number.isFinite(amount)) return nullClass;
  const clean = normalizeRoundedZero(amount, 2);
  if (clean > 0) return 'text-gain';
  if (clean < 0) return 'text-loss';
  return zeroClass;
}

export function createNode(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

const SVG_NS = 'http://www.w3.org/2000/svg';

export function createSvgIcon(shapes, {
  className = 'w-4 h-4 shrink-0',
  viewBox = '0 0 24 24',
  strokeWidth = '2',
} = {}) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', className);
  svg.setAttribute('viewBox', viewBox);
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', String(strokeWidth));
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  for (const shape of shapes) {
    const { tag = 'path', ...attrs } = shape;
    const node = document.createElementNS(SVG_NS, tag);
    for (const [attr, value] of Object.entries(attrs)) {
      node.setAttribute(attr, String(value));
    }
    svg.append(node);
  }
  return svg;
}

export function createTimeNode(epochMs, className, formatter) {
  const node = createNode('time', className, formatter(epochMs));
  node.dateTime = new Date(epochMs).toISOString();
  return node;
}

export function showTableMessage(container, columns, className, message, { withResetBtn = false } = {}) {
  const cell = createNode('td', className);
  cell.colSpan = columns;
  if (withResetBtn) {
    const wrap = createNode('div', 'inline-flex flex-wrap items-center justify-center gap-2');
    wrap.append(createNode('span', '', message));
    const resetBtn = createNode(
      'button',
      'min-h-6 px-2.5 py-1 rounded border border-border bg-white text-xs font-semibold text-accent hover:bg-surface-hover transition-colors',
      '重置筛选',
    );
    resetBtn.type = 'button';
    resetBtn.dataset.resetFilters = 'true';
    wrap.append(resetBtn);
    cell.append(wrap);
  } else {
    cell.textContent = message;
  }
  const row = document.createElement('tr');
  row.append(cell);
  container.replaceChildren(row);
}

export function showMessage(container, className, message, { withResetBtn = false } = {}) {
  if (!withResetBtn) {
    container.replaceChildren(createNode('div', className, message));
    return;
  }
  const wrap = createNode('div', className);
  wrap.append(createNode('span', 'mr-2', message));
  const resetBtn = createNode(
    'button',
    'min-h-6 px-2.5 py-1 rounded border border-border bg-white text-xs font-semibold text-accent hover:bg-surface-hover transition-colors',
    '重置筛选',
  );
  resetBtn.type = 'button';
  resetBtn.dataset.resetFilters = 'true';
  wrap.append(resetBtn);
  container.replaceChildren(wrap);
}

export function isClosingPosition(position) {
  return position.lifecycle === 'CLOSING';
}

export function isReducingPosition(position) {
  return !isClosingPosition(position)
    && (position.tier === 2 || position.tier === 3)
    && position.completed_batches > 0;
}

function tierBadgeClass(position) {
  if (isClosingPosition(position)) return 'badge-closing';
  if (position.tier === 2) return position.completed_batches > 0 ? 'badge-t21' : 'badge-t2';
  if (position.tier === 3) return position.completed_batches > 0 ? 'badge-t31' : 'badge-t3';
  return 'badge-t1';
}

export function buildTierBadgeNode(position, extraClass = '') {
  const badge = createNode(
    'span',
    `tier-badge ${extraClass} ${tierBadgeClass(position)}`.trim(),
  );
  if (isClosingPosition(position)) {
    const dot = createNode('span', 'w-1.5 h-1.5 rounded-full bg-warn shrink-0');
    dot.setAttribute('aria-hidden', 'true');
    badge.append(dot);
  }
  badge.append(document.createTextNode(position.tier_label));
  return badge;
}

export function buildSymbolLocateButton(symbol, className, contextText = '在工作台中定位') {
  const btn = createNode('button', `symbol-locate-btn ${className}`.trim(), symbol);
  btn.type = 'button';
  btn.dataset.locateSymbol = symbol;
  btn.setAttribute('aria-label', `${contextText} ${symbol}`);
  btn.title = `点击在工作台中定位 ${symbol}`;
  return btn;
}
