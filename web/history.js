// Read-only historical view. Its requests and playhead are independent of the live feed.
window.HistoryDesk = (() => {
  const day = 86400000;
  const fields = ['source', 'symbol', 'market', 'frame', 'kind', 'start', 'end'];
  const labels = {
    aggTrade: '聚合成交', bookTicker: '最优报价', depth20: '20 档深度', ticker: '24h 行情',
    kline_1m: '1m 推送', kline_multi: '多周期推送', forceOrder: '强平快照', markPrice: '标记价',
    openInterest: '持仓量', openInterestHist: '持仓量统计', fundingRate: '资金费结算',
    topLongShortAccountRatio: '大户账户比', topLongShortPositionRatio: '大户持仓比',
    globalLongShortAccountRatio: '账户多空比', takerlongshortRatio: '主动买卖比',
    market5m: '市场摘要', depth: '盘口摘要', 'spot:depth': '现货盘口摘要'
  };
  const get = (name) => document.getElementById(`history-${name}`);
  const dateText = (ms) => new Date(ms).toISOString().slice(0, 10);
  const eventTime = (ms) => `${timeText(ms, true)}.${String(ms%1000).padStart(3, '0')}`;
  const raw = () => get('source').value === 'events';
  const spot = () => get('market').value === 'spot';
  let active = false, queryRequest, optionRequest, page, chart, candles, volume, bars, position, timer;
  let options = {}, previous = [], tablePage = 0, signature, selectedSymbol, defaultStart;
  let playing = false, autoRequest, fresh, contextBars = [], scanOnly = false, batchNumber = 1;

  function mount() {
    const root = document.getElementById('history');
    root.innerHTML = `
      <article class="panel hist-config">
        <div class="panel-heading"><h1>历史数据</h1><span class="tag">按 UTC 日期查询</span></div>
        <form id="history-form">
          <label>数据源<select id="history-source"><option value="candles">已收盘 K 线</option><option value="events">原始归档</option></select></label>
          <label>交易对<input id="history-symbol" list="history-symbols" autocomplete="off" required maxlength="36" placeholder="BTCUSDT"><datalist id="history-symbols"></datalist></label>
          <label>市场<select id="history-market"><option value="futures">USDT 永续</option><option value="spot">现货</option></select></label>
          <label>周期<select id="history-frame"></select></label>
          <label hidden>事件类型<select id="history-kind"></select></label>
          <label>开始日期<input type="date" id="history-start" required></label>
          <label>结束日期<input type="date" id="history-end" required></label>
          <button id="history-query" class="primary-button" type="submit">查询</button>
        </form>
        <p class="note" id="history-help"></p>
      </article>
      <p id="history-status" role="status" class="placeholder panel" hidden></p>
      <article class="panel hist-replay" id="history-replay" hidden>
        <div class="panel-heading"><h2>行情回放</h2><span class="tag" id="history-scope"></span></div>
        <div id="history-readout"></div>
        <div id="history-chart" role="img" aria-label="历史价格和成交量回放"></div>
        <div class="hist-transport">
          <button type="button" id="history-play" class="primary-button">播放</button>
          <input type="range" id="history-slider" min="1" step="1" aria-label="回放进度">
          <output id="history-position" for="history-slider"></output>
          <select id="history-speed" aria-label="回放速度"><option value="1">1×</option><option value="2">2×</option><option value="5">5×</option><option value="10">10×</option></select>
          <button type="button" id="history-terminal" hidden>在终端查看</button>
          <button type="button" id="history-scan" hidden>跳至下个有数据批次</button>
        </div>
      </article>
      <article class="panel hist-data" id="history-results" hidden>
        <div class="panel-heading"><h2 id="history-title"></h2>
          <div class="hist-buttons"><button id="history-csv" type="button">CSV ↓</button><button id="history-parquet" type="button">Parquet ↓</button></div>
        </div>
        <p class="note" id="history-message"></p>
        <section id="history-coverage" aria-label="整个查询区间的 K 线覆盖" hidden></section>
        <div class="hist-export">
          <label>从本批起<select id="history-limit" aria-label="批量导出上限">${[1,2,4,8].map(n => `<option value="${n}">最多 ${n} 批</option>`).join('')}</select></label>
          <div class="hist-buttons"><button id="history-batch-csv" type="button">批量 CSV ↓</button><button id="history-batch-parquet" type="button">批量 Parquet ↓</button></div>
          <span id="history-bundle" role="status"></span>
          <button type="button" id="history-continue" hidden>前往下一卷</button>
        </div>
        <div class="table-wrap" id="history-table"><table><thead id="history-head"></thead><tbody id="history-body"></tbody></table></div>
        <div class="hist-pager"><div class="hist-buttons"><button id="history-prev" type="button">上一批</button><span id="history-page"></span><button id="history-next" type="button">下一批</button></div>
          <div class="hist-buttons" id="history-lines"><button id="history-back" type="button" aria-label="明细上一页">‹</button><span id="history-count"></span><button id="history-forward" type="button" aria-label="明细下一页">›</button></div>
        </div>
      </article>`;
    get('form').addEventListener('submit', (event) => { event.preventDefault(); load(); });
    get('form').addEventListener('input', (event) => {
      reset();
      if (event.target === get('source') && raw() && get('start').value === defaultStart) {
        // A newly created volume is unlikely to have events six days ago.
        get('start').value = get('end').value;
        choices();
      }
      if (event.target === get('source') || event.target === get('market')) configure();
      if (event.target === get('start')) {
        defaultStart = null;
        choices();
      }
    });
    get('limit').value = '8';
    get('play').onclick = () => playing ? stop() : play();
    get('scan').onclick = () => play(true);
    get('terminal').onclick = () => {
      const at = syncTerminal();
      if (!at) return;
      stop();
      window.Terminal.go(page.symbol, page.frame, at);
    };
    get('slider').oninput = () => { stop(); fresh = false; seek(Number(get('slider').value)); };
    get('prev').onclick = () => load(previous.at(-1), previous.slice(0, -1), page.until, batchNumber-1);
    get('next').onclick = () => load(page.next, trail([page.cursor]), page.until, batchNumber+1);
    get('back').onclick = () => { tablePage--; table(); };
    get('forward').onclick = () => { tablePage++; table(); };
    for (const format of ['csv', 'parquet']) {
      get(format).onclick = () => download(format);
      get('batch-'+format).onclick = () => download(format, true);
    }
    document.addEventListener('visibilitychange', () => { if (document.hidden && active) stop(); });
    new MutationObserver(() => { if (active && chart) draw(); }).observe(document.documentElement, {
      attributes: true, attributeFilter: ['class']
    });
    get('start').value = defaultStart = dateText(Date.now()-6*day);
    get('end').value = dateText(Date.now());
    configure();
    get('frame').value = '15m';
  }

  function configure() {
    for (const key of ['frame', 'end']) {
      get(key).disabled = raw();
      get(key).parentElement.hidden = raw();
    }
    get('kind').parentElement.hidden = !raw();
    const old = get('frame').value;
    const frames = spot() ? ['1m','5m'] : ['1m','5m','15m','30m','1h','2h','4h','6h','12h','1d','1w'];
    get('frame').replaceChildren(...frames.map((key) => new Option(key, key)));
    get('frame').value = frames.includes(old) ? old : '5m';
    kinds();
    get('help').textContent = raw()
      ? '按 UTC 事件日、入库序号升序 · 每批最多 512 条，扫描上限 96 片 / 24 MiB · 播放自动跳过空批，1× 每秒一条'
      : '按 UTC 开盘日查询，含首尾日期 · 最长 366 天，每批 2,048 根 · 支持已移除交易对 · 播放自动续批，1× 每秒一根';
  }

  function kinds() {
    const values = options.kinds?.[get('market').value];
    const current = get('kind').value || 'aggTrade';
    const list = values?.length ? [...values] : Object.keys(labels);
    // A deep link may target a day whose raw partition has no matching rows.
    // Do not silently switch its selector when the catalog arrives after load.
    if (raw() && (page || queryRequest) && !list.includes(current)) list.unshift(current);
    get('kind').replaceChildren(...list.map((key) => new Option(labels[key] ? `${labels[key]} · ${key}` : key, key)));
    if (list.includes(current)) get('kind').value = current;
  }

  async function choices() {
    optionRequest?.abort();
    options = {};
    kinds();
    if (!get('start').value) return;
    const control = optionRequest = new AbortController();
    try {
      const data = await request(`/api/history?source=options&start=${get('start').value}`, control.signal);
      if (control.signal.aborted) return;
      options = data;
      get('symbols').replaceChildren(...data.symbols.map((symbol) => new Option(symbol, symbol)));
      if (!page && !queryRequest) kinds();
    } catch { /* Pair and type can also be entered without a catalog. */ }
  }

  function stop() {
    clearTimeout(timer);
    autoRequest?.abort();
    autoRequest = null;
    playing = scanOnly = false;
    get('play').textContent = page && position && position === page.rows.length && page.next == null ? '重播' : '播放';
    get('scan').disabled = false;
  }

  function reset() {
    queryRequest?.abort();
    queryRequest = page = bars = null;
    stop();
    contextBars = [];
    previous = [];
    get('continue').onclick = null;
    chart?.remove();
    chart = null;
    get('query').disabled = false;
    get('terminal').hidden = true;
    get('replay').hidden = get('results').hidden = get('status').hidden = true;
  }

  function params() {
    const p = new URLSearchParams();
    for (const name of fields) {
      if (!get(name).parentElement.hidden) p.set(name, get(name).value);
    }
    p.set('symbol', p.get('symbol').trim().toUpperCase().replace('/', ''));
    return p;
  }

  function status(message) {
    get('status').textContent = message;
    get('status').hidden = !message;
  }

  async function fetchPage(params, signal) {
    const response = await fetch(`/api/history?${params}`, { signal, cache: 'no-store' });
    if (response.status === 401) location.replace('/login');
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.error || `历史数据暂不可用（${response.status}）`);
    }
    return response;
  }

  const trail = cursors => previous.concat(cursors).slice(-512);

  function accept(data, args, before, number, resume) {
    contextBars = resume && bars && !data.boundaryGaps ? contextBars.concat(bars).slice(-120) : [];
    previous = before;
    batchNumber = number;
    page = data;
    signature = args;
    fresh = !resume;
    status('');
    render(resume);
  }

  async function load(cursor = 0, before = [], until = null, number = 1) {
    reset();
    const request = queryRequest = new AbortController();
    const args = params();
    args.set('cursor', cursor);
    if (until !== null) args.set('until', until);
    get('query').disabled = true;
    status('正在读取历史数据…');
    try {
      const data = await (await fetchPage(args, request.signal)).json();
      if (request.signal.aborted) return;
      accept(data, args, before, number, false);
    } catch (error) {
      if (!request.signal.aborted) status(error.message);
    } finally {
      if (queryRequest === request) {
        queryRequest = null;
        get('query').disabled = false;
      }
    }
  }

  function busy(locked) {
    const count = page.rows.length;
    get('csv').disabled = get('parquet').disabled = locked || !count;
    get('batch-csv').disabled = get('batch-parquet').disabled = locked || (!count && page.next == null);
    get('limit').disabled = get('scan').disabled = get('terminal').disabled = locked;
    get('play').disabled = locked || (count < 2 && page.next == null);
    get('slider').disabled = locked || count < 2;
  }

  function bundleNote() {
    get('continue').hidden = true;
    get('continue').onclick = null;
    get('bundle').textContent = 'ZIP 分卷 · 附快照清单与续传位置 · 上限 24 MiB';
  }

  async function download(format, batch = false) {
    stop();
    const args = new URLSearchParams(signature);
    const request = queryRequest = new AbortController();
    const last = page.rows.at(-1);
    // Single-page downloads are clipped to what was shown. A bundle may
    // include later pages, but never events beyond the initial high watermark.
    args.set('until', batch ? page.until : last.id ?? last.openMs + 1);
    args.set('snapshot', page.snapshot);
    busy(true);
    status('');
    try {
      let preview;
      if (batch) {
        bundleNote();
        get('bundle').textContent = '正在核对批次和续传位置…';
        args.set('batch', get('limit').value);
        preview = await (await fetchPage(args, request.signal)).json();
        if (request.signal.aborted) return;
        args.set('digest', preview.digest);
        get('bundle').textContent = `正在生成 ${preview.pages.length} 批 · ${preview.rows} 条…`;
      }
      args.set('format', format);
      const response = await fetchPage(args, request.signal);
      const blob = await response.blob();
      if (request.signal.aborted) return;
      const link = element('a');
      link.href = URL.createObjectURL(blob);
      const ext = batch ? `-${format}.zip` : `.${format}`;
      link.download = `${page.symbol}-${page.market}-${(page.kind || page.frame).replaceAll(':', '_')}-${page.start}-${page.cursor}${ext}`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
      if (batch) {
        const more = preview.next != null;
        const scope = preview.includesAllRows === false ? ' · 仅含部分记录，清单覆盖统计为整个查询区间' : '';
        get('bundle').textContent = `本卷 ${preview.pages.length} 批 · ${preview.rows} 条 · ${more ? '还有后续' : '已到查询末尾'}${scope}`;
        get('continue').hidden = !more;
        if (more) get('continue').onclick = () => load(preview.next, trail(preview.pages.map(p => p.cursor)),
          preview.until, batchNumber+preview.pages.length);
      }
    } catch (error) {
      if (!request.signal.aborted) {
        if (batch) bundleNote();
        status(error.message);
      }
    } finally {
      if (queryRequest === request) {
        queryRequest = null;
        busy(false);
      }
    }
  }

  function coverage(summary) {
    const root = get('coverage');
    root.hidden = !summary;
    if (!summary) return;
    const fmt = n => n == null ? '—' : n.toLocaleString();
    const counts = element('dl');
    for (const [label, value, alert] of [
      ['全区间 · 实有 / 已收盘格', `${fmt(summary.present)} / ${fmt(summary.closed)}`],
      ['区间空缺 · 首 / 尾', summary.present ? `${fmt(summary.leadingGaps)} / ${fmt(summary.trailingGaps)}`
        : summary.closed ? '整段无记录' : '—'],
      ['已知实采 / 应采', `${fmt(summary.covered)} / ${fmt(summary.expected)}`],
      ['应采缺失', fmt(summary.missing), summary.missing > 0]
    ]) {
      const item = element('div');
      item.append(element('dt', label), element('dd', value, alert ? 'hist-gap' : ''));
      counts.append(item);
    }
    const details = [`无记录 ${fmt(summary.gaps)} 格`, `观测依据不足 ${fmt(summary.unknown)} 格`];
    if (summary.afterCutoff) details.push(`未收盘或在快照之后 ${fmt(summary.afterCutoff)} 格`);
    if (summary.windowsLimited) details.push('关注变动过多，请缩短日期范围');
    root.replaceChildren(counts, element('p', `${details.join(' · ')}。只对已知关注且交易中的完整周期判定缺失；统计跨全部批次。`));
  }

  function render(resume) {
    const count = page.rows.length;
    tablePage = 0;
    get('results').hidden = false;
    busy(false);
    bundleNote();
    get('prev').disabled = !previous.length;
    get('next').disabled = page.next == null;
    get('page').textContent = `第 ${batchNumber} 批`;
    get('title').textContent = raw() ? '归档事件' : '已收盘明细';
    const title = `${page.symbol} · ${spot() ? '现货' : '永续'} · ${page.frame || labels[page.kind] || page.kind}`;
    const note = !count ? (page.next != null ? '本批无匹配记录，请继续查看下一批。' : '本批无匹配记录。')
      : `${count.toLocaleString()} 条 · 单批下载含本批全部记录（毫秒时间戳）${page.gaps ? ` · 本批内部缺 ${page.gaps} 根 K 线` : ''}`;
    const boundary = page.boundaryGaps ? ` · 跨批缺 ${page.boundaryGaps} 根 K 线` : '';
    get('message').textContent = `${title} · 明细为北京时间 · ${note}${boundary}`;
    get('message').classList.toggle('hist-gap', Boolean(page.gaps || page.boundaryGaps));
    coverage(page.coverage);
    get('scope').textContent = `${title} · 第 ${batchNumber} 批${boundary}`;
    get('lines').hidden = get('table').hidden = !count;
    const head = element('tr');
    const headers = raw() ? ['事件时间', '序号', '来源', '接收时间', '原始 JSON']
      : ['开盘时间', '开', '高', '低', '收', '涨跌', '成交量', '成交额 (USDT)', '成交笔数', '主动买入量', '主动买入额 (USDT)'];
    head.append(...headers.map((label) => element('th', label)));
    get('head').replaceChildren(head);
    get('replay').hidden = !count && page.next == null;
    get('chart').hidden = raw();
    get('scan').hidden = !raw() || count > 0 || page.next == null;
    get('scan').disabled = playing;
    get('slider').max = Math.max(1, count);
    position = resume && count ? 1 : count;
    if (!count) {
      get('terminal').hidden = true;
      get('readout').textContent = '本批没有匹配的事件';
      get('position').textContent = '0 / 0';
      get('body').replaceChildren();
      return;
    }
    if (raw()) return seek(position, true);
    bars = page.rows.map((row) => ({ time: row.openMs/1000, open: Number(row.open), high: Number(row.high),
      low: Number(row.low), close: Number(row.close), volume: Number(row.volume) }));
    draw();
  }

  function table() {
    const size = 40;
    const count = position;
    const from = tablePage * size;
    const rows = raw() ? page.rows.slice(from, Math.min(count, from+size))
      : page.rows.slice(Math.max(0, count-from-size), count-from).reverse();
    get('back').disabled = !from;
    get('forward').disabled = from+size >= count;
    get('count').textContent = `${from+1}–${from+rows.length} / ${count}`;
    get('table').scrollTop = 0;
    get('body').replaceChildren(...rows.map((item) => {
      const row = element('tr');
      if (raw()) {
        const expand = element('details');
        const cell = element('td');
        expand.append(element('summary', '展开查看'), element('pre', item.payload));
        if (item.event_key) expand.append(element('pre', `事件键：${item.event_key}`));
        cell.append(expand);
        for (const value of [eventTime(item.event_time), item.id, item.source, eventTime(item.received)]) {
          row.append(element('td', value));
        }
        row.append(cell);
      } else {
        const change = (item.close/item.open-1)*100;
        const fields = [timeText(item.openMs, true), item.open, item.high, item.low, item.close,
          percent(change), item.volume, item.quoteVolume, item.trades, item.takerBuyVolume, item.takerBuyQuoteVolume];
        row.append(...fields.map((value, i) => element('td', value, i === 5 ? side(change) : '')));
      }
      return row;
    }));
  }

  function draw() {
    const lib = window.LightweightCharts;
    if (!lib) return status('缺少图表资源。');
    const node = get('chart');
    const style = getComputedStyle(document.documentElement);
    const color = (key) => style.getPropertyValue(`--${key}`).trim();
    const grid = { color: color('rule') };
    const stamp = (seconds) => timeText(seconds*1000).slice(0, -3);
    const precision = Math.min(16, Math.max(...page.rows.map((row) => (row.close.split('.')[1] || '').length)));
    chart?.remove();
    chart = lib.createChart(node, {
      autoSize: true, layout: { background: { type: lib.ColorType.Solid, color: color('panel') },
        textColor: color('muted'), fontSize: 11, attributionLogo: false },
      grid: { vertLines: grid, horzLines: grid }, handleScroll: { vertTouchDrag: false },
      localization: { timeFormatter: stamp },
      timeScale: { borderVisible: false, timeVisible: true, tickMarkFormatter: (t, type) => type === lib.TickMarkType.Year
        ? timeText(t*1000, true).slice(0, 4) : type <= lib.TickMarkType.DayOfMonth ? stamp(t).slice(0,5) : stamp(t).slice(6) },
      rightPriceScale: { borderVisible: false, scaleMargins: { top: 0.06, bottom: 0.26 } }
    });
    candles = chart.addSeries(lib.CandlestickSeries, { borderVisible: false, upColor: color('up'), downColor: color('down'),
      wickUpColor: color('up'), wickDownColor: color('down'), priceFormat: { type: 'price', precision, minMove: 10**(-precision) } });
    volume = chart.addSeries(lib.HistogramSeries, { priceScaleId: 'volume', priceFormat: {type: 'volume'},
      color: color('blue')+'88', priceLineVisible: false, lastValueVisible: false });
    volume.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0.01 } });
    seek(position, true);
  }

  function syncTerminal() {
    const button = get('terminal');
    if (!button) return;
    // Anchor the jump to the accepted response and the visible playhead, not the editable form.
    const row = page?.rows[position-1];
    const at = row?.closeMs + 1;
    button.hidden = !active || !window.Terminal?.go || page?.source !== 'candles' || page.market !== 'futures'
      || !frames.includes(page.frame) || !Number.isSafeInteger(at) || at < 1e12 || at > Date.now() || at <= row.openMs
      || !state.watchlist?.some(item => item.symbol === page.symbol)
      || !state.symbols.some(item => item.symbol === page.symbol && item.quote.source === 'database');
    if (button.hidden) return;
    button.title = `${page.symbol} · ${page.frame} · 定位到收盘 ${timeText(at, true)} UTC+8`;
    return at;
  }

  function seek(index, reset = false) {
    const advance = !reset && index === position+1;
    position = index;
    const bar = page.rows[index-1];
    get('slider').value = index;
    get('position').textContent = `${index} / ${page.rows.length}`;
    syncTerminal();
    if (raw()) {
      get('readout').replaceChildren(element('time', eventTime(bar.event_time)+' UTC+8'),
        element('b', `#${bar.id}`), element('span', bar.source), element('span', `接收 ${eventTime(bar.received)}`));
      tablePage = fresh ? 0 : Math.floor((index-1)/40);
      table();
      return;
    }
    const shown = bars[index-1];
    const point = (row) => ({ time: row.time, value: row.volume });
    if (advance) {
      candles.update(shown);
      volume.update(point(shown));
    } else {
      const visible = contextBars.concat(bars.slice(0, index));
      candles.setData(visible);
      volume.setData(visible.map(point));
    }
    const windowSize = Math.max(22, Math.min(120, Math.floor(get('chart').clientWidth/9)));
    const last = contextBars.length + index;
    chart.timeScale().setVisibleLogicalRange({from: last-windowSize, to: last+2});
    const change = (bar.close/bar.open-1)*100;
    get('readout').replaceChildren(element('time', timeText(bar.openMs, true)+' UTC+8'), element('b', bar.close, side(change)),
      element('span', percent(change), side(change)), element('span', `成交额 ${compact(bar.quoteVolume)} USDT`));
    tablePage = 0;
    table();
  }

  function schedule() {
    if (!playing) return;
    if (position >= page.rows.length && page.next == null) return stop();
    timer = setTimeout(advance, page.rows.length ? 1000/Number(get('speed').value) : 200);
  }

  async function advance() {
    if (!playing) return;
    if (position < page.rows.length) {
      seek(position+1);
      return schedule();
    }
    const args = new URLSearchParams(signature);
    args.set('cursor', page.next);
    args.set('until', page.until);
    const control = autoRequest = new AbortController();
    try {
      const data = await (await fetchPage(args, control.signal)).json();
      if (control.signal.aborted) return;
      if (data.cursor !== page.next || data.cursor <= page.cursor || data.until !== page.until) {
        throw new Error('回放位置不一致，已暂停，请重新查询。');
      }
      // Keep a bounded chart tail for a seamless boundary. Do not stitch
      // across a missing interval, or show a future bar while switching.
      const found = scanOnly && data.rows.length;
      accept(data, args, trail([page.cursor]), batchNumber+1, !found);
      if (found) return stop();
      schedule();
    } catch (error) {
      if (!control.signal.aborted) {
        stop();
        status(`回放暂停：${error.message}`);
      }
    } finally {
      if (autoRequest === control) autoRequest = null;
    }
  }

  function play(scan = false) {
    if (playing || queryRequest) return;
    playing = true;
    scanOnly = scan;
    status('');
    get('scan').disabled = true;
    get('play').textContent = '暂停';
    const restart = (fresh || page.next == null) && position && position === page.rows.length;
    fresh = false;
    if (restart) seek(1);
    schedule();
  }

  function close() {
    active = false;
    optionRequest?.abort();
    if (get('form')) reset();
  }

  let target;
  function locate(selection) {
    target = selection;
    location.hash = 'history';
  }

  function open(symbol) {
    if (!get('form')) mount();
    active = true;
    if (target) {
      get('symbol').value = target.symbol;
      get('market').value = target.market;
      get('source').value = target.kind ? 'events' : 'candles';
      options = {};
      configure();
      if (target.kind) get('kind').value = target.kind;
      else get('frame').value = target.frame;
      get('start').value = get('end').value = target.day;
      defaultStart = null;
      target = null;
    } else if (selectedSymbol !== symbol || !get('symbol').value) get('symbol').value = symbol || 'BTCUSDT';
    selectedSymbol = symbol;
    choices();
    load();
  }

  return { open, close, locate, syncTerminal };
})();
