'use strict';

const byId = (id) => document.getElementById(id);
const chart = marketChart();
const units = ['15m', '1h', '4h'];
const frames = [...document.querySelectorAll('[data-frame]')].map((button) => button.dataset.frame);
const coverageFrames = [...frames, 'spot_1m', 'spot_5m'];
const state = { symbols: [], symbol: '', frame: '15m', side: 'both', view: 'market', detail: null, usage: 'days' };
const studies = [...document.querySelectorAll('.studies a')].map((link) => link.hash.slice(1));
let studyHours = 24, reviewUnit = '1h', reviewDays = '0', reviewMinimum = '0';
let activeRequest, feed, nextObservation;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function valueOf(input) {
  return input == null || input === '' || !Number.isFinite(Number(input)) ? null : Number(input);
}

function digits(value, tickSize) {
  if (valueOf(tickSize) > 0) {
    const [amount, exponent] = Number(tickSize).toExponential().split('e');
    return Math.min(20, Math.max(0, (amount.split('.')[1]?.length || 0) - Number(exponent)));
  }
  if (value >= 1000) return 2;
  if (value >= 1) return value >= 100 ? 2 : 4;
  return value > 0 ? Math.min(10, 4 - Math.floor(Math.log10(value))) : 2;
}

function price(value, precision = digits(value)) {
  if (valueOf(value) == null) return '—';
  return Number(value).toLocaleString('en-US', { minimumFractionDigits: precision, maximumFractionDigits: precision });
}

function quotePrice(quote, field = 'lastPrice') {
  return price(quote[field], digits(quote[field], quote.tickSize));
}

function frameLabel(frame) {
  return frame.replace('spot_', '现货 ').replace(/[dw]$/, (suffix) => suffix.toUpperCase());
}

function compact(value) {
  if (valueOf(value) == null) return '—';
  return Number(value).toLocaleString('en-US', { notation: 'compact', maximumFractionDigits: 2 });
}

function bytes(value) {
  if (valueOf(value) == null) return '—';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let size = Number(value), index = 0;
  while (Math.abs(size) >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
  return `${size.toFixed(index ? 2 : 0)} ${units[index]}`;
}

function percent(value, places = 2) {
  if (valueOf(value) == null) return '—';
  return `${value > 0 ? '+' : ''}${Number(value).toFixed(places)}%`;
}

function side(value) {
  return value > 0 ? 'up' : value < 0 ? 'down' : '';
}

function timeText(ms, full = false) {
  if (!Number.isSafeInteger(ms) || ms <= 0 || ms > 8640000000000000-28800000) return '—';
  const stamp = new Date(ms + 28800000).toISOString();
  return stamp.slice(full ? 0 : 5, 19).replace('T', ' ');
}

function asset(symbol) {
  const base = symbol.slice(0, -4);
  const node = element('span', null, 'asset');
  const name = element('span', base);
  name.append(element('small', '/USDT'));
  node.append(tokenIcon(base), name);
  node.title = symbol;
  return node;
}

function sparkline(item, description = '近期 5 分钟收盘价') {
  const points = item.trend || [];
  if (points.length < 2) return element('span', '—', 'muted');
  const min = Math.min(...points), max = Math.max(...points);
  const coords = points.map((value, index) => {
    const horizontal = index * 78 / (points.length - 1) + 1;
    const vertical = min === max ? 15 : 26 - 22 * (value - min) / (max - min);
    return `${horizontal.toFixed(1)},${vertical.toFixed(1)}`;
  }).join(' ');
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 80 30');
  svg.setAttribute('aria-label', description);
  svg.setAttribute('class', `spark ${side(points.at(-1) - points[0])}`);
  svg.innerHTML = `<polygon points="1,30 ${coords} 79,30" fill="currentColor" opacity=".08"/><polyline points="${coords}" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>`;
  return svg;
}

function renderList() {
  byId('count').textContent = state.symbols.length;
  const list = byId('symbols');
  const focused = list.contains(document.activeElement) ? document.activeElement.dataset.symbol : null;
  list.replaceChildren(...state.symbols.map((item) => {
    const button = element('button', null, 'watch-row');
    button.dataset.symbol = item.symbol;
    button.setAttribute('aria-pressed', String(item.symbol === state.symbol));
    button.setAttribute('aria-label', item.symbol);
    button.append(asset(item.symbol), sparkline(item), element('span', quotePrice(item.quote), 'last-price'),
      element('span', percent(item.quote.changePct), `delta ${side(item.quote.changePct)}`));
    return button;
  }));
  if (focused) [...list.children].find((button) => button.dataset.symbol === focused)?.focus({ preventScroll: true });
}

function renderPicker() {
  const term = byId('query').value.trim().toUpperCase().replace('/', '');
  const matches = state.symbols.filter((item) => item.symbol.includes(term));
  byId('matches').replaceChildren(...matches.map((item) => {
    const button = element('button');
    button.dataset.symbol = item.symbol;
    button.append(asset(item.symbol), element('span', quotePrice(item.quote)),
      element('span', percent(item.quote.changePct), side(item.quote.changePct)));
    return button;
  }));
  if (!matches.length) byId('matches').append(element('p', '未找到匹配的合约', 'placeholder'));
}

function renderLastPrice() {
  const {quote} = state;
  if (!quote) return;
  const last = feed?.live?.close ?? quote.lastPrice;
  const text = price(last, digits(last, feed?.tickSize ?? quote.tickSize));
  byId('price').textContent = text;
  for (const node of document.querySelectorAll('.watch-row[aria-pressed=true] .last-price, .midpoint .last-price')) {
    node.textContent = text;
  }
}

function renderTicker(item) {
  const quote = item.quote;
  state.quote = quote;
  const base = item.symbol.slice(0, -4);
  byId('error').hidden = true;
  byId('coin').replaceChildren(tokenIcon(base));
  byId('pair').textContent = `${base}/USDT`;
  renderLastPrice();
  const change = byId('change');
  change.className = side(quote.changePct);
  change.replaceChildren();
  if (change.className) change.append(icon(change.className));
  change.append(percent(quote.changePct), element('small', '24h'));
  byId('mark').textContent = quotePrice(quote, 'markPrice');
  byId('high').textContent = quotePrice(quote, 'highPrice');
  byId('low').textContent = quotePrice(quote, 'lowPrice');
  byId('turnover').textContent = compact(quote.quoteVolume);
  byId('turnover').title = price(quote.quoteVolume, 2);
  byId('funding').textContent = quote.fundingRate == null ? '—' : percent(100 * quote.fundingRate, 4);
  byId('funding').className = side(quote.fundingRate);
  byId('oi-unit').textContent = base;
  byId('oi').textContent = compact(quote.openInterest);
  byId('oi').title = price(quote.openInterest, 3);
  byId('quantity-unit').textContent = `数量 (${base})`;
  const archived = quote.source === 'snapshot';
  const status = byId('status');
  const current = !archived && quote.fresh && ['healthy', 'degraded'].includes(state.services.collector.status);
  const warning = !archived && !current;
  status.className = `badge ${current ? 'up' : warning ? 'down' : ''}`;
  byId('mode').textContent = archived ? '历史快照' : current ? '实时行情' : quote.updated ? '行情延迟' : '等待行情';
  byId('updated').textContent = archived ? timeText(quote.updated) : timeText(quote.updated).slice(-8);
  byId('updated').title = `报价时间 ${timeText(quote.updated, true)} UTC+8`;
  byId('data-note').textContent = `币安 USDT 永续 · ${byId('mode').textContent} ${timeText(quote.updated, true)} UTC+8 · 概览每 15 秒刷新`;
  if (warning) showError('行情尚未就绪或已过期，当前展示最近一次记录。请查看系统状态。');
}

function track(parts) {
  const bar = element('div', null, 'track');
  parts.forEach(([tone, value]) => {
    const segment = element('span', null, tone);
    segment.style.flexGrow = value;
    bar.append(segment);
  });
  return bar;
}

function renderBook() {
  const book = byId('book');
  const {depth, quote} = state.detail || {};
  if (!depth?.asks?.length || !depth?.bids?.length) {
    book.replaceChildren(element('div', '暂无可用的盘口数据', 'placeholder'));
    return;
  }
  const count = state.side === 'both' ? 5 : 10;
  const priceDigits = digits(quote.lastPrice, quote.tickSize);
  const quantityDigits = Number(quote.lastPrice) >= 1000 ? 3 : 2;
  function levels(name) {
    let total = 0;
    const rows = depth[name].slice(0, count).map(([value, quantity]) => {
      total += Number(quantity);
      return { value, quantity, total };
    });
    if (name === 'asks') rows.reverse();
    return { rows, total };
  }
  const asks = levels('asks'), bids = levels('bids');
  const largest = Math.max(asks.total, bids.total);
  function row(item, tone) {
    const node = element('div', null, 'level');
    node.style.setProperty('--size', `${100 * item.total / largest}%`);
    node.style.setProperty('--side', `var(--${tone})`);
    node.append(element('span', price(item.value, priceDigits)), element('span', price(item.quantity, quantityDigits)),
      element('span', price(item.total, quantityDigits)));
    return node;
  }
  const spread = Number(depth.asks[0][0]) - Number(depth.bids[0][0]);
  const middle = element('div', null, 'midpoint');
  middle.append(element('span', quotePrice(quote), `last-price ${side(quote.changePct)}`),
    element('span', `价差 ${price(spread, priceDigits)}`, 'meta'));
  const ratio = 100 * bids.total / (asks.total + bids.total);
  const balance = element('div', null, 'balance');
  balance.title = `最优 ${count} 档买卖数量占比`;
  balance.append(element('span', `买 ${ratio.toFixed(1)}%`, 'up'), track([['up', ratio], ['down', 100 - ratio]]),
    element('span', `${(100 - ratio).toFixed(1)}% 卖`, 'down'));
  book.replaceChildren();
  if (state.side !== 'bids') book.append(...asks.rows.map((item) => row(item, 'down')));
  book.append(middle);
  if (state.side !== 'asks') book.append(...bids.rows.map((item) => row(item, 'up')));
  book.append(balance);
  renderLastPrice();
}

function accuracyText(stats) {
  return stats?.total && stats.accuracyPct != null ? `${stats.accuracyPct}%` : '暂无样本';
}

function predictionState(record, unit) {
  const result = record.results?.[unit];
  if (result?.correct === true) return element('span', '命中', 'up');
  if (result?.correct === false) return element('span', '未命中', 'down');
  const due = record.horizons?.[unit]?.dueMs;
  return element('span', due <= state.detail.generatedAt ? '到期缺证' : '待核验', 'muted');
}

function directionTone(direction) {
  return { '上涨': 'up', '下跌': 'down', '震荡': 'neutral' }[direction];
}

function renderPerformance(periods) {
  const grid = element('div', null, 'performance');
  for (const period of periods) {
    const button = element('button');
    const label = frameLabel(period.frame);
    button.title = `${timeText(period.closedAt)} 收盘 · 查看 ${label} 图表`;
    button.append(element('span', label, 'meta'),
      element('strong', percent(period.changePct), side(period.changePct)),
      sparkline(period, `${label} 历史收盘价`));
    button.addEventListener('click', () => {
      document.querySelector(`[data-frame="${period.frame}"]`).click();
      byId('chart-panel').scrollIntoView({ block: 'nearest' });
    });
    grid.append(button);
  }
  byId('summary-title').replaceChildren(icon('trend'), '多周期表现');
  byId('forecast-summary').replaceChildren(grid,
    element('p', '涨跌幅按各周期最近一根已收盘 K 线计算 · 暂无已同步的正式预测', 'note'));
}

function renderForecasts() {
  const detail = state.detail;
  const summary = byId('forecast-summary');
  const forecast = detail.latestPrediction;
  const primary = forecast?.horizons?.['1h'];
  const stats = detail.accuracy;
  byId('summary-title').replaceChildren(icon('target'), '预测概览');
  if (!primary && detail.performance?.length) {
    renderPerformance(detail.performance);
  } else if (!primary) {
    summary.replaceChildren(element('p', '暂无正式预测，完成分析并同步后将在这里显示。', 'placeholder'));
  } else {
    const grid = element('div', null, 'forecast-grid');
    const direction = element('div'), distribution = element('div'), accuracy = element('div');
    const tone = directionTone(primary.direction);
    const heading = element('div', null, `reading ${tone}`);
    if (tone === 'down' || tone === 'up') heading.append(icon(tone));
    heading.append(primary.direction, element('small', `${primary.confidence}%`));
    direction.append(element('p', '1h 主方向 · 规则估计', 'meta'), heading,
      element('p', `基准价 ${price(forecast.price)}`, 'meta'));
    const weights = element('div', null, 'distribution');
    const values = ['上涨', '震荡', '下跌'].map((name) => {
      const estimate = primary.estimates?.[name];
      weights.append(element('span', `${name} ${estimate == null ? '—' : `${estimate}%`}`, directionTone(name)));
      return [directionTone(name), estimate || 0];
    });
    distribution.append(element('p', '方向分布', 'meta'), weights, track(values));
    const breakdown = element('div', null, 'breakdown');
    breakdown.append(element('span', `已核验 ${stats.total}`), element('span', `待核验 ${stats.pending}`),
      element('span', `缺证 ${stats.unverified || 0}`));
    accuracy.append(element('p', '1h 累计准确率', 'meta'), element('div', accuracyText(stats), 'reading'), breakdown);
    grid.append(direction, distribution, accuracy);
    const note = element('div', null, 'note');
    note.append(element('span', `发布 ${timeText(forecast.snapshotMs)} · 到期 ${timeText(primary.dueMs)}`),
      element('span', `验证区间 ${price(primary.lower)} – ${price(primary.upper)}`));
    summary.replaceChildren(grid, note);
  }
  byId('scores').replaceChildren(...units.map((unit) => {
    const score = unit === '1h' ? stats : detail.scorecard.auxiliary[unit] || {};
    const panel = element('div');
    panel.append(element('p', `${unit} ${unit === '1h' ? '主周期' : '辅助周期'} · 累计准确率`, 'meta'),
      element('p', accuracyText(score), 'reading'),
      element('p', `命中 ${score.correct || 0} / 已核验 ${score.total || 0}`, 'muted'));
    return panel;
  }));
  const records = byId('records');
  records.replaceChildren(...detail.recentPredictions.map((record) => {
    const row = element('tr');
    const main = record.horizons['1h'];
    row.append(element('td', timeText(record.snapshotMs, true)), element('td', price(record.price)),
      element('td', main.direction, directionTone(main.direction)), element('td', `${main.confidence}%`),
      element('td', `${price(main.lower)} – ${price(main.upper)}`));
    for (const unit of units) {
      const cell = element('td');
      cell.append(predictionState(record, unit));
      cell.title = `到期 ${timeText(record.horizons[unit]?.dueMs)} · 收盘 ${price(record.results[unit]?.close)}`;
      row.append(cell);
    }
    return row;
  }));
  byId('scores-note').textContent = detail.scorecard.warning || (records.children.length
    ? '北京时间 UTC+8 · 规则估计未经校准。准确率仅统计已核验的正式预测。'
    : '该合约暂无已同步的正式预测。');
}

function share(value, total) {
  if (!(total > 0) || valueOf(value) == null) return '—';
  const rate = value * 100 / total;
  return rate > 0 && rate < 0.01 ? '<0.01%' : `${rate.toFixed(2)}%`;
}

function renderUsage() {
  const { usage, archive } = state;
  if (!archive?.storage) return;
  const { storage } = archive;
  const days = usage === 'days', symbols = usage === 'symbols';
  const entries = storage[usage] || [];
  byId('usage-dimension').textContent = days ? '事件日 (UTC)' : symbols ? '币种' : '市场 · 事件类型';
  byId('usage-parts').hidden = !days;
  byId('usage-size').textContent = symbols ? '估算大小' : '大小';
  byId('usage-rows').replaceChildren(...entries.map((item) => {
    const row = element('tr');
    const market = { spot: '现货', futures: '合约' }[item.market] || item.market;
    const label = days ? item.day : symbols ? item.symbol : `${market} · ${item.kind}`;
    row.append(element('td', label || '未标注'), element('td', price(item.rows, 0)));
    if (days) row.append(element('td', price(item.parts, 0)));
    const ratio = element('td');
    if (archive.sizeBytes > 0) {
      const bar = element('progress');
      bar.max = archive.sizeBytes;
      bar.value = item.bytes;
      bar.setAttribute('aria-hidden', 'true');
      ratio.append(bar);
    }
    ratio.append(element('span', share(item.bytes, archive.sizeBytes)));
    row.append(element('td', bytes(item.bytes)), ratio);
    return row;
  }));
  byId('usage-table').hidden = !entries.length;
  byId('usage-note').textContent = !entries.length ? '暂时没有可用的统计数据。'
    : days ? '最近 7 个有数据的 UTC 事件日，显示当前归档占用。'
    : symbols ? '仅统计已分析的分片，按各币种在分片内的行数分摊大小。比例以全部归档为基数。'
    : '按市场和事件类型汇总全部归档。';
}

function renderStorage(archive) {
  const { storage, compaction } = archive;
  const warnings = [storage?.warning, compaction?.error && `自动合并：${compaction.error}`].filter(Boolean);
  byId('storage-alert').hidden = !warnings.length;
  byId('storage-alert').replaceChildren(...warnings.map((text) => element('p', text)));
  byId('compaction').hidden = !compaction;
  if (compaction) {
    const label = byId('merge-state');
    label.textContent = { idle: '待命', working: '合并中', blocked: '受阻', disabled: '已停用', waiting: '等待维护锁' }[compaction.state] || '未知';
    label.className = `tag ${compaction.state === 'blocked' ? 'neutral' : compaction.state === 'working' ? 'up' : ''}`;
    byId('merge-parts').textContent = price(compaction.mergedParts, 0);
    byId('merge-rows').textContent = price(compaction.verifiedRows, 0);
    byId('merge-saved').textContent = bytes(compaction.savedBytes);
    byId('merge-cleanup').textContent = price(compaction.pendingCleanup, 0);
    byId('merge-note').textContent = compaction.lastMergeMs
      ? `最近合并 ${timeText(compaction.lastMergeMs, true)} UTC+8 · 同一行可能多次校验`
      : '暂无合并记录。校验通过并切换索引后才清理原文件。';
  }
  state.archive = archive;
  byId('storage').hidden = !storage;
  if (!storage) return;
  byId('disk-free').textContent = bytes(storage.freeBytes);
  byId('disk-total').textContent = bytes(storage.totalBytes);
  byId('disk-growth').textContent = bytes(storage.dailyBytes);
  for (const days of [30, 90]) byId(`disk-${days}`).textContent = storage.dailyBytes ? bytes(days*storage.dailyBytes) : '—';
  byId('disk-days').textContent = storage.remainingDays == null ? '—'
    : storage.remainingDays === 0 && storage.freeBytes > 0 ? '<0.1 天' : `${storage.remainingDays} 天`;
  byId('profile-rows').textContent = price(storage.profiledRows, 0);
  byId('profile-rate').textContent = share(storage.duplicateRows, storage.keyedRows);
  byId('profile-note').textContent = storage.keyedRows > 0
    ? `分片内重复键 ${price(storage.duplicateRows, 0)} / ${price(storage.keyedRows, 0)} 条。仅统计带事件键的记录，不删除事件。`
    : '暂无带事件键的已分析数据。重复率仅统计同一分片内的重复键，不删除事件。';
  renderUsage();
}

function renderSystem(data) {
  const health = byId('health');
  health.replaceChildren();
  for (const [key, title] of [['collector', '行情采集'], ['verifier', '预测核验']]) {
    const entry = data.services[key];
    const panel = element('article', null, 'panel');
    const status = { healthy: '正常', stale: '心跳过期', unavailable: '未连接', degraded: '需检查' }[entry.status];
    panel.append(element('h2', title), element('p', status, `reading ${entry.status === 'healthy' ? 'up' : 'neutral'}`),
      element('p', entry.ageSec == null ? '未获取服务心跳' : `${entry.ageSec} 秒前收到心跳`, 'muted'));
    if (entry.failed?.length) {
      const names = entry.failed.map((name) => name === ':announcements' ? '币安公告' : name.replace(/^:/, ''));
      panel.append(element('p', `失败任务：${names.join('、')}`, 'down'));
    }
    if (entry.waiting?.length) panel.append(element('p', `等待发布 ${entry.waiting.join('、')}`, 'muted'));
    if (entry.restBackoff > 0) panel.append(element('p', `限频等待 ${entry.restBackoff} 秒`, 'neutral'));
    health.append(panel);
  }
  const db = element('article', null, 'panel');
  db.append(element('h2', '行情数据库'), element('p', data.database.available ? `${data.database.sizeMiB} MiB` : '未挂载', 'reading'),
    element('p', data.database.available ? 'SQLite · 主数据库文件' : '可离线浏览已有快照', 'muted'));
  health.append(db);
  const archive = data.archive || {};
  byId('archive-rows').textContent = Number(archive.archivedRows || 0).toLocaleString('en-US');
  byId('archive-parts').textContent = Number(archive.parts || 0).toLocaleString('en-US');
  byId('archive-size').textContent = bytes(archive.sizeBytes || 0);
  byId('archive-pending').textContent = Number(archive.pendingRows || 0).toLocaleString('en-US');
  byId('archive-pending').className = archive.pendingRows > 50000 ? 'neutral' : '';
  byId('archive-note').textContent = archive.error
    ? `归档异常：${archive.error}`
    : archive.newestPartMs
      ? `最近归档 ${timeText(archive.newestPartMs, true)} UTC+8 · 按 UTC 日期、市场和事件类型分区`
      : '等待首批原始事件 · 按 UTC 日期、市场和事件类型分区';
  byId('archive-note').className = `note ${archive.error ? 'down' : ''}`;
  renderStorage(archive);
  Integrity.render(data.integrity);
  Monitor.quality(data.quality || []);
  renderWatchConfig(data.watchlist || { symbols: [], limit: 32 });
  byId('coverage').replaceChildren(...data.symbols.map((item) => {
    const row = element('tr');
    row.append(element('td', item.symbol), element('td', timeText(item.quote.updated)));
    for (const frame of coverageFrames) {
      row.append(element('td', item.coverage[frame]?.count?.toLocaleString('en-US') ?? '—'));
    }
    return row;
  }));
  byId('coverage-note').textContent = `更新时间 ${timeText(data.generatedAt, true)} UTC+8 · ${data.database.available ? '数据库记录' : '各币种最近快照'} · 共 ${data.symbols.length} 个合约`;
}

function renderWatchConfig(config) {
  const rows = config.symbols || [];
  byId('watch-limit').textContent = `${rows.length} / ${config.limit || 32}`;
  byId('watch-config').replaceChildren(...rows.map((item) => {
    const row = element('div', null, 'watch-config-row');
    row.append(asset(item.symbol), element('span', `自 ${timeText(item.createdMs)} 起持续采集`, 'muted'));
    const remove = element('button', '移除', 'danger-button');
    remove.type = 'button';
    remove.dataset.removeWatch = item.symbol;
    remove.setAttribute('aria-label', `停止永久关注 ${item.symbol}`);
    row.append(remove);
    return row;
  }));
  if (!rows.length) byId('watch-config').append(element('p', '尚未配置永久关注合约', 'placeholder'));
}

function showError(message) {
  byId('error').textContent = message;
  byId('error').hidden = false;
}

function candleStatus(name, text) {
  const status = byId('candle-status');
  if (status.textContent === text && status.dataset.state === name) return;
  status.dataset.state = name;
  status.textContent = text;
}

function resetCandles() {
  feed?.stream?.close();
  clearTimeout(feed?.reconnect);
  clearTimeout(feed?.heartbeat);
  clearTimeout(feed?.clock);
  feed = null;
  byId('countdown').hidden = byId('candle-gap').hidden = true;
  candleStatus('loading', '正在读取');
  chart.showNote('正在读取 K 线…');
  renderLastPrice();
}

function countdownText(ms) {
  const seconds = Math.ceil(ms / 1000);
  const days = Math.floor(seconds / 86400);
  const parts = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60];
  return (days ? `${days}天 ` : '') + parts.map((part) => String(part).padStart(2, '0')).join(':');
}

function renderCandles(clockOnly = false) {
  clearTimeout(feed.clock);
  const timer = byId('countdown');
  let delay = feed.delay || (feed.delayed ? '行情延迟' : '');
  if (feed.live) {
    const now = feed.serverTime + (performance.now() - feed.receivedAt);
    const left = feed.live.closeMs + 1 - now;
    const fresh = feed.live.updated + 15000 - now;
    if (left > 0 && fresh > 0) {
      const text = countdownText(left);
      if (timer.textContent !== text) timer.textContent = text;
      feed.clock = setTimeout(() => renderCandles(true), Math.ceil(Math.min(left % 1000 || 1000, fresh)));
      if (clockOnly) return;
    } else {
      feed.live = null;
      if (left > 0) delay ||= '行情延迟';
    }
  }
  const {closed, live, source} = feed;
  timer.hidden = !live;
  byId('candle-gap').hidden = !feed.gap;
  if (source === 'snapshot') candleStatus('history', '历史快照');
  else if (delay) candleStatus('delayed', delay);
  else if (live) candleStatus('live', '实时 · 未收盘');
  else candleStatus('waiting', '等待实时 K 线');
  const tickSize = feed.tickSize ?? state.quote?.tickSize;
  const precision = digits(live?.close ?? state.quote?.lastPrice ?? closed.at(-1)?.close, tickSize);
  chart.update(`${state.symbol}/${state.frame}`, live ? [...closed, live] : closed, (value) => price(value, precision), tickSize);
  renderLastPrice();
}

function connectCandles() {
  if (document.hidden || state.view !== 'market' || feed?.source !== 'database' || feed.stream) return;
  let stream;
  try {
    stream = new EventSource(`/api/symbols/${state.symbol}/candles/stream?frame=${state.frame}`);
  } catch {
    feed.delay = '定时刷新';
    return;
  }
  feed.stream = stream;
  function reconnect() {
    if (feed?.stream !== stream) return;
    stream.close();
    feed.stream = null;
    clearTimeout(feed.heartbeat);
    feed.delay = '推送中断';
    candleStatus('delayed', feed.delay);
    feed.reconnect = setTimeout(connectCandles, 3000);
  }
  stream.onerror = reconnect;
  stream.onmessage = (event) => {
    if (feed?.stream !== stream) return;
    let payload;
    try { payload = JSON.parse(event.data); } catch { return reconnect(); }
    clearTimeout(feed.heartbeat);
    feed.heartbeat = setTimeout(reconnect, 15000);
    receiveCandles(payload, true);
  };
  feed.heartbeat = setTimeout(reconnect, 15000);
}

function receiveCandles(payload, streamed = false) {
  if (document.hidden || state.view !== 'market' || payload.symbol !== state.symbol || payload.frame !== state.frame) return;
  if (feed?.source !== payload.source) {
    if (feed) resetCandles();
    feed = { source: payload.source, closed: [] };
    if (feed.source === 'database') connectCandles();
  }
  const older = payload.serverTime < feed.serverTime || payload.live?.updated < feed.live?.updated
    || (!streamed && payload.serverTime === feed.serverTime && feed.stream != null);
  if (older && streamed) return;
  const history = streamed ? feed.closed : payload.candles;
  const tail = streamed ? payload.candles : older ? feed.closed.slice(-2) : [];
  const merged = new Map([...history, ...tail].map((row) => [row.openMs, row]));
  feed.closed = [...merged.values()].sort((first, second) => first.openMs - second.openMs).slice(-400);
  // A tail update can repair a missing close, but must not hide an older gap.
  feed.gap = (older ? feed.gap : payload.gap) || feed.closed.some((row, index) =>
    index > 0 && row.openMs !== feed.closed[index - 1].closeMs + 1);
  if (!older) {
    feed.serverTime = payload.serverTime;
    feed.receivedAt = payload.receivedAt ?? performance.now();
    feed.tickSize = payload.tickSize;
    feed.delayed = payload.delayed;
    if (streamed) feed.delay = '';
    const live = payload.source === 'database' && payload.live;
    feed.live = live && live.openMs > (feed.closed.at(-1)?.openMs ?? -1) ? live : null;
  }
  renderCandles();
}

const quantViews = ['factors', 'matrix', 'portfolio', 'daily'];
const dataViews = ['history', 'warehouse', 'quality'];
const independentPages = ['system', 'radar', 'alerts', ...dataViews, ...quantViews];
const pages = ['market', 'forecasts', 'lab', 'workstation', ...independentPages];

function view() {
  const key = location.hash.slice(1);
  return [...studies, ...pages].includes(key) ? key : 'market';
}

function navigate() {
  if (['factors','matrix'].includes(state.view)) Studio.close();
  if (state.view === 'portfolio') PortfolioDesk.close();
  if (state.view === 'daily') DailyDesk.close();
  if (state.view === 'history') HistoryDesk.close();
  if (state.view === 'warehouse') Warehouse.close();
  if (state.view === 'workstation') Workstation.close();
  if (state.view === 'alerts') AlertDesk.close();
  if (state.view === 'lab') Lab.close();
  if (state.view === 'forecasts') Replay.close();
  state.view = view();
  Research.clear();
  if (state.view !== 'market') {
    resetCandles();
    if (byId('chart-panel').classList.contains('expanded')) expand();
  }
  const inDesk = studies.includes(state.view);
  for (const anchor of document.querySelectorAll('nav a, .studies a, #forecast-nav a, .workspace-links a')) {
    const parent = anchor.closest('nav') && ((state.view === 'lab' && anchor.hash === '#forecasts') ||
      (quantViews.includes(state.view) && anchor.hash === '#factors') || (dataViews.includes(state.view) && anchor.hash === '#history'));
    if (parent || anchor.hash === `#${state.view}` || (anchor.hasAttribute('data-research') && inDesk)) {
      anchor.setAttribute('aria-current', 'page');
      document.title = `${anchor.textContent} · MarketDataHub`;
    } else anchor.removeAttribute('aria-current');
  }
  updateVisibility();
  window.scrollTo(0, 0);
  refresh(true);
}

function updateVisibility() {
  const independent = independentPages.includes(state.view);
  const enabled = Boolean(state.symbol) || independent;
  for (const key of pages) {
    if (key === 'factors' || key === 'matrix') continue;
    byId(key === 'quality' ? 'quality-center' : key).hidden = !enabled || state.view !== key;
  }
  byId('studio').hidden = !['factors','matrix'].includes(state.view);
  byId('quant-nav').hidden = !quantViews.includes(state.view);
  byId('data-nav').hidden = !dataViews.includes(state.view);
  byId('research').hidden = !enabled || !studies.includes(state.view);
  byId('forecast-nav').hidden = !enabled || !['lab', 'forecasts'].includes(state.view);
  byId('ticker').hidden = !state.symbol || independent;
  byId('empty').hidden = enabled;
}

async function request(path, signal) {
  const response = await fetch(path, { cache: 'no-store', signal });
  if (response.status === 401) location.replace('/login');
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

async function requestHistory(path, signal) {
  const payload = await request(`${path}/candles?frame=${state.frame}&limit=400`, signal);
  return { ...payload, receivedAt: performance.now() };
}

async function mutate(path, options) {
  const response = await fetch(path, { cache: 'no-store', ...options,
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) } });
  if (response.status === 401) location.replace('/login');
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
  return payload;
}

async function fetchStudy(controller) {
  const {signal} = controller;
  const params = new URLSearchParams({symbol: state.symbol, view: state.view, hours: studyHours});
  const data = await request(`/api/research?${params}`, signal);
  if (signal.aborted || activeRequest !== controller) return;
  Research.render(data);
  // Monitor fresh forced trades and top-of-book changes without refetching the
  // entire watchlist. The regular overview cycle aborts any obsolete request.
  if (!['liquidations', 'depth'].includes(state.view)) return;
  nextObservation = setTimeout(() => {
    if (signal.aborted || document.hidden || activeRequest !== controller) return;
    fetchStudy(controller).catch(() => {
      if (!signal.aborted) showError('研究数据刷新中断，正在等待下一次重试。');
    });
  }, 3000);
}

async function refresh(enter = false) {
  clearTimeout(nextObservation);
  activeRequest?.abort();
  const controller = new AbortController();
  activeRequest = controller;
  const timer = setTimeout(() => controller.abort(), 12000);
  byId('refresh').disabled = true;
  byId('error').hidden = true;
  try {
    const overview = await request(`/api/overview${state.view === 'system' ? '?coverage=1' : ''}`, controller.signal);
    if (controller.signal.aborted) return;
    state.symbols = overview.symbols;
    state.watchlist = overview.watchlist?.symbols || [];
    state.services = overview.services;
    AlertDesk.notice(overview.latestAlert, overview.generatedAt, state.view);
    const archive = overview.archive;
    const notices = overview.integrity?.warnings || [];
    const banner = byId('ops-notice');
    banner.hidden = !notices.length;
    banner.textContent = notices.join(' · ') + (state.view !== 'system' ? '　查看系统状态 →' : '');
    const issues = Object.values(state.services).some((service) => service.status !== 'healthy')
      || notices.length > 0
      || Boolean(archive?.error || archive?.storage?.warning || archive?.compaction?.error || archive?.compaction?.state === 'blocked');
    document.querySelector('nav a[href="#system"]').classList.toggle('issue', issues && overview.mode !== 'offline');
    const current = state.symbols.find((item) => item.symbol === state.symbol) || state.symbols[0];
    if (state.symbol !== (current?.symbol || '')) setSymbol(current?.symbol || '');
    updateVisibility();
    if (!current || independentPages.includes(state.view)) {
      const healthy = !issues && overview.mode !== 'offline';
      byId('mode').textContent = overview.mode === 'offline' ? '离线浏览' : healthy ? '服务正常' : '服务需检查';
      byId('status').className = `badge ${healthy ? 'up' : ''}`;
      byId('updated').textContent = timeText(overview.generatedAt).slice(-8);
      byId('data-note').textContent = '币安 USDT 永续 · 北京时间 UTC+8 · 每 15 秒刷新';
      byId('empty-title').textContent = '等待首批行情';
      byId('empty-note').textContent = '采集器写入行情或挂载本地快照后，页面会自动更新。';
      if (state.view === 'system') {
        renderSystem(overview);
        const maintenance = await request('/api/maintenance', controller.signal);
        if (controller === activeRequest) Maintenance.render(maintenance);
      }
      if (state.view === 'quality') {
        const quality = await request(QualityDesk.url?.() || '/api/quality', controller.signal);
        if (controller === activeRequest) QualityDesk.render(quality);
      }
      if (state.view === 'alerts') await AlertDesk.open(controller.signal);
      if (quantViews.includes(state.view)) {
        byId('data-note').textContent = '行情研究 · 时间显示 UTC+8 · 研究结果为独立快照，不参与实盘交易';
        if (state.view === 'daily') DailyDesk.open(enter);
        else if (state.view === 'portfolio') PortfolioDesk.open(state.symbol, state.symbols, enter);
        else Studio.open(state.symbol, state.symbols, enter, state.view);
      }
      if (state.view === 'history' && (enter || !byId('history-form'))) HistoryDesk.open(state.symbol);
      if (state.view === 'warehouse') {
        byId('data-note').textContent = '按 UTC 日期查仓 · 明细北京时间 UTC+8 · 索引状态每 15 秒刷新';
        Warehouse.open(state.symbol, state.symbols);
      }
      if (state.view === 'radar') {
        const radar = await request('/api/radar', controller.signal);
        if (!controller.signal.aborted) Monitor.radar(radar);
      }
      return;
    }
    if (feed && current.quote.source !== feed.source) resetCandles();
    renderList();
    renderTicker(current);
    if (state.view === 'lab') return Lab.open(state.symbol, enter);
    if (state.view === 'workstation') return await Workstation.open(state.symbol, state.symbols, controller.signal);
    if (studies.includes(state.view)) {
      return await fetchStudy(controller);
    }
    const path = `/api/symbols/${state.symbol}`;
    const [detail, history, review] = await Promise.all([
      request(path, controller.signal),
      state.view === 'market' ? requestHistory(path, controller.signal) : null,
      state.view === 'forecasts' ? request(`/api/review?symbol=${state.symbol}&unit=${reviewUnit}&days=${reviewDays}&minimum=${reviewMinimum}`, controller.signal) : null
    ]);
    if (controller.signal.aborted) return;
    state.detail = detail;
    renderTicker(detail);
    renderForecasts();
    if (review) Research.review(review);
    if (history) {
      receiveCandles(history);
      renderBook();
    }
  } catch (error) {
    if (controller !== activeRequest || document.hidden) return;
    byId('status').className = 'badge down';
    byId('mode').textContent = '刷新失败';
    if (!feed) candleStatus('error', '读取失败');
    if (!byId('chart-note').hidden) chart.showNote('行情读取失败，请稍后重试');
    byId('empty-title').textContent = '暂时无法读取行情';
    byId('empty-note').textContent = '请检查服务，页面会自动重试。';
    showError(`数据未更新，已显示的记录可能过期。${error.name === 'AbortError' ? '请求超时' : error.message}`);
  } finally {
    clearTimeout(timer);
    if (controller === activeRequest) byId('refresh').disabled = false;
  }
}

function setSymbol(symbol) {
  Research.clear();
  if (state.view === 'workstation' && state.symbol && symbol !== state.symbol) Workstation.close();
  if (state.view === 'lab' && state.symbol && symbol !== state.symbol) Lab.close();
  if (state.view === 'forecasts' && byId('replay').open) Replay.close();
  state.symbol = symbol;
  state.quote = null;
  state.detail = null;
  resetCandles();
  byId('forecast-summary').replaceChildren();
  byId('records').replaceChildren();
  byId('scores').replaceChildren();
  byId('scores-note').textContent = '';
  byId('book').replaceChildren();
}

function choose(event) {
  const button = event.target.closest('[data-symbol]');
  if (!button) return;
  byId('picker').close();
  const item = state.symbols.find((entry) => entry.symbol === button.dataset.symbol);
  if (!item || item.symbol === state.symbol) return;
  setSymbol(item.symbol);
  renderList();
  renderTicker(item);
  refresh();
}

function openPicker() {
  byId('query').value = '';
  renderPicker();
  byId('picker').showModal();
  byId('query').focus();
}

function expand() {
  const expanded = byId('chart-panel').classList.toggle('expanded');
  const button = byId('expand');
  button.title = expanded ? '收起图表' : '展开图表';
  button.setAttribute('aria-label', button.title);
  button.setAttribute('aria-pressed', String(expanded));
  button.replaceChildren(icon(expanded ? 'shrink' : 'expand'));
}

function toggleTheme(light) {
  document.documentElement.classList.toggle('light', light);
  byId('theme').replaceChildren(icon(light ? 'moon' : 'sun'));
  chart.draw();
  if (state.view === 'workstation') Workstation.theme?.();
  if (state.view === 'lab') Lab.theme?.();
}

function wireSwitch(key, callback) {
  const buttons = document.querySelectorAll(`[data-${key}]`);
  buttons.forEach((button) => button.addEventListener('click', () => {
    if (state[key] === button.dataset[key]) return;
    state[key] = button.dataset[key];
    buttons.forEach((item) => item.setAttribute('aria-pressed', String(button === item)));
    callback();
  }));
}

byId('coverage-head').append(...coverageFrames.map((frame) => element('th', frameLabel(frame))));
wireSwitch('side', renderBook);
wireSwitch('usage', renderUsage);
wireSwitch('frame', () => { resetCandles(); refresh(); });
byId('refresh').addEventListener('click', () => refresh(state.view === 'history' || quantViews.includes(state.view)));
byId('hours').addEventListener('click', (event) => {
  const button = event.target.closest('[data-hours]');
  if (!button || Number(button.dataset.hours) === studyHours) return;
  studyHours = Number(button.dataset.hours);
  for (const item of byId('hours').children) item.setAttribute('aria-pressed', String(button === item));
  Research.clear();
  refresh();
});
byId('review').addEventListener('change', (event) => {
  if (event.target.id === 'review-unit') reviewUnit = event.target.value;
  else if (event.target.id === 'review-days') reviewDays = event.target.value;
  else if (event.target.id === 'review-minimum') reviewMinimum = event.target.value;
  else return;
  Research.clear();
  refresh();
});
byId('choose').addEventListener('click', openPicker);
byId('search').addEventListener('click', openPicker);
byId('query').addEventListener('input', renderPicker);
byId('matches').addEventListener('click', choose);
byId('symbols').addEventListener('click', choose);
byId('close').addEventListener('click', () => byId('picker').close());
byId('watch-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const input = byId('watch-symbol');
  const symbol = input.value.trim().toUpperCase().replace('/', '');
  if (!symbol) return;
  const button = event.currentTarget.querySelector('button');
  button.disabled = true;
  try {
    const result = await mutate('/api/watchlist', { method: 'POST', body: JSON.stringify({ symbol }) });
    input.value = '';
    renderWatchConfig(result);
    await refresh();
  } catch (error) {
    showError(`永久关注配置失败：${error.message}`);
  } finally {
    button.disabled = false;
  }
});
byId('watch-config').addEventListener('click', async (event) => {
  const button = event.target.closest('[data-remove-watch]');
  if (!button) return;
  button.disabled = true;
  try {
    const result = await mutate(`/api/watchlist/${button.dataset.removeWatch}`, { method: 'DELETE' });
    renderWatchConfig(result);
    if (state.symbol === button.dataset.removeWatch) setSymbol('');
    await refresh();
  } catch (error) {
    showError(`移除关注失败：${error.message}`);
    button.disabled = false;
  }
});
byId('expand').addEventListener('click', expand);
window.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && byId('chart-panel').classList.contains('expanded')) expand();
  if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && /^Digit[1-4]$/.test(event.code)
      && !document.querySelector('dialog[open]') && !event.target.closest?.('input,textarea,select,[contenteditable]')) {
    event.preventDefault();
    location.hash = quantViews[Number(event.code.slice(-1))-1];
  }
});
byId('theme').addEventListener('click', () => {
  const light = !document.documentElement.classList.contains('light');
  toggleTheme(light);
  try { localStorage.setItem('mdh-theme', light ? 'light' : 'dark'); } catch {}
});
try { toggleTheme(localStorage.getItem('mdh-theme') === 'light'); } catch {}
window.addEventListener('hashchange', navigate);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    activeRequest?.abort();
    resetCandles();
  } else refresh();
});
setInterval(() => { if (!document.hidden && !byId('refresh').disabled) refresh(); }, 15000);
navigate();
