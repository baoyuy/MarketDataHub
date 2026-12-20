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
        </div>
      </article>
      <article class="panel hist-data" id="history-results" hidden>
        <div class="panel-heading"><h2 id="history-title"></h2>
          <div class="hist-buttons"><button id="history-csv" type="button">CSV ↓</button><button id="history-parquet" type="button">Parquet ↓</button></div>
        </div>
        <p class="note" id="history-message"></p>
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
    get('play').onclick = () => timer ? stop() : play();
    get('slider').oninput = () => { stop(); seek(Number(get('slider').value)); };
    get('speed').onchange = () => { if (timer) { stop(); play(); } };
    get('prev').onclick = () => load(previous.at(-1), previous.slice(0, -1), page.until);
    get('next').onclick = () => load(page.next, [...previous, page.cursor], page.until);
    get('back').onclick = () => { tablePage--; table(); };
    get('forward').onclick = () => { tablePage++; table(); };
    for (const format of ['csv', 'parquet']) get(format).onclick = () => download(format);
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
      ? '按 UTC 事件日读取已归档分片 · 按入库序号升序 · 每批最多 512 条，扫描上限 96 片 / 24 MiB · 可继续翻批'
      : '按 UTC 开盘日查询，含首尾日期 · 最长 366 天，每批 2,048 根 · 可输入已移除的交易对 · 回放 1× 为每秒一根';
  }

  function kinds() {
    const values = options.kinds?.[get('market').value];
    const current = get('kind').value || 'aggTrade';
    const list = values?.length ? values : Object.keys(labels);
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
    clearInterval(timer);
    timer = null;
    get('play').textContent = position === bars?.length ? '重播' : '播放';
  }

  function reset() {
    queryRequest?.abort();
    queryRequest = page = bars = null;
    stop();
    chart?.remove();
    chart = null;
    get('query').disabled = false;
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

  async function load(cursor = 0, before = [], until = null) {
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
      previous = before;
      page = data;
      signature = args;
      // Keep the displayed upper bound even if compaction combines small files
      // and more events fit in a read budget by the time the user exports.
      const last = page.rows.at(-1);
      signature.set('until', last ? last.id ?? last.openMs + 1 : page.until);
      signature.set('snapshot', page.snapshot);
      status('');
      render();
    } catch (error) {
      if (!request.signal.aborted) status(error.message);
    } finally {
      if (queryRequest === request) {
        queryRequest = null;
        get('query').disabled = false;
      }
    }
  }

  async function download(format) {
    const args = new URLSearchParams(signature);
    const request = queryRequest = new AbortController();
    args.set('format', format);
    get('csv').disabled = get('parquet').disabled = true;
    status('');
    try {
      const response = await fetchPage(args, request.signal);
      const blob = await response.blob();
      if (request.signal.aborted) return;
      const link = element('a');
      link.href = URL.createObjectURL(blob);
      link.download = `${page.symbol}-${page.market}-${(page.kind || page.frame).replace(':', '_')}-${page.start}-${page.cursor}.${format}`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    } catch (error) {
      if (!request.signal.aborted) status(error.message);
    } finally {
      if (queryRequest === request) {
        queryRequest = null;
        get('csv').disabled = get('parquet').disabled = false;
      }
    }
  }

  function render() {
    const count = page.rows.length;
    tablePage = 0;
    get('results').hidden = false;
    get('csv').disabled = get('parquet').disabled = !count;
    get('prev').disabled = !previous.length;
    get('next').disabled = page.next == null;
    get('page').textContent = `第 ${previous.length+1} 批`;
    get('title').textContent = raw() ? '归档事件' : '已收盘明细';
    const title = `${page.symbol} · ${spot() ? '现货' : '永续'} · ${page.frame || labels[page.kind] || page.kind}`;
    get('scope').textContent = title;
    const note = !count ? (page.next != null ? '本批无匹配记录，请继续查看下一批。' : '本批无匹配记录。')
      : `${count.toLocaleString()} 条 · 导出本批全部记录（毫秒时间戳）${page.gaps ? ` · 本批内部缺 ${page.gaps} 根 K 线` : ''}`;
    get('message').textContent = `${title} · 明细为北京时间 · ${note}`;
    get('lines').hidden = get('table').hidden = !count;
    const head = element('tr');
    const headers = raw() ? ['事件时间', '序号', '来源', '接收时间', '原始 JSON']
      : ['开盘时间', '开', '高', '低', '收', '涨跌', '成交量', '成交额 (USDT)', '成交笔数', '主动买入量', '主动买入额 (USDT)'];
    head.append(...headers.map((label) => element('th', label)));
    get('head').replaceChildren(head);
    if (!count) return;
    if (raw()) return table();
    bars = page.rows.map((row) => ({ time: row.openMs/1000, open: Number(row.open), high: Number(row.high),
      low: Number(row.low), close: Number(row.close), volume: Number(row.volume) }));
    position = bars.length;
    get('replay').hidden = false;
    get('slider').max = bars.length;
    get('play').disabled = get('slider').disabled = bars.length === 1;
    draw();
  }

  function table() {
    const size = 40;
    const count = raw() ? page.rows.length : position;
    const from = tablePage * size;
    const rows = raw() ? page.rows.slice(from, from+size)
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

  function seek(index, reset = false) {
    const advance = !reset && index === position+1;
    position = index;
    const bar = page.rows[index-1];
    const shown = bars[index-1];
    const point = (row) => ({ time: row.time, value: row.volume });
    if (advance) {
      candles.update(shown);
      volume.update(point(shown));
    } else {
      const visible = bars.slice(0, index);
      candles.setData(visible);
      volume.setData(visible.map(point));
    }
    const windowSize = Math.max(22, Math.min(120, Math.floor(get('chart').clientWidth/9)));
    chart.timeScale().setVisibleLogicalRange({from: index-windowSize, to: index+2});
    get('slider').value = index;
    get('position').textContent = `${index} / ${bars.length}`;
    const change = (bar.close/bar.open-1)*100;
    get('readout').replaceChildren(element('time', timeText(bar.openMs, true)+' UTC+8'), element('b', bar.close, side(change)),
      element('span', percent(change), side(change)), element('span', `成交额 ${compact(bar.quoteVolume)} USDT`));
    tablePage = 0;
    table();
    if (!timer || index === bars.length) stop();
  }

  function play() {
    if (position === bars.length) seek(1);
    get('play').textContent = '暂停';
    timer = setInterval(() => seek(position+1), 1000/Number(get('speed').value));
  }

  function close() {
    active = false;
    optionRequest?.abort();
    if (get('form')) reset();
  }

  function open(symbol) {
    if (!get('form')) mount();
    active = true;
    if (selectedSymbol !== symbol || !get('symbol').value) get('symbol').value = symbol || 'BTCUSDT';
    selectedSymbol = symbol;
    choices();
    load();
  }

  return { open, close };
})();
