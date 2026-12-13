// Main Application Entry Point (ES Module)

import {
  fetchData,
  fetchEquity,
  fetchFills,
  syncPeriodButtons,
  syncFillsLimitButtons,
  abortInFlightRequests,
  setRetryHandler,
  setOfflineBadge,
} from './api.js';
import { initChartResizeObserver, renderRetinaChart } from './chart.js';
import {
  state,
  hydratePersistedState,
  persistViewState,
  formatBeijingHm,
  renderTradingUptime,
  renderPositions,
  renderRanking,
  handleSort,
  syncSortHeaders,
  syncFilterButtons,
  syncToolbarFilterStatus,
  togglePositionDetail,
  filterTier,
  filterPnl,
  renderFills,
  updateTableScrollAffordance,
  updateExecutionIssuesScrollHint,
} from './renderers.js';

const SLOT_MS = 900_000;
const FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

// 15-Minute Slot Cadence Rail & Boundary Refresh
let lastReviewSlot = Math.floor(Date.now() / SLOT_MS);
let slotBoundaryTimeoutId = null;
let countdownEl = null;
let slotWindowLabelEl = null;
let slotProgressFillEl = null;
let lastCountdownText = '';
let lastSlotWindowText = '';
let lastProgressTransform = '';

function updateCountdown() {
  const now = Date.now();
  const slot = Math.floor(now / SLOT_MS);
  const slotStartMs = slot * SLOT_MS;
  const slotEndMs = (slot + 1) * SLOT_MS;
  const elapsedMs = now - slotStartMs;
  const remainingSeconds = Math.ceil((slotEndMs - now) / 1000);
  const minutes = Math.floor(remainingSeconds / 60);
  const seconds = remainingSeconds % 60;

  if (!countdownEl) countdownEl = document.getElementById('countdown');
  if (!slotWindowLabelEl) slotWindowLabelEl = document.getElementById('slot-window-label');
  if (!slotProgressFillEl) slotProgressFillEl = document.getElementById('slot-progress-fill');

  const countdownText = `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
  if (countdownText !== lastCountdownText) {
    lastCountdownText = countdownText;
    countdownEl.textContent = countdownText;
  }

  const slotWindowText = `${formatBeijingHm(slotStartMs)}–${formatBeijingHm(slotEndMs)}`;
  if (slotWindowText !== lastSlotWindowText) {
    lastSlotWindowText = slotWindowText;
    slotWindowLabelEl.textContent = slotWindowText;
  }

  const progressTransform = `scaleX(${Math.min(1, Math.max(0, elapsedMs / SLOT_MS)).toFixed(4)})`;
  if (progressTransform !== lastProgressTransform) {
    lastProgressTransform = progressTransform;
    slotProgressFillEl.style.transform = progressTransform;
  }

  if (slot !== lastReviewSlot) {
    lastReviewSlot = slot;
    if (slotBoundaryTimeoutId !== null) {
      clearTimeout(slotBoundaryTimeoutId);
    }
    slotBoundaryTimeoutId = setTimeout(() => {
      slotBoundaryTimeoutId = null;
      runDashboardFetch();
    }, 3500);
  }
}

function switchView(view, { skipScrollIntoView = false, persist = true } = {}) {
  state.currentView = view;
  const tabs = ['positions', 'fills', 'ranking'];
  tabs.forEach(v => {
    const btn = document.getElementById(`tab-${v}`);
    const panel = document.getElementById(`view-${v}`);
    const isSelected = (v === view);
    btn.setAttribute('aria-selected', String(isSelected));
    btn.tabIndex = isSelected ? 0 : -1;
    if (isSelected) {
      panel.hidden = false;
      const hasFocusableChild = panel.querySelector(FOCUSABLE_SELECTOR) !== null;
      if (hasFocusableChild) {
        panel.removeAttribute('tabindex');
      } else {
        panel.tabIndex = 0;
      }
      if (!skipScrollIntoView) {
        btn.scrollIntoView({ block: 'nearest', inline: 'nearest', container: 'nearest' });
      }
    } else {
      panel.hidden = 'until-found';
      panel.removeAttribute('tabindex');
    }
  });

  const tierControl = document.getElementById('tier-filter-control') || document.getElementById('tier-filter-group');
  if (tierControl) tierControl.classList.toggle('hidden', view !== 'positions');
  const pnlGroup = document.getElementById('pnl-filter-group');
  if (pnlGroup) pnlGroup.classList.toggle('hidden', view !== 'positions');
  const fillsLimitGroup = document.getElementById('fills-limit-group');
  if (fillsLimitGroup) fillsLimitGroup.classList.toggle('hidden', view !== 'fills');
  document.getElementById('positions-toolbar').style.display = 'flex';
  document.getElementById('position-footer').classList.toggle('hidden', view !== 'positions');

  if (persist) {
    persistViewState();
  }

  if (view === 'positions') {
    renderPositions();
    updateTableScrollAffordance();
  } else if (view === 'fills') {
    renderFills(state.rawBuyFills, state.rawSellFills);
  } else if (view === 'ranking') {
    syncToolbarFilterStatus();
    renderRanking(state.rankingSymbols, state.pendingCloseFills);
  }
}

let highlightTimerId = null;

function prefersReducedMotion() {
  return typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

function focusSymbolInWorkbench(rawSymbol) {
  const symbol = String(rawSymbol || '').trim().toUpperCase();
  if (!symbol) return;

  const hasOpenPosition = state.allPositions.some(p => p.symbol === symbol);
  const hasRecentFill = state.rawBuyFills.some(f => f.symbol === symbol)
    || state.rawSellFills.some(f => f.symbol === symbol);
  const targetView = hasOpenPosition ? 'positions' : (hasRecentFill ? 'fills' : 'positions');

  const input = document.getElementById('symbol-search');
  if (input) input.value = symbol;
  state.searchQuery = symbol;

  if (targetView === 'positions') {
    state.currentTierFilter = 'ALL';
    state.currentPnlFilter = 'ALL';
    syncFilterButtons();
  }

  state.highlightedSymbol = symbol;
  if (highlightTimerId !== null) {
    clearTimeout(highlightTimerId);
  }
  highlightTimerId = setTimeout(() => {
    highlightTimerId = null;
    if (state.highlightedSymbol === symbol) {
      state.highlightedSymbol = null;
      if (state.currentView === 'positions') renderPositions();
    }
  }, 2400);

  switchView(targetView, { skipScrollIntoView: true, persist: true });

  const workbench = document.getElementById('workbench-section');
  const scrollBehavior = prefersReducedMotion() ? 'auto' : 'smooth';
  if (workbench && typeof workbench.scrollIntoView === 'function') {
    workbench.scrollIntoView({ behavior: scrollBehavior, block: 'start' });
  }

  if (targetView === 'positions') {
    const tbody = document.getElementById('position-table-body');
    const matchedRow = Array.from(tbody?.rows || []).find(row => row.dataset.symbol === symbol);
    if (matchedRow && typeof matchedRow.scrollIntoView === 'function') {
      matchedRow.scrollIntoView({ behavior: scrollBehavior, block: 'nearest', inline: 'nearest' });
    }
  }
}

function inspectSymbolFills(rawSymbol) {
  const symbol = String(rawSymbol || '').trim().toUpperCase();
  if (!symbol) return;
  const input = document.getElementById('symbol-search');
  if (input) input.value = symbol;
  state.searchQuery = symbol;
  switchView('fills', { skipScrollIntoView: true, persist: true });

  const workbench = document.getElementById('workbench-section');
  const scrollBehavior = prefersReducedMotion() ? 'auto' : 'smooth';
  if (workbench && typeof workbench.scrollIntoView === 'function') {
    workbench.scrollIntoView({ behavior: scrollBehavior, block: 'start' });
  }
}

function focusTierInWorkbench(tier) {
  if (!tier) return;
  const input = document.getElementById('symbol-search');
  if (input) input.value = '';
  state.searchQuery = '';
  state.highlightedSymbol = null;
  state.currentTierFilter = tier;
  state.currentPnlFilter = 'ALL';
  syncFilterButtons();
  switchView('positions', { skipScrollIntoView: true, persist: true });

  const workbench = document.getElementById('workbench-section');
  const scrollBehavior = prefersReducedMotion() ? 'auto' : 'smooth';
  if (workbench && typeof workbench.scrollIntoView === 'function') {
    workbench.scrollIntoView({ behavior: scrollBehavior, block: 'start' });
  }
}

function selectPeriod(p) {
  state.currentPeriod = p;
  syncPeriodButtons(p);
  persistViewState();
  fetchEquity(p);
}

let searchRafId = null;

function applySearchFilter() {
  const input = document.getElementById('symbol-search');
  state.searchQuery = input ? input.value.trim().toUpperCase() : '';
  persistViewState();
  if (state.currentView === 'positions') {
    renderPositions();
  } else if (state.currentView === 'fills') {
    renderFills(state.rawBuyFills, state.rawSellFills);
  } else if (state.currentView === 'ranking') {
    syncToolbarFilterStatus();
    renderRanking(state.rankingSymbols, state.pendingCloseFills);
  }
}

function scheduleSearchFilter() {
  if (searchRafId !== null) {
    cancelAnimationFrame(searchRafId);
  }
  searchRafId = requestAnimationFrame(() => {
    searchRafId = null;
    applySearchFilter();
  });
}

function handleSearchInput(e) {
  if (e?.isComposing) return;
  scheduleSearchFilter();
}

function resetFilters() {
  const input = document.getElementById('symbol-search');
  if (input) input.value = '';
  state.searchQuery = '';
  state.highlightedSymbol = null;
  state.currentTierFilter = 'ALL';
  state.currentPnlFilter = 'ALL';
  syncFilterButtons();
  persistViewState();
  if (state.currentView === 'positions') {
    renderPositions();
  } else if (state.currentView === 'fills') {
    renderFills(state.rawBuyFills, state.rawSellFills);
  } else if (state.currentView === 'ranking') {
    syncToolbarFilterStatus();
    renderRanking(state.rankingSymbols, state.pendingCloseFills);
  }
}

// Accessible Tablist (selection follows focus + find-in-page beforematch sync)
function initAccessibleTabs() {
  const tablistEl = document.querySelector('[role="tablist"]');

  tablistEl.addEventListener('keydown', (e) => {
    const tabs = Array.from(tablistEl.querySelectorAll('[role="tab"]'));
    const currentIndex = tabs.findIndex(tab => tab.getAttribute('aria-selected') === 'true');
    let nextIndex = null;

    if (e.key === 'ArrowRight') {
      nextIndex = (currentIndex + 1) % tabs.length;
    } else if (e.key === 'ArrowLeft') {
      nextIndex = (currentIndex - 1 + tabs.length) % tabs.length;
    } else if (e.key === 'Home') {
      nextIndex = 0;
    } else if (e.key === 'End') {
      nextIndex = tabs.length - 1;
    }

    if (nextIndex !== null) {
      e.preventDefault();
      const targetTab = tabs[nextIndex];
      targetTab.focus();
      switchView(targetTab.dataset.view);
    }
  });

  ['positions', 'fills', 'ranking'].forEach(view => {
    const panel = document.getElementById(`view-${view}`);
    panel.addEventListener('beforematch', () => {
      switchView(view, { skipScrollIntoView: true });
    });
  });
}

function bindControls() {
  setRetryHandler(() => runDashboardFetch());

  document.getElementById('btn-refresh').addEventListener('click', () => {
    runDashboardFetch();
  });
  document.getElementById('btn-retry-sync').addEventListener('click', () => {
    runDashboardFetch();
  });
  document.querySelectorAll('.period-btn').forEach(btn => {
    btn.addEventListener('click', () => selectPeriod(btn.dataset.period));
  });
  document.querySelectorAll('[role="tab"]').forEach(tab => {
    tab.addEventListener('click', () => switchView(tab.dataset.view));
  });
  document.querySelectorAll('#tier-filter-group [data-tier]').forEach(btn => {
    btn.addEventListener('click', () => filterTier(btn.dataset.tier));
  });
  const tierSelect = document.getElementById('tier-filter-select');
  if (tierSelect) {
    tierSelect.addEventListener('change', () => filterTier(tierSelect.value));
  }
  document.querySelectorAll('#pnl-filter-group [data-pnl]').forEach(btn => {
    btn.addEventListener('click', () => filterPnl(btn.dataset.pnl));
  });
  document.querySelectorAll('.fills-limit-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const nextLimit = Number(btn.dataset.limit);
      if (Number.isFinite(nextLimit) && nextLimit > 0 && nextLimit !== state.fillsLimit) {
        fetchFills(nextLimit);
      }
    });
  });

  const symbolSearchInput = document.getElementById('symbol-search');
  symbolSearchInput.addEventListener('input', handleSearchInput);
  symbolSearchInput.addEventListener('compositionend', scheduleSearchFilter);
  symbolSearchInput.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (symbolSearchInput.value !== '') {
        e.preventDefault();
        symbolSearchInput.value = '';
        state.searchQuery = '';
        state.highlightedSymbol = null;
        applySearchFilter();
      } else {
        symbolSearchInput.blur();
      }
    }
  });

  const clearSearchBtn = document.getElementById('btn-clear-search');
  if (clearSearchBtn) {
    clearSearchBtn.addEventListener('click', () => {
      symbolSearchInput.value = '';
      state.searchQuery = '';
      state.highlightedSymbol = null;
      applySearchFilter();
      symbolSearchInput.focus();
    });
  }

  const clearFiltersBtn = document.getElementById('btn-clear-filters');
  if (clearFiltersBtn) {
    clearFiltersBtn.addEventListener('click', () => {
      resetFilters();
    });
  }

  // Cross-panel symbol navigation (Losers, Execution Issues, Ranking, Fills -> Workbench)
  ['losers-list', 'execution-issues', 'ranking-container', 'buy-fills-list', 'sell-fills-list'].forEach(panelId => {
    const el = document.getElementById(panelId);
    if (!el) return;
    el.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-locate-symbol]');
      if (btn?.dataset?.locateSymbol) {
        focusSymbolInWorkbench(btn.dataset.locateSymbol);
      }
    });
  });

  // Positions table row detail expand/collapse & quick jump to symbol fills
  const positionsBody = document.getElementById('position-table-body');
  if (positionsBody) {
    positionsBody.addEventListener('click', (e) => {
      const expandBtn = e.target.closest('[data-expand-symbol]');
      if (expandBtn?.dataset?.expandSymbol) {
        togglePositionDetail(expandBtn.dataset.expandSymbol);
        return;
      }
      const inspectBtn = e.target.closest('[data-inspect-fills-symbol]');
      if (inspectBtn?.dataset?.inspectFillsSymbol) {
        inspectSymbolFills(inspectBtn.dataset.inspectFillsSymbol);
      }
    });
  }

  // Tier Distribution click-to-filter navigation
  const tierDistList = document.getElementById('tier-distribution-list');
  if (tierDistList) {
    tierDistList.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-filter-tier]');
      if (btn?.dataset?.filterTier) {
        focusTierInWorkbench(btn.dataset.filterTier);
      }
    });
  }

  // Global keyboard shortcut: '/' focuses symbol search when not typing in a field
  document.addEventListener('keydown', (e) => {
    if (e.key !== '/' || e.metaKey || e.ctrlKey || e.altKey) return;
    const target = e.target;
    if (
      target instanceof HTMLElement
      && (target.isContentEditable
        || target.tagName === 'INPUT'
        || target.tagName === 'TEXTAREA'
        || target.tagName === 'SELECT')
    ) {
      return;
    }
    e.preventDefault();
    symbolSearchInput.focus();
    symbolSearchInput.select();
  });

  // Hydrate controls from persisted URL / localStorage preferences before initial fetch
  symbolSearchInput.value = state.searchQuery;
  syncPeriodButtons(state.currentPeriod);
  syncFillsLimitButtons(state.fillsLimit);
  syncFilterButtons();
  syncSortHeaders();
  switchView(state.currentView, { skipScrollIntoView: true, persist: false });

  // Filter reset delegation on empty search/filter results
  ['view-positions', 'view-fills', 'view-ranking'].forEach(panelId => {
    document.getElementById(panelId).addEventListener('click', (e) => {
      if (e.target.closest('[data-reset-filters]')) {
        resetFilters();
        symbolSearchInput.focus();
      }
    });
  });

  // Table horizontal scroll shadow/hint & execution issues scroll hint
  const tableShell = document.querySelector('.table-shell');
  if (tableShell) {
    tableShell.addEventListener('scroll', updateTableScrollAffordance, { passive: true });
  }
  const issuesEl = document.getElementById('execution-issues');
  if (issuesEl) {
    issuesEl.addEventListener('scroll', updateExecutionIssuesScrollHint, { passive: true });
  }
  window.addEventListener('resize', () => {
    updateTableScrollAffordance();
    updateExecutionIssuesScrollHint();
  }, { passive: true });

  // Invoker commands for sortable table headers with feature-detected fallback
  const positionsTable = document.getElementById('positions-table');
  positionsTable.addEventListener('command', (event) => {
    if (event.command === '--sort' && event.source?.dataset?.sort) {
      handleSort(event.source.dataset.sort);
    }
  });
  if (!('commandForElement' in HTMLButtonElement.prototype)) {
    positionsTable.tHead.querySelectorAll('button[command="--sort"]').forEach(btn => {
      btn.addEventListener('click', () => handleSort(btn.dataset.sort));
    });
  }
}

// Timers and Page Lifecycle Management
const POLL_INTERVAL_MS = 30_000;
const MAX_BACKOFF_MS = 120_000;
let pollTimeoutId = null;
let countdownIntervalId = null;
let uptimeIntervalId = null;
let timersActive = false;
let activeFetchSeq = 0;
let consecutiveFailures = 0;
let chartResizeObserver = null;
let cleanupDprListener = null;

function clearScheduledPoll() {
  if (pollTimeoutId !== null) {
    clearTimeout(pollTimeoutId);
    pollTimeoutId = null;
  }
}

function nextPollDelayMs() {
  if (consecutiveFailures === 0) return POLL_INTERVAL_MS;
  const backoff = Math.min(MAX_BACKOFF_MS, POLL_INTERVAL_MS * Math.pow(1.5, consecutiveFailures));
  const jitter = Math.floor(Math.random() * 2000);
  return Math.round(backoff + jitter);
}

function scheduleNextPoll() {
  clearScheduledPoll();
  if (!timersActive || document.hidden || navigator.onLine === false) return;
  pollTimeoutId = setTimeout(() => {
    pollTimeoutId = null;
    runDashboardFetch();
  }, nextPollDelayMs());
}

async function runDashboardFetch() {
  clearScheduledPoll();
  const seq = ++activeFetchSeq;
  try {
    const result = await fetchData();
    if (result?.ok) {
      consecutiveFailures = 0;
    } else if (!result?.aborted) {
      consecutiveFailures += 1;
    }
  } finally {
    if (seq === activeFetchSeq) {
      scheduleNextPoll();
    }
  }
}

function startTimers({ schedulePoll = true } = {}) {
  timersActive = true;
  if (!countdownIntervalId) {
    updateCountdown();
    countdownIntervalId = setInterval(updateCountdown, 1000);
  }
  if (!uptimeIntervalId) {
    renderTradingUptime();
    uptimeIntervalId = setInterval(renderTradingUptime, 15_000);
  }
  if (schedulePoll && pollTimeoutId === null) {
    scheduleNextPoll();
  }
}

function stopTimers() {
  timersActive = false;
  clearScheduledPoll();
  if (countdownIntervalId) {
    clearInterval(countdownIntervalId);
    countdownIntervalId = null;
  }
  if (uptimeIntervalId) {
    clearInterval(uptimeIntervalId);
    uptimeIntervalId = null;
  }
  if (slotBoundaryTimeoutId !== null) {
    clearTimeout(slotBoundaryTimeoutId);
    slotBoundaryTimeoutId = null;
  }
}

function watchDevicePixelRatio() {
  if (cleanupDprListener) {
    cleanupDprListener();
    cleanupDprListener = null;
  }
  if (typeof window.matchMedia !== 'function') return;

  const media = window.matchMedia(`(resolution: ${window.devicePixelRatio}dppx)`);
  const handleDprChange = () => {
    renderRetinaChart(state.chartHistoryPoints);
    watchDevicePixelRatio();
  };

  if (typeof media.addEventListener === 'function') {
    media.addEventListener('change', handleDprChange, { once: true });
    cleanupDprListener = () => media.removeEventListener('change', handleDprChange);
  } else if (typeof media.addListener === 'function') {
    media.addListener(handleDprChange);
    cleanupDprListener = () => media.removeListener(handleDprChange);
  }
}

function initChartObservers() {
  if (chartResizeObserver) {
    chartResizeObserver.disconnect();
  }
  chartResizeObserver = initChartResizeObserver('canvas-container', () => state.chartHistoryPoints);
  watchDevicePixelRatio();
}

function cleanupChartObservers() {
  if (chartResizeObserver) {
    chartResizeObserver.disconnect();
    chartResizeObserver = null;
  }
  if (cleanupDprListener) {
    cleanupDprListener();
    cleanupDprListener = null;
  }
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    stopTimers();
    abortInFlightRequests();
  } else {
    lastReviewSlot = Math.floor(Date.now() / SLOT_MS);
    startTimers({ schedulePoll: false });
    runDashboardFetch();
  }
});

window.addEventListener('offline', () => {
  clearScheduledPoll();
  abortInFlightRequests();
  setOfflineBadge();
});

window.addEventListener('online', () => {
  consecutiveFailures = 0;
  if (!document.hidden) {
    runDashboardFetch();
  }
});

window.addEventListener('pagehide', (event) => {
  stopTimers();
  abortInFlightRequests();
  if (searchRafId !== null) {
    cancelAnimationFrame(searchRafId);
    searchRafId = null;
  }
  if (!event.persisted) {
    cleanupChartObservers();
  }
});

window.addEventListener('pageshow', (event) => {
  if (!event.persisted) return;
  watchDevicePixelRatio();
  renderRetinaChart(state.chartHistoryPoints);
  if (!document.hidden) {
    lastReviewSlot = Math.floor(Date.now() / SLOT_MS);
    startTimers({ schedulePoll: false });
    runDashboardFetch();
  }
});

hydratePersistedState();
bindControls();
initAccessibleTabs();
initChartObservers();
startTimers({ schedulePoll: false });
runDashboardFetch();
