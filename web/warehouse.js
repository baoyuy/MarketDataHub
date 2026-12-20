'use strict';

// The 15-second overview tick refreshes index health, never a page under review.
window.Warehouse = (() => {
  const id = key => byId('warehouse-'+key);
  const states = { building:'正在建仓', idle:'索引就绪', waiting:'等待处理', error:'部分异常', unavailable:'暂不可用' };
  const dayText = ms => new Date(ms).toISOString().slice(0, 10);
  const count = n => price(n, 0);
  const clock = t => timeText(t) === '—' ? '—' : `${timeText(t)}.${String(t%1000).padStart(3, '0')}`;
  const amount = n => n && Math.abs(n) < .01 ? Number(n.toPrecision(4)).toString() : price(n, 2);
  const share = n => n == null ? '—' : `${price(n*100, 2)}%`;
  let active = false, linked, pending, statusRequest, page, signature, previous = [], number = 1;
  let view = 'minutes', group = 'flow';

  function mount() {
    id('panel').innerHTML = `
      <article class="panel">
        <div class="panel-heading"><h1>研究数据仓库</h1><span id="warehouse-state" class="badge" role="status">读取索引…</span></div>
        <dl id="warehouse-stats" aria-label="全部市场的入仓进度"></dl>
        <p class="note" id="warehouse-progress"></p>
      </article>
      <article class="panel">
        <div class="panel-heading"><div class="switch" aria-label="数据视图">
          <button type="button" id="warehouse-minutes" aria-pressed="true">分钟聚合</button>
          <button type="button" id="warehouse-trades" aria-pressed="false">标准化成交</button>
        </div><button type="button" id="warehouse-raw">查看原始归档 →</button></div>
        <form id="warehouse-form">
          <label>交易对<input id="warehouse-symbol" list="warehouse-symbols" maxlength="37" autocomplete="off" placeholder="BTCUSDT" required>
            <datalist id="warehouse-symbols"></datalist></label>
          <label>市场<select id="warehouse-market"><option value="futures">USDT 永续</option><option value="spot">现货</option></select></label>
          <div class="wh-day"><label for="warehouse-day">日期 · UTC</label><div>
            <button type="button" id="warehouse-prev-day" aria-label="前一天">‹</button>
            <input type="date" id="warehouse-day" required min="2017-01-01">
            <button type="button" id="warehouse-next-day" aria-label="后一天">›</button>
          </div></div>
          <button id="warehouse-query" type="submit" class="primary-button">查询</button>
        </form>
        <p id="warehouse-note" class="note" role="status"></p>
        <div id="warehouse-results" hidden>
          <div id="warehouse-flow"></div>
          <div class="panel-heading"><h2 id="warehouse-title"></h2>
            <div id="warehouse-groups" class="switch" aria-label="分钟指标">
              <button type="button" data-group="flow">成交</button><button type="button" data-group="depth">盘口</button><button type="button" data-group="force">强平</button>
            </div>
          </div>
          <div id="warehouse-table" class="table-wrap" tabindex="0" role="region" aria-labelledby="warehouse-title">
            <table><thead id="warehouse-head"></thead><tbody id="warehouse-body"></tbody></table>
          </div>
          <div class="wh-pages"><div><button type="button" id="warehouse-prev">上一批</button>
            <span id="warehouse-page"></span><button type="button" id="warehouse-next">下一批</button></div>
            <button type="button" id="warehouse-csv" title="核对当前批次并导出全部字段，时间为毫秒时间戳">本批 CSV ↓</button>
          </div>
        </div>
        <details><summary>时间、去重与接收证据</summary>
          <p>成交按实际交易时间 T 的 UTC 日归属；表内时间为北京时间 UTC+8。实时原始归档按事件时间 E 分区，跨日成交也请核对相邻日期。原始记录可在历史数据中单独导出。</p>
          <p>市场、交易对、聚合成交 ID 相同只计一次，取首次入仓值。时间、方向、价格或数量不一致时标记冲突，不覆盖原文。成交表按 ID 升序；大单指单笔聚合成交额至少 10 万 USDT。</p>
          <p>仅合约提供盘口和强平。盘口取分钟末桶的首条快照，买卖墙为各侧前 10 档中最大单档，集中度为双墙之和占双侧总深度的比例。强平来自公开快照，并非全量。</p>
          <p>接收时间用于判断数据当时是否可用；分钟行按指标分别列出末次接收。空值“—”表示无观测依据，不能按零处理。建仓期间、分区异常或有无效记录时，结果可能不全。</p>
        </details>
      </article>`;
    id('day').value = dayText(Date.now());
    id('form').onsubmit = event => { event.preventDefault(); load(); };
    id('form').oninput = () => {
      clear();
      days();
      note('条件已变更，请重新查询。');
    };
    for (const key of ['minutes', 'trades']) id(key).onclick = () => {
      if (view === key) return;
      view = key;
      for (const tab of ['minutes', 'trades']) id(tab).setAttribute('aria-pressed', view === tab);
      clear();
      id('form').requestSubmit();
    };
    for (const [key, step] of [['prev-day', -1], ['next-day', 1]]) id(key).onclick = () => {
      id('day').stepUp(step);
      days();
      clear();
      id('form').requestSubmit();
    };
    for (const button of id('groups').children) button.onclick = () => { group = button.dataset.group; table(); };
    id('raw').onclick = () => {
      const values = filters();
      if (!values) return;
      const source = view === 'minutes' && values.market === 'futures' ? group : 'flow';
      HistoryDesk.locate({...values, kind:{flow:'aggTrade', depth:'depth20', force:'forceOrder'}[source]});
    };
    id('next').onclick = () => load(page.next, previous.concat(signature.get('cursor')).slice(-512), number+1);
    id('prev').onclick = () => load(previous.at(-1), previous.slice(0, -1), number-1);
    id('csv').onclick = download;
  }

  function days() {
    const date = id('day');
    date.max = dayText(Date.now());
    id('prev-day').disabled = !date.value || date.value <= date.min;
    id('next-day').disabled = !date.value || date.value >= date.max;
  }

  function filters() {
    if (!id('form').reportValidity()) return;
    const symbol = id('symbol').value.trim().toUpperCase().replace('/', '');
    if (!/^[A-Z0-9]{1,32}USDT$/.test(symbol)) {
      note('请输入完整 USDT 交易对，例如 BTCUSDT。', true);
      return;
    }
    id('symbol').value = symbol;
    return {symbol, market:id('market').value, day:id('day').value};
  }

  function note(text, warning = false) {
    id('note').textContent = text;
    id('note').classList.toggle('neutral', warning);
  }

  function health(data) {
    const {state, updated, processed, pending, failed, invalid, lastDay, message} = data;
    const ok = state === 'idle' && !failed && !invalid;
    id('state').className = `badge ${ok ? 'up' : ''}`;
    id('state').replaceChildren(element('i', '', 'dot'), states[state] || '状态未知');
    id('stats').replaceChildren(...[
      ['已处理原始行', processed], ['待处理分区组', pending], ['失败分区组', failed, failed > 0], ['无效行', invalid, invalid > 0]
    ].map(([label, value, warn]) => {
      const item = element('div');
      item.append(element('dt', label), element('dd', data.ready ? count(value) : '—', warn ? 'neutral' : ''));
      return item;
    }));
    const progress = ['全市场 · 含重复记录', lastDay && `最近处理 ${lastDay} UTC`, updated && `更新于 ${timeText(updated, true)} UTC+8`, message];
    id('progress').textContent = progress.filter(Boolean).join(' · ');
  }

  async function refreshHealth() {
    if (statusRequest || pending) return;
    const ctrl = statusRequest = new AbortController();
    try {
      const status = await request('/api/warehouse', ctrl.signal);
      if (!ctrl.signal.aborted) health(status);
    } catch {
      if (!ctrl.signal.aborted) health({state:'unavailable', message:'未能刷新索引状态，等待重试。'});
    } finally {
      if (ctrl === statusRequest) statusRequest = null;
    }
  }

  function clear() {
    pending?.abort();
    pending = page = signature = null;
    previous = [];
    id('query').disabled = false;
    id('results').hidden = true;
    id('body').replaceChildren();
  }

  async function load(cursor = null, trail = [], index = 1) {
    clear();
    const values = filters();
    if (!values) return;
    statusRequest?.abort();
    statusRequest = null;
    const ctrl = pending = new AbortController();
    const args = new URLSearchParams({...values, view});
    if (cursor != null) args.set('cursor', cursor);
    id('query').disabled = true;
    note('正在读取日期分区…');
    try {
      const result = await request(`/api/warehouse?${args}`, ctrl.signal);
      if (ctrl.signal.aborted) return;
      health(result.status);
      page = result;
      signature = args;
      previous = trail;
      number = index;
      render();
    } catch (error) {
      if (!ctrl.signal.aborted) {
        note(`读取失败（${error.message}），请检查查询条件或稍后重试。`, true);
        pending = null;
        refreshHealth();
      }
    } finally {
      if (!ctrl.signal.aborted) {
        pending = null;
        id('query').disabled = false;
      }
    }
  }

  async function download() {
    const ctrl = pending = new AbortController();
    id('csv').disabled = true;
    const args = new URLSearchParams(signature);
    args.set('format', 'csv');
    args.set('snapshot', page.snapshot);
    try {
      const response = await fetch(`/api/warehouse?${args}`, {cache:'no-store', signal:ctrl.signal});
      if (response.status === 401) location.replace('/login');
      if (!response.ok) throw new Error((await response.json().catch(() => ({}))).error || `HTTP ${response.status}`);
      const blob = await response.blob();
      if (ctrl.signal.aborted) return;
      const link = element('a');
      link.href = URL.createObjectURL(blob);
      link.download = `${page.symbol}-${page.market}-${page.view}-${page.day}-${signature.get('cursor') || '0'}.csv`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    } catch (error) {
      if (!ctrl.signal.aborted) note(`导出失败：${error.message} 请重新查询。`, true);
    } finally {
      if (ctrl === pending) {
        pending = null;
        id('csv').disabled = false;
      }
    }
  }

  function flow() {
    let buy = 0, sell = 0, trades = 0, conflicts = 0;
    for (const row of page.rows) {
      if (view === 'trades') {
        const value = Number(row.price)*Number(row.quantity);
        if (row.side === 'buy') buy += value;
        else sell += value;
        trades++;
        if (row.conflict) conflicts++;
      } else if (row.trades != null) {
        buy += row.buys;
        sell += row.sells;
        trades += row.trades;
        conflicts += row.conflicts;
      }
    }
    const root = id('flow');
    root.hidden = !trades;
    if (!trades) return;
    const meter = element('progress');
    meter.max = buy+sell;
    meter.value = buy;
    meter.setAttribute('aria-label', `本批主动买入占比 ${share(buy/(buy+sell))}`);
    const ratio = element('div');
    ratio.append(element('span', `主动买入 ${compact(buy)}`, 'up'), element('span', `主动卖出 ${compact(sell)}`, 'down'), meter);
    root.replaceChildren(ratio, element('span', `本批 ${count(trades)} 笔`),
      element('b', `净额 ${amount(buy-sell)} USDT`, side(buy-sell)),
      element('span', `冲突 ${count(conflicts)} 笔`, conflicts ? 'neutral' : ''));
  }

  function table() {
    const trade = view === 'trades';
    const fields = trade ? [
      ['成交时间 T', r => clock(r.t)], ['聚合 ID', r => r.id], ['主动方向', r => r.side === 'buy' ? '买入' : '卖出', r => r.side === 'buy' ? 'up' : 'down'],
      ['价格', r => r.price], ['数量', r => r.quantity], ['取值来源', r => r.source],
      ['来源记录', r => r.sources.join(' · ')], ['冲突', r => r.conflict ? '有冲突' : '未发现', r => r.conflict ? 'neutral' : ''],
      ['接收时间', r => clock(r.received)]
    ] : {
      flow: [
        ['净主动买入', r => amount(r.cvd), r => side(r.cvd)], ['买入额', r => amount(r.buys)], ['卖出额', r => amount(r.sells)],
        ['大单买入额', r => amount(r.largeBuys)], ['大单卖出额', r => amount(r.largeSells)], ['成交笔数', r => count(r.trades)],
        ['冲突笔数', r => count(r.conflicts), r => r.conflicts ? 'neutral' : ''], ['成交末次接收', r => clock(r.tradeReceived)]
      ],
      depth: [
        ['盘口失衡', r => share(r.imbalance), r => side(r.imbalance)], ['买盘 · 10 档', r => amount(r.bids)], ['卖盘 · 10 档', r => amount(r.asks)],
        ['买墙', r => amount(r.bidWall)], ['卖墙', r => amount(r.askWall)], ['集中度', r => share(r.concentration)],
        ['价差 · bp', r => price(r.spreadBps, 4)], ['快照接收', r => clock(r.depthReceived)]
      ],
      force: [
        ['多头被平', r => amount(r.longUsd)], ['空头被平', r => amount(r.shortUsd)], ['公开快照数', r => count(r.snapshots)],
        ['强平末次接收', r => clock(r.forceReceived)]
      ]
    }[group];
    if (!trade) fields.unshift(['分钟起点', r => timeText(r.t).slice(0, 11)]);
    for (const button of id('groups').children) button.setAttribute('aria-pressed', button.dataset.group === group);
    const head = element('tr');
    head.append(...fields.map(([label]) => element('th', label)));
    id('head').replaceChildren(head);
    id('body').replaceChildren(...page.rows.map(row => {
      const tr = element('tr');
      tr.append(...fields.map(([,text, tone]) => element('td', text(row), tone?.(row))));
      return tr;
    }));
    id('table').scrollTo(0, 0);
  }

  function render() {
    const size = page.rows.length;
    const market = page.market === 'spot' ? '现货' : '永续';
    const label = `${page.symbol} · ${market} · ${page.day} UTC`;
    note(`${label} · ${size ? '北京时间 UTC+8 · 金额为 USDT · — 表示无观测 · 统计及导出仅限本批。' : '本批暂无记录，请核对建仓进度与日期。'}`);
    id('results').hidden = !size && !previous.length && page.next == null;
    id('title').textContent = view === 'trades' ? '去重成交' : '分钟明细';
    if (page.market === 'spot') group = 'flow';
    id('groups').hidden = view === 'trades' || page.market === 'spot';
    id('page').textContent = `第 ${number} 批 · ${count(size)} 条`;
    id('prev').disabled = !previous.length;
    id('next').disabled = page.next == null;
    id('csv').disabled = !size || !page.snapshot;
    flow();
    table();
  }

  function open(symbol, symbols = []) {
    if (!id('form')) mount();
    const choices = symbols.map(item => item.symbol);
    if (id('symbols').dataset.key !== choices.join(',')) {
      id('symbols').dataset.key = choices.join(',');
      id('symbols').replaceChildren(...choices.map(value => new Option(value, value)));
    }
    days();
    if (active) return refreshHealth();
    active = true;
    if (linked !== symbol || !id('symbol').value) id('symbol').value = symbol || 'BTCUSDT';
    linked = symbol;
    return load();
  }

  function close() {
    active = false;
    statusRequest?.abort();
    statusRequest = null;
    if (id('form')) clear();
  }

  return {open, close};
})();
