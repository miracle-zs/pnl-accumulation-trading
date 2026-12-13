// Ledger Workbench: Positions Filtering/Sorting, Risk Distance Visualization, Inline Detail Context, and Fills Feed

import {
  state,
  collator,
  persistViewState,
  formatBeijingTime,
  formatBeijingShortDateTime,
  formatBeijingDateTime,
  isRenderUnchanged,
  saveRenderSnapshot,
  formatSignedUsd,
  formatUsd,
  formatSignedPercent,
  formatUsdPrice,
  formatQty,
  formatCommission,
  pnlColorClass,
  createNode,
  createSvgIcon,
  createTimeNode,
  showTableMessage,
  showMessage,
  isClosingPosition,
  isReducingPosition,
  buildTierBadgeNode,
  buildSymbolLocateButton,
} from './state.js';

export const POSITIONS_COL_COUNT = 10;

const ASC_DEFAULT_SORT_KEYS = new Set(['symbol', 'tp_distance_pct', 'risk_distance_pct']);

const TIER_FILTER_LABELS = {
  ALL: '全部层级',
  T1: 'T1',
  T2: 'T2',
  T3: 'T3',
  REDUCING: '减仓中',
  CLOSING: '待全平',
};

const PNL_FILTER_LABELS = {
  ALL: '全部盈亏',
  PROFIT: '仅浮盈',
  LOSS: '仅浮亏',
};

export function compareValues(valA, valB, type, direction) {
  const numA = type === 'number' ? Number(valA) : NaN;
  const numB = type === 'number' ? Number(valB) : NaN;
  const missingA = valA === null || valA === undefined || valA === '' || (type === 'number' && !Number.isFinite(numA));
  const missingB = valB === null || valB === undefined || valB === '' || (type === 'number' && !Number.isFinite(numB));
  if (missingA && missingB) return 0;
  if (missingA) return 1;
  if (missingB) return -1;

  const factor = direction === 'asc' ? 1 : -1;
  if (type === 'string') {
    return factor * collator.compare(String(valA), String(valB));
  }
  return factor * (numA - numB);
}

function finiteOrNull(value) {
  if (value === null || value === undefined || value === '') return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
}

function computePositionMetrics(p) {
  const scanPrice = finiteOrNull(p.scan_price);
  const avgEntry = finiteOrNull(p.avg_entry_price);
  const tpPrice = finiteOrNull(p.tp_price);
  const writeoffPrice = finiteOrNull(p.writeoff_price);
  const dcaPrice = finiteOrNull(p.dca_price);

  const pnlPct = scanPrice !== null && avgEntry !== null && avgEntry > 0
    ? ((scanPrice - avgEntry) / avgEntry) * 100
    : null;

  const tpDistancePct = scanPrice !== null && scanPrice > 0 && tpPrice !== null
    ? ((tpPrice - scanPrice) / scanPrice) * 100
    : null;

  const riskTriggerPrice = writeoffPrice !== null ? writeoffPrice : dcaPrice;
  // Downside buffer (%) before triggering DCA or T3 write-off; <= 0 means already triggered.
  const riskDistancePct = scanPrice !== null && scanPrice > 0 && riskTriggerPrice !== null
    ? ((scanPrice - riskTriggerPrice) / scanPrice) * 100
    : null;

  const riskLevel = riskDistancePct === null
    ? 'normal'
    : riskDistancePct <= 0
      ? 'triggered'
      : riskDistancePct <= 12
        ? 'near'
        : 'normal';

  return {
    pnl_pct: pnlPct,
    tp_distance_pct: tpDistancePct,
    risk_distance_pct: riskDistancePct,
    risk_level: riskLevel,
  };
}

function getPositionSortValue(p, key) {
  if (key === 'pnl_pct' || key === 'tp_distance_pct' || key === 'risk_distance_pct') {
    return computePositionMetrics(p)[key];
  }
  return p[key];
}

function getSearchQuery() {
  if (state.searchQuery) return state.searchQuery;
  const input = document.getElementById('symbol-search');
  return input ? input.value.trim().toUpperCase() : '';
}

function getFilteredSortedPositions(query) {
  const filtered = state.allPositions.filter(p => {
    const matchesQuery = p.symbol.includes(query);

    let matchesTier = true;
    if (state.currentTierFilter === 'T1') matchesTier = (p.tier === 1);
    else if (state.currentTierFilter === 'T2') matchesTier = (p.tier === 2);
    else if (state.currentTierFilter === 'T3') matchesTier = (p.tier === 3);
    else if (state.currentTierFilter === 'REDUCING') matchesTier = isReducingPosition(p);
    else if (state.currentTierFilter === 'CLOSING') matchesTier = isClosingPosition(p);

    let matchesPnl = true;
    if (state.currentPnlFilter === 'PROFIT') {
      const val = finiteOrNull(p.estimated_unrealized_pnl);
      matchesPnl = val !== null && val > 0;
    } else if (state.currentPnlFilter === 'LOSS') {
      const val = finiteOrNull(p.estimated_unrealized_pnl);
      matchesPnl = val !== null && val < 0;
    }

    return matchesQuery && matchesTier && matchesPnl;
  });

  const activeTh = document.getElementById(`th-${state.currentSortKey}`);
  const sortType = activeTh ? activeTh.dataset.type || 'number' : 'number';
  filtered.sort((a, b) => {
    const cmp = compareValues(
      getPositionSortValue(a, state.currentSortKey),
      getPositionSortValue(b, state.currentSortKey),
      sortType,
      state.currentSortDirection,
    );
    if (cmp !== 0) return cmp;
    return collator.compare(a.symbol, b.symbol);
  });
  return filtered;
}

function getRecentFillsForSymbol(symbol, maxItems = 4) {
  const combined = [];
  for (const fill of state.rawBuyFills) {
    if (fill.symbol === symbol) combined.push({ ...fill, side: 'BUY' });
  }
  for (const fill of state.rawSellFills) {
    if (fill.symbol === symbol) combined.push({ ...fill, side: 'SELL' });
  }
  combined.sort((a, b) => Number(b.traded_at_ms) - Number(a.traded_at_ms));
  return combined.slice(0, maxItems);
}

function buildPositionsRenderKey(filtered, query) {
  const expandedList = Array.from(state.expandedSymbols).sort();
  const expandedFillsKey = expandedList.map(sym => [
    sym,
    state.fillsLimit,
    getRecentFillsForSymbol(sym, 4).map(f => [f.side, f.price, f.qty, f.realized_pnl, f.traded_at_ms]),
  ]);

  return JSON.stringify([
    state.allPositions.length,
    state.currentTierFilter,
    state.currentPnlFilter,
    query,
    state.currentSortKey,
    state.currentSortDirection,
    state.highlightedSymbol,
    expandedList,
    expandedFillsKey,
    filtered.map(p => [
      p.symbol,
      p.tier,
      p.lifecycle,
      p.tier_label,
      p.completed_batches,
      p.avg_entry_price,
      p.tier_anchor_price,
      p.scan_price,
      p.price_captured_at_ms,
      p.updated_at_ms,
      p.tp_price,
      p.writeoff_price,
      p.dca_price,
      p.qty,
      p.entry_notional,
      p.scan_notional,
      p.estimated_unrealized_pnl,
    ]),
  ]);
}

function buildDistanceBar(ratio, fillColor) {
  const track = createNode('div', 'viz-bar-track w-16 ml-auto h-[3px] rounded-sm bg-surface-subtle overflow-hidden mt-1');
  track.setAttribute('aria-hidden', 'true');
  const fill = createNode('div', 'viz-bar-fill h-full rounded-sm');
  fill.style.transform = `scaleX(${Math.max(0.04, Math.min(1, ratio)).toFixed(4)})`;
  fill.style.backgroundColor = fillColor;
  track.append(fill);
  return track;
}

function buildRiskStatusNote(noteText, { triggered, near, dotColor, chipVariant }) {
  if (!triggered && !near) {
    return createNode('div', 'text-xs leading-tight mt-0.5 text-ink-muted', noteText);
  }
  const wrap = createNode('div', 'mt-1 flex justify-end');
  const chip = createNode('span', `risk-chip ${chipVariant}`);
  const dot = createNode('span', 'w-1.5 h-1.5 rounded-full shrink-0');
  dot.style.backgroundColor = dotColor;
  dot.setAttribute('aria-hidden', 'true');
  chip.append(dot, document.createTextNode(noteText));
  wrap.append(chip);
  return wrap;
}

function buildTakeProfitCell(p, metrics) {
  const tpPrice = finiteOrNull(p.tp_price);
  if (tpPrice === null) {
    return createNode('td', 'text-right font-mono tabular-nums text-ink-muted', '—');
  }

  const cell = createNode('td', 'text-right tabular-nums');
  cell.append(createNode('div', 'font-mono font-semibold text-gain', formatUsdPrice(tpPrice)));

  const scanPrice = finiteOrNull(p.scan_price);
  if (metrics.tp_distance_pct !== null && scanPrice !== null) {
    const distPct = metrics.tp_distance_pct;
    const isReached = distPct <= 0;
    const isNear = !isReached && distPct <= 3;
    const labelText = isReached ? '已达止盈线' : `距止盈 ${formatSignedPercent(distPct, 1)}`;
    const toneClass = isReached || isNear ? 'text-gain font-semibold' : 'text-ink-muted';
    cell.append(createNode('div', `text-xs leading-tight mt-0.5 ${toneClass}`, labelText));

    const avgEntry = finiteOrNull(p.avg_entry_price);
    if (avgEntry !== null && tpPrice > avgEntry) {
      const progress = Math.max(0, Math.min(1, (scanPrice - avgEntry) / (tpPrice - avgEntry)));
      cell.append(buildDistanceBar(progress, 'var(--gain)'));
    }
  }
  return cell;
}

function buildRiskTriggerCell(p) {
  const writeoffPrice = finiteOrNull(p.writeoff_price);
  const dcaPrice = finiteOrNull(p.dca_price);
  const scanPrice = finiteOrNull(p.scan_price);
  const hasScan = scanPrice !== null && scanPrice > 0;

  if (writeoffPrice !== null) {
    const cell = createNode('td', 'text-right tabular-nums');
    const top = createNode('div', 'text-tier-t31 font-semibold');
    top.append(document.createTextNode('注销价 '), createNode('span', 'font-mono', formatUsdPrice(writeoffPrice)));
    cell.append(top);

    if (hasScan) {
      const distPct = ((writeoffPrice - scanPrice) / scanPrice) * 100;
      const triggered = distPct >= 0;
      const near = !triggered && distPct >= -12;
      const note = triggered ? '已触及出清' : `距出清 ${formatSignedPercent(distPct, 1)}`;
      cell.append(
        buildRiskStatusNote(note, {
          triggered,
          near,
          dotColor: triggered ? 'var(--loss)' : 'var(--tier-t31)',
          chipVariant: triggered ? 'risk-chip-triggered' : 'risk-chip-plum',
        }),
      );

      const proximity = triggered ? 1 : Math.max(0, Math.min(1, 1 - Math.abs(distPct) / 60));
      cell.append(buildDistanceBar(proximity, triggered ? 'var(--loss)' : 'var(--tier-t31-bar)'));
    }
    return cell;
  }

  if (dcaPrice !== null) {
    const cell = createNode('td', 'text-right tabular-nums');
    const top = createNode('div', 'text-warn');
    top.append(createNode('span', 'font-mono font-medium', formatUsdPrice(dcaPrice)), document.createTextNode(' -50%'));
    cell.append(top);

    if (hasScan) {
      const distPct = ((dcaPrice - scanPrice) / scanPrice) * 100;
      const triggered = distPct >= 0;
      const near = !triggered && distPct >= -12;
      const note = triggered ? '已触及补仓' : `距补仓 ${formatSignedPercent(distPct, 1)}`;
      cell.append(
        buildRiskStatusNote(note, {
          triggered,
          near,
          dotColor: triggered ? 'var(--loss)' : 'var(--warn)',
          chipVariant: triggered ? 'risk-chip-triggered' : 'risk-chip-near',
        }),
      );

      const proximity = triggered ? 1 : Math.max(0, Math.min(1, 1 - Math.abs(distPct) / 50));
      cell.append(buildDistanceBar(proximity, triggered ? 'var(--loss)' : 'var(--tier-t2-bar)'));
    }
    return cell;
  }

  return createNode('td', 'text-right tabular-nums text-ink-muted', '—');
}

function buildPriceLadderVisual(p) {
  const scanPrice = finiteOrNull(p.scan_price);
  const avgPrice = finiteOrNull(p.avg_entry_price);
  const tpPrice = finiteOrNull(p.tp_price);
  const writeoffPrice = finiteOrNull(p.writeoff_price);
  const dcaPrice = finiteOrNull(p.dca_price);
  const lowerTrigger = writeoffPrice !== null ? writeoffPrice : dcaPrice;
  const lowerLabel = writeoffPrice !== null ? '注销线' : '补仓线';

  const markers = [];
  if (lowerTrigger !== null) {
    markers.push({
      price: lowerTrigger,
      label: lowerLabel,
      color: writeoffPrice !== null ? 'var(--tier-t31-bar)' : 'var(--tier-t2-bar)',
    });
  }
  if (avgPrice !== null) {
    markers.push({ price: avgPrice, label: '均价', color: 'var(--ink-muted)' });
  }
  if (tpPrice !== null) {
    markers.push({ price: tpPrice, label: '止盈线', color: 'var(--gain)' });
  }
  if (scanPrice !== null) {
    markers.push({ price: scanPrice, label: '巡检价', color: 'var(--accent)', isCurrent: true });
  }
  if (markers.length < 2) return null;

  const prices = markers.map(m => m.price);
  const minP = Math.min(...prices);
  const maxP = Math.max(...prices);
  const span = maxP - minP;
  if (!(span > 0)) return null;

  const toPct = (price) => Math.max(2, Math.min(98, ((price - minP) / span) * 100));

  const wrap = createNode('div', 'mt-3 mb-2');
  const rail = createNode('div', 'relative h-5 flex items-center');
  rail.setAttribute('aria-hidden', 'true');

  const track = createNode('div', 'w-full h-[2px] bg-border rounded-sm');
  rail.append(track);

  if (avgPrice !== null && scanPrice !== null) {
    const startPct = Math.min(toPct(avgPrice), toPct(scanPrice));
    const endPct = Math.max(toPct(avgPrice), toPct(scanPrice));
    const seg = createNode('div', 'absolute h-[3px] rounded-sm');
    seg.style.left = `${startPct}%`;
    seg.style.width = `${Math.max(1, endPct - startPct)}%`;
    seg.style.backgroundColor = scanPrice >= avgPrice ? 'var(--gain)' : 'var(--loss)';
    rail.append(seg);
  }

  for (const m of markers) {
    const pos = toPct(m.price);
    const dot = createNode(
      'span',
      m.isCurrent
        ? 'absolute -translate-x-1/2 w-2.5 h-2.5 rounded-full border-2 border-white shadow-sm'
        : 'absolute -translate-x-1/2 w-1.5 h-3 rounded-xs',
    );
    dot.style.left = `${pos}%`;
    dot.style.backgroundColor = m.color;
    dot.title = `${m.label} ${formatUsdPrice(m.price)}`;
    rail.append(dot);
  }

  const legend = createNode('div', 'flex items-center justify-between gap-2 text-xs text-ink-muted tabular-nums mt-0.5');
  legend.append(
    createNode('span', '', lowerTrigger !== null ? `${lowerLabel} ${formatUsdPrice(lowerTrigger)}` : `区间低 ${formatUsdPrice(minP)}`),
    createNode('span', 'text-accent font-medium', scanPrice !== null ? `巡检 ${formatUsdPrice(scanPrice)}` : '待采样'),
    createNode('span', '', tpPrice !== null ? `止盈 ${formatUsdPrice(tpPrice)}` : `区间高 ${formatUsdPrice(maxP)}`),
  );

  wrap.append(rail, legend);
  return wrap;
}

function buildDetailStatCell(label, valueText, valueClass = 'text-ink', subText = null) {
  const box = createNode('div', 'py-1.5 sm:py-0 sm:px-3 first:sm:pl-0 last:sm:pr-0 min-w-0');
  box.append(
    createNode('div', 'text-xs text-ink-muted', label),
    createNode('div', `font-mono tabular-nums font-semibold mt-0.5 truncate ${valueClass}`, valueText),
  );
  if (subText) {
    box.append(createNode('div', 'text-xs text-ink-muted tabular-nums mt-0.5 truncate', subText));
  }
  return box;
}

function buildPositionDetailRow(p) {
  const detailRow = createNode('tr', 'position-detail-row');
  detailRow.id = `pos-detail-${p.symbol}`;
  detailRow.dataset.detailFor = p.symbol;

  const cell = createNode('td', 'detail-cell');
  cell.colSpan = POSITIONS_COL_COUNT;

  const stickyWrap = createNode('div', 'detail-pane-sticky');
  const grid = createNode('div', 'grid grid-cols-1 lg:grid-cols-12 gap-4 lg:gap-6 px-4 sm:px-5 py-3.5');

  // Left: Price Ladder & Lifecycle Context
  const ladderCol = createNode('div', 'lg:col-span-7 min-w-0');
  const ladderHead = createNode('div', 'flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-border-muted');
  const headLeft = createNode('div', 'flex items-center gap-2');
  headLeft.append(
    createNode('span', 'font-semibold text-ink', `${p.symbol} 价格阶梯与仓位上下文`),
    buildTierBadgeNode(p, 'font-sans'),
  );
  const headRight = createNode('div', 'flex items-center gap-3 text-xs text-ink-muted tabular-nums');
  headRight.append(
    createNode('span', '', `估算市值 ${formatUsd(p.scan_notional)}`),
  );
  if (finiteOrNull(p.price_captured_at_ms) !== null) {
    const sampleWrap = createNode('span', 'inline-flex items-center gap-1');
    sampleWrap.append(
      document.createTextNode('行情 '),
      createTimeNode(Number(p.price_captured_at_ms), 'font-mono', formatBeijingShortDateTime),
    );
    headRight.append(sampleWrap);
  }
  ladderHead.append(headLeft, headRight);
  ladderCol.append(ladderHead);

  const visual = buildPriceLadderVisual(p);
  if (visual) {
    ladderCol.append(visual);
  }

  const writeoffPrice = finiteOrNull(p.writeoff_price);
  const dcaPrice = finiteOrNull(p.dca_price);
  const riskLabel = isClosingPosition(p)
    ? '风险线'
    : writeoffPrice !== null
      ? '注销价 (T3 出清)'
      : '补仓线 (-50%)';
  const riskVal = isClosingPosition(p)
    ? '待全平'
    : writeoffPrice !== null
      ? formatUsdPrice(writeoffPrice)
      : formatUsdPrice(dcaPrice);
  const riskClass = isClosingPosition(p)
    ? 'text-warn'
    : writeoffPrice !== null
      ? 'text-tier-t31'
      : dcaPrice !== null
        ? 'text-warn'
        : 'text-ink-muted';

  const statsStrip = createNode(
    'div',
    'grid grid-cols-2 sm:grid-cols-5 gap-y-2.5 gap-x-4 sm:gap-x-0 sm:divide-x sm:divide-border-muted pt-2.5 mt-2 border-t border-border-subtle',
  );
  statsStrip.append(
    buildDetailStatCell(riskLabel, riskVal, riskClass),
    buildDetailStatCell('层级锚点', formatUsdPrice(p.tier_anchor_price), 'text-ink-secondary'),
    buildDetailStatCell('持仓均价', formatUsdPrice(p.avg_entry_price), 'text-ink-secondary'),
    buildDetailStatCell('最近巡检价', formatUsdPrice(p.scan_price), 'text-ink'),
    buildDetailStatCell(
      '止盈触发价',
      isClosingPosition(p) ? '待全平' : formatUsdPrice(p.tp_price),
      isClosingPosition(p) ? 'text-warn' : finiteOrNull(p.tp_price) !== null ? 'text-gain' : 'text-ink-muted',
    ),
  );
  ladderCol.append(statsStrip);

  if (finiteOrNull(p.updated_at_ms) !== null) {
    const metaLine = createNode('div', 'mt-2 pt-2 border-t border-border-subtle flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-ink-muted tabular-nums');
    const updatedWrap = createNode('span', 'inline-flex items-center gap-1');
    updatedWrap.append(
      document.createTextNode('仓位更新时间 '),
      createTimeNode(Number(p.updated_at_ms), 'font-mono', formatBeijingDateTime),
    );
    metaLine.append(
      updatedWrap,
      createNode('span', '', `已完成止盈批数 ${p.completed_batches}`),
    );
    ladderCol.append(metaLine);
  }

  // Right: Recent Associated Fills
  const fillsCol = createNode('div', 'lg:col-span-5 lg:border-l lg:border-border-muted lg:pl-5 min-w-0 flex flex-col');
  const fillsHead = createNode('div', 'flex items-center justify-between gap-2 pb-2 border-b border-border-muted');
  fillsHead.append(createNode('span', 'font-semibold text-ink', '近期关联成交'));

  const inspectBtn = createNode(
    'button',
    'text-xs font-semibold text-accent hover:text-accent-hover underline decoration-dotted underline-offset-2 cursor-pointer',
    '在成交明细中查看 →',
  );
  inspectBtn.type = 'button';
  inspectBtn.dataset.inspectFillsSymbol = p.symbol;
  fillsHead.append(inspectBtn);
  fillsCol.append(fillsHead);

  const symbolFills = getRecentFillsForSymbol(p.symbol, 4);
  if (symbolFills.length === 0) {
    fillsCol.append(
      createNode(
        'div',
        'py-4 text-xs text-ink-muted',
        `最近 ${state.fillsLimit} 笔已加载成交窗口内无 ${p.symbol} 记录`,
      ),
    );
  } else {
    const list = createNode('div', 'divide-y divide-border-subtle mt-1');
    for (const fill of symbolFills) {
      const isBuy = fill.side === 'BUY';
      const row = createNode('div', 'py-1.5 flex items-center justify-between gap-2 text-xs');
      const left = createNode('div', 'flex items-center gap-2 min-w-0');
      left.append(
        createNode(
          'span',
          `px-1.5 py-0.5 rounded text-xs font-semibold shrink-0 ${
            isBuy ? 'bg-tier-t1-bg text-accent' : 'bg-loss-bg text-loss'
          }`,
          isBuy ? '买入' : '卖出',
        ),
        createNode(
          'span',
          'font-mono tabular-nums text-ink-secondary truncate',
          `${formatUsdPrice(fill.price)} × ${formatQty(fill.qty)}`,
        ),
      );
      const right = createNode('div', 'flex items-center gap-2.5 shrink-0 tabular-nums');
      const valueText = isBuy
        ? formatUsd(Number(fill.price) * Number(fill.qty))
        : formatSignedUsd(fill.realized_pnl);
      right.append(
        createNode('span', `font-display font-semibold ${isBuy ? 'text-ink' : pnlColorClass(fill.realized_pnl)}`, valueText),
        createTimeNode(fill.traded_at_ms, 'font-mono text-ink-muted', formatBeijingShortDateTime),
      );
      row.append(left, right);
      list.append(row);
    }
    fillsCol.append(list);
  }

  grid.append(ladderCol, fillsCol);
  stickyWrap.append(grid);
  cell.append(stickyWrap);
  detailRow.append(cell);
  return detailRow;
}

function populatePositionRow(row, p) {
  const metrics = computePositionMetrics(p);
  const isExpanded = state.expandedSymbols.has(p.symbol);

  row.dataset.symbol = p.symbol;
  row.dataset.tier = String(p.tier);
  row.dataset.scan_price = finiteOrNull(p.scan_price) === null ? '' : String(p.scan_price);
  row.dataset.tp_distance_pct = metrics.tp_distance_pct === null ? '' : String(metrics.tp_distance_pct);
  row.dataset.risk_distance_pct = metrics.risk_distance_pct === null ? '' : String(metrics.risk_distance_pct);
  row.dataset.entry_notional = finiteOrNull(p.entry_notional) === null ? '' : String(p.entry_notional);
  row.dataset.estimated_unrealized_pnl = finiteOrNull(p.estimated_unrealized_pnl) === null
    ? ''
    : String(p.estimated_unrealized_pnl);
  row.dataset.pnl_pct = metrics.pnl_pct === null ? '' : String(metrics.pnl_pct);

  const rowClasses = [];
  if (metrics.risk_level === 'triggered') rowClasses.push('row-risk-triggered');
  else if (metrics.risk_level === 'near') rowClasses.push('row-risk-near');
  if (state.highlightedSymbol === p.symbol) rowClasses.push('row-locate-highlight');
  if (isExpanded) rowClasses.push('row-is-expanded');
  row.className = rowClasses.join(' ');

  const existingHeader = row.firstElementChild;
  const existingBtn = existingHeader?.tagName === 'TH'
    ? existingHeader.querySelector('[data-expand-symbol]')
    : null;
  let symbolHeader;
  if (existingBtn && existingBtn.dataset.expandSymbol === p.symbol) {
    existingBtn.setAttribute('aria-expanded', String(isExpanded));
    existingBtn.setAttribute('aria-label', `${isExpanded ? '收起' : '展开'} ${p.symbol} 价格阶梯与关联成交`);
    symbolHeader = existingHeader;
  } else {
    symbolHeader = createNode('th', 'font-display');
    symbolHeader.scope = 'row';
    const expandBtn = createNode('button', 'row-expand-btn');
    expandBtn.type = 'button';
    expandBtn.dataset.expandSymbol = p.symbol;
    expandBtn.setAttribute('aria-expanded', String(isExpanded));
    expandBtn.setAttribute('aria-controls', `pos-detail-${p.symbol}`);
    expandBtn.setAttribute('aria-label', `${isExpanded ? '收起' : '展开'} ${p.symbol} 价格阶梯与关联成交`);
    expandBtn.append(
      createSvgIcon([{ d: 'M4.25 2.75 7.75 6l-3.5 3.25' }], {
        className: 'row-expand-chevron',
        viewBox: '0 0 12 12',
        strokeWidth: '1.8',
      }),
      createNode('span', '', p.symbol),
    );
    symbolHeader.append(expandBtn);
  }

  const tierCell = createNode('td', '');
  tierCell.append(buildTierBadgeNode(p, 'font-sans'));

  const tpCell = buildTakeProfitCell(p, metrics);
  const scanPriceStr = formatUsdPrice(p.scan_price);
  const scanHasPrice = scanPriceStr !== '—';
  const riskCell = buildRiskTriggerCell(p);

  const unpnlVal = finiteOrNull(p.estimated_unrealized_pnl);
  const unpnlCell = createNode(
    'td',
    unpnlVal !== null
      ? `text-right font-display tabular-nums font-bold ${pnlColorClass(unpnlVal)}`
      : 'text-right font-display tabular-nums text-ink-muted',
    unpnlVal !== null ? formatSignedUsd(unpnlVal) : '—',
  );

  const pnlPctCell = createNode(
    'td',
    metrics.pnl_pct !== null
      ? `text-right font-display tabular-nums font-semibold pr-4 ${pnlColorClass(metrics.pnl_pct)}`
      : 'text-right font-display tabular-nums pr-4 text-ink-muted',
    metrics.pnl_pct !== null ? formatSignedPercent(metrics.pnl_pct) : '—',
  );

  const dataCells = [
    tierCell,
    createNode('td', 'text-right font-mono tabular-nums text-ink-secondary', formatUsdPrice(p.avg_entry_price)),
    createNode(
      'td',
      scanHasPrice
        ? 'text-right font-mono tabular-nums text-ink font-medium'
        : 'text-right font-mono tabular-nums text-ink-muted',
      scanPriceStr,
    ),
    tpCell,
    riskCell,
    createNode('td', 'text-right font-mono tabular-nums text-ink-secondary', formatQty(p.qty)),
    createNode('td', 'text-right font-display tabular-nums text-ink font-semibold', formatUsd(p.entry_notional)),
    unpnlCell,
    pnlPctCell,
  ];

  if (row.firstElementChild === symbolHeader) {
    // Keep existing <th scope="row"> in place so keyboard focus on the expand button survives polls.
    while (row.children.length > 1) {
      row.children[row.children.length - 1].remove();
    }
    row.append(...dataCells);
  } else {
    row.replaceChildren(symbolHeader, ...dataCells);
  }
  return row;
}

export function togglePositionDetail(symbol) {
  if (!symbol) return;
  const tbody = document.getElementById('position-table-body');
  if (!tbody) return;

  const mainRow = Array.from(tbody.rows).find(r => r.dataset.symbol === symbol);
  if (!mainRow) return;

  const existingDetail = Array.from(tbody.rows).find(r => r.dataset.detailFor === symbol);
  const expandBtn = mainRow.querySelector('[data-expand-symbol]');

  if (state.expandedSymbols.has(symbol)) {
    state.expandedSymbols.delete(symbol);
    mainRow.classList.remove('row-is-expanded');
    if (expandBtn) {
      expandBtn.setAttribute('aria-expanded', 'false');
      expandBtn.setAttribute('aria-label', `展开 ${symbol} 价格阶梯与关联成交`);
    }
    if (existingDetail) existingDetail.remove();
  } else {
    const position = state.allPositions.find(item => item.symbol === symbol);
    if (!position) return;
    state.expandedSymbols.add(symbol);
    mainRow.classList.add('row-is-expanded');
    if (expandBtn) {
      expandBtn.setAttribute('aria-expanded', 'true');
      expandBtn.setAttribute('aria-label', `收起 ${symbol} 价格阶梯与关联成交`);
    }
    const detailRow = buildPositionDetailRow(position);
    if (existingDetail) {
      existingDetail.replaceWith(detailRow);
    } else {
      mainRow.after(detailRow);
    }
  }

  const query = getSearchQuery();
  const sorted = getFilteredSortedPositions(query);
  saveRenderSnapshot(tbody, buildPositionsRenderKey(sorted, query));
}

function reorderRowsInPlace(tbody, sortKey, sortType, direction) {
  const detailBySymbol = new Map();
  const rows = [];
  for (const row of Array.from(tbody.rows)) {
    if (row.dataset.symbol) {
      rows.push(row);
    } else if (row.dataset.detailFor) {
      detailBySymbol.set(row.dataset.detailFor, row);
    }
  }
  if (rows.length <= 1) return;

  rows.sort((rowA, rowB) => {
    const rawA = rowA.dataset[sortKey];
    const rawB = rowB.dataset[sortKey];
    const cmp = compareValues(
      rawA === '' ? null : rawA,
      rawB === '' ? null : rawB,
      sortType,
      direction,
    );
    if (cmp !== 0) return cmp;
    return collator.compare(rowA.dataset.symbol || '', rowB.dataset.symbol || '');
  });

  const canMoveBefore = typeof tbody.moveBefore === 'function';
  for (const row of rows) {
    const pairedDetail = detailBySymbol.get(row.dataset.symbol);
    if (canMoveBefore) {
      tbody.moveBefore(row, null);
      if (pairedDetail) tbody.moveBefore(pairedDetail, null);
    } else {
      tbody.appendChild(row);
      if (pairedDetail) tbody.appendChild(pairedDetail);
    }
  }
}

export function syncSortHeaders() {
  const sortHeaders = document.querySelectorAll('#positions-table thead th[id^="th-"]');
  let activeLabel = state.currentSortKey;
  let activeType = 'number';

  sortHeaders.forEach(th => {
    const headerKey = th.id.slice(3);
    if (headerKey === state.currentSortKey) {
      th.setAttribute('aria-sort', state.currentSortDirection === 'asc' ? 'ascending' : 'descending');
      activeLabel = th.textContent.trim();
      activeType = th.dataset.type || 'number';
    } else {
      th.removeAttribute('aria-sort');
    }
  });
  return { activeLabel, activeType };
}

export function handleSort(key) {
  if (state.currentSortKey === key) {
    state.currentSortDirection = state.currentSortDirection === 'asc' ? 'desc' : 'asc';
  } else {
    state.currentSortKey = key;
    state.currentSortDirection = ASC_DEFAULT_SORT_KEYS.has(key) ? 'asc' : 'desc';
  }
  persistViewState();

  const { activeLabel, activeType } = syncSortHeaders();
  const tbody = document.getElementById('position-table-body');
  const existingDataRows = Array.from(tbody.rows).filter(row => row.dataset.symbol);
  if (existingDataRows.length > 0) {
    reorderRowsInPlace(tbody, state.currentSortKey, activeType, state.currentSortDirection);
    const query = getSearchQuery();
    const sorted = getFilteredSortedPositions(query);
    saveRenderSnapshot(tbody, buildPositionsRenderKey(sorted, query));
    const status = document.getElementById('positions-sort-status');
    const dirLabel = state.currentSortDirection === 'asc' ? '升序' : '降序';
    status.textContent = `已按${activeLabel}${dirLabel}排列，共 ${existingDataRows.length} 行`;
  } else {
    renderPositions();
  }
}

export function syncToolbarFilterStatus() {
  const query = getSearchQuery();
  const clearSearchBtn = document.getElementById('btn-clear-search');
  const searchShortcutHint = document.getElementById('search-shortcut-hint');
  if (clearSearchBtn) {
    clearSearchBtn.classList.toggle('hidden', !query);
  }
  if (searchShortcutHint) {
    searchShortcutHint.style.display = query ? 'none' : '';
  }

  const filterBar = document.getElementById('active-filter-banner');
  const filterTextEl = document.getElementById('active-filter-text');
  if (!filterBar || !filterTextEl) return;

  const parts = [];
  if (state.currentView === 'positions') {
    if (state.currentTierFilter !== 'ALL') {
      parts.push(`层级: ${TIER_FILTER_LABELS[state.currentTierFilter] || state.currentTierFilter}`);
    }
    if (state.currentPnlFilter !== 'ALL') {
      parts.push(`盈亏: ${PNL_FILTER_LABELS[state.currentPnlFilter] || state.currentPnlFilter}`);
    }
  }
  if (query && (state.currentView === 'positions' || state.currentView === 'fills' || state.currentView === 'ranking')) {
    parts.push(`标的: ${query}`);
  }

  filterBar.classList.toggle('hidden', parts.length === 0);
  if (parts.length > 0) {
    filterTextEl.textContent = `已筛选 · ${parts.join(' · ')}`;
  }
}

export function syncFilterButtons() {
  [
    ['all', 'ALL'],
    ['t1', 'T1'],
    ['t2', 'T2'],
    ['t3', 'T3'],
    ['reducing', 'REDUCING'],
    ['closing', 'CLOSING'],
  ].forEach(([suffix, val]) => {
    const btn = document.getElementById(`filter-${suffix}`);
    if (btn) {
      btn.setAttribute('aria-pressed', String(val === state.currentTierFilter));
    }
  });
  const tierSelect = document.getElementById('tier-filter-select');
  if (tierSelect) {
    tierSelect.value = state.currentTierFilter;
  }
  const tierDistList = document.getElementById('tier-distribution-list');
  if (tierDistList && typeof tierDistList.querySelectorAll === 'function') {
    tierDistList.querySelectorAll('[data-filter-tier]').forEach(btn => {
      btn.setAttribute('aria-pressed', String(btn.dataset.filterTier === state.currentTierFilter));
    });
  }
  [
    ['all', 'ALL'],
    ['profit', 'PROFIT'],
    ['loss', 'LOSS'],
  ].forEach(([suffix, val]) => {
    const btn = document.getElementById(`pnl-filter-${suffix}`);
    if (btn) {
      btn.setAttribute('aria-pressed', String(val === state.currentPnlFilter));
    }
  });
}

export function filterTier(tier, { persist = true } = {}) {
  state.currentTierFilter = tier;
  syncFilterButtons();
  if (persist) persistViewState();
  renderPositions();
}

export function filterPnl(pnl, { persist = true } = {}) {
  state.currentPnlFilter = pnl;
  syncFilterButtons();
  if (persist) persistViewState();
  renderPositions();
}

export function updateTableScrollAffordance() {
  const wrap = document.querySelector('.table-shell-wrap');
  const shell = document.querySelector('.table-shell');
  const hint = document.getElementById('table-scroll-hint');
  if (!wrap || !shell) return;

  const hasHorizontalOverflow = shell.scrollWidth > shell.clientWidth + 1;
  const isScrolledX = shell.scrollLeft > 1;
  const hasMoreRight = shell.scrollLeft + shell.clientWidth < shell.scrollWidth - 1;

  shell.classList.toggle('is-scrolled-x', isScrolledX);
  wrap.classList.toggle('has-overflow-right', hasHorizontalOverflow && hasMoreRight);
  if (hint) {
    hint.classList.toggle('hidden', !hasHorizontalOverflow);
  }
}

export function renderPositions() {
  const tbody = document.getElementById('position-table-body');
  const summaryEl = document.getElementById('position-summary-text');
  syncToolbarFilterStatus();

  if (!state.ledgerAvailable) {
    const key = 'WAIT';
    if (isRenderUnchanged(tbody, key)) return;
    showTableMessage(tbody, POSITIONS_COL_COUNT, 'py-12 text-center text-ink-muted font-sans', '等待账本数据');
    summaryEl.textContent = '托管持仓: —';
    saveRenderSnapshot(tbody, key);
    updateTableScrollAffordance();
    return;
  }
  if (state.allPositions.length === 0) {
    const key = 'EMPTY';
    if (isRenderUnchanged(tbody, key)) return;
    showTableMessage(tbody, POSITIONS_COL_COUNT, 'py-12 text-center text-ink-muted font-sans', '暂无托管持仓记录');
    summaryEl.textContent = '托管持仓: 0 个标的';
    saveRenderSnapshot(tbody, key);
    updateTableScrollAffordance();
    return;
  }

  const query = getSearchQuery();
  const filtered = getFilteredSortedPositions(query);
  const key = buildPositionsRenderKey(filtered, query);
  if (isRenderUnchanged(tbody, key)) {
    updateTableScrollAffordance();
    return;
  }

  if (filtered.length === 0) {
    showTableMessage(tbody, POSITIONS_COL_COUNT, 'py-10 text-center text-ink-muted font-sans', '无符合当前筛选条件的托管标的', {
      withResetBtn: true,
    });
    summaryEl.textContent = `显示 0 / ${state.allPositions.length} 个托管标的`;
    saveRenderSnapshot(tbody, key);
    updateTableScrollAffordance();
    return;
  }

  const existingBySymbol = new Map();
  const existingDetailsBySymbol = new Map();
  for (const row of Array.from(tbody.rows)) {
    if (row.dataset.symbol) {
      existingBySymbol.set(row.dataset.symbol, row);
    } else if (row.dataset.detailFor) {
      existingDetailsBySymbol.set(row.dataset.detailFor, row);
    }
  }

  const nextNodes = [];
  for (const p of filtered) {
    const row = existingBySymbol.get(p.symbol) || document.createElement('tr');
    populatePositionRow(row, p);
    nextNodes.push(row);
    if (state.expandedSymbols.has(p.symbol)) {
      const freshDetail = buildPositionDetailRow(p);
      const prevDetail = existingDetailsBySymbol.get(p.symbol);
      if (prevDetail) {
        prevDetail.replaceChildren(...Array.from(freshDetail.children));
        nextNodes.push(prevDetail);
      } else {
        nextNodes.push(freshDetail);
      }
    }
  }

  const currentRows = Array.from(tbody.rows);
  const sameSequence = currentRows.length === nextNodes.length
    && currentRows.every((row, idx) => row === nextNodes[idx]);
  if (!sameSequence) {
    tbody.replaceChildren(...nextNodes);
  }

  summaryEl.textContent = `显示 ${filtered.length} / ${state.allPositions.length} 个托管标的`;
  saveRenderSnapshot(tbody, key);
  updateTableScrollAffordance();
}

export function renderFills(buyFills, sellFills) {
  syncToolbarFilterStatus();
  const query = getSearchQuery();
  const filteredBuys = query ? buyFills.filter(f => f.symbol.includes(query)) : buyFills;
  const filteredSells = query ? sellFills.filter(f => f.symbol.includes(query)) : sellFills;

  renderFillGroup('buy-fills-list', 'buy-fills-count', filteredBuys, 'BUY', buyFills.length, query);
  renderFillGroup('sell-fills-list', 'sell-fills-count', filteredSells, 'SELL', sellFills.length, query);
}

function renderFillGroup(listId, countId, fills, side, totalCount = fills.length, query = '') {
  const list = document.getElementById(listId);
  const countEl = document.getElementById(countId);

  if (!state.ledgerAvailable) {
    const key = `WAIT:${side}`;
    if (isRenderUnchanged(list, key)) return;
    countEl.textContent = '—';
    showMessage(list, 'text-ink-muted text-xs py-6 text-center', '等待账本数据');
    saveRenderSnapshot(list, key);
    return;
  }

  const isFiltered = Boolean(query);
  const key = JSON.stringify([
    side,
    isFiltered,
    totalCount,
    state.fillsLimit,
    fills.map(f => [f.symbol, f.price, f.qty, f.realized_pnl, f.commission, f.commission_asset, f.traded_at_ms]),
  ]);
  if (isRenderUnchanged(list, key)) return;

  countEl.textContent = isFiltered
    ? `筛选命中 ${fills.length} / 最近 ${totalCount} 笔`
    : `最近 ${fills.length} 笔订单`;
  if (fills.length === 0) {
    const emptyText = isFiltered
      ? '无匹配该标的的成交记录'
      : (side === 'BUY' ? '暂无买入成交明细' : '暂无卖出成交明细');
    showMessage(list, 'text-ink-muted text-xs py-6 text-center', emptyText, {
      withResetBtn: isFiltered,
    });
    saveRenderSnapshot(list, key);
    return;
  }

  const items = fills.map(fill => {
    const isBuy = side === 'BUY';
    const amount = isBuy
      ? formatUsd(Number(fill.price) * Number(fill.qty))
      : formatSignedUsd(fill.realized_pnl);
    const amountLabel = isBuy ? '成交额' : '已实现毛盈亏';
    const amountClass = isBuy ? 'text-ink' : pnlColorClass(fill.realized_pnl);

    const item = createNode('article', 'py-3 flex items-center justify-between gap-4 text-xs');
    const identity = createNode('div', 'min-w-0');
    const symbolWrap = createNode('div', 'min-w-0');
    symbolWrap.append(
      buildSymbolLocateButton(
        fill.symbol,
        'font-display font-semibold text-ink truncate',
        '在持仓工作台中定位',
      ),
    );
    identity.append(
      symbolWrap,
      createNode(
        'p',
        'text-ink-muted text-xs mt-0.5 font-mono tabular-nums',
        `均价 ${formatUsdPrice(fill.price)} · 数量 ${formatQty(fill.qty)}`,
      ),
    );

    const feeText = formatCommission(fill.commission, fill.commission_asset);
    if (feeText !== null) {
      const isNonUsdt = fill.commission_asset && fill.commission_asset !== 'USDT';
      const feeLine = createNode(
        'p',
        `text-xs mt-0.5 font-mono tabular-nums ${isNonUsdt ? 'text-warn font-medium' : 'text-ink-muted'}`,
        isNonUsdt ? `手续费 ${feeText} (非USDT)` : `手续费 ${feeText}`,
      );
      identity.append(feeLine);
    }

    const details = createNode('div', 'shrink-0 text-right');
    const timeNode = createTimeNode(fill.traded_at_ms, 'block mt-0.5 text-xs text-ink-muted font-mono tabular-nums', formatBeijingTime);
    details.append(
      createNode('span', 'block text-xs text-ink-muted', amountLabel),
      createNode('span', `block font-display font-semibold tabular-nums ${amountClass}`, amount),
      timeNode,
    );
    item.append(identity, details);
    return item;
  });
  list.replaceChildren(...items);
  saveRenderSnapshot(list, key);
}
