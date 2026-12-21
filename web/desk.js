'use strict';

// One selection owns the quote strip, chart levels, depth, prints and all analytical panels.
window.Terminal = (() => {
  let detail, selected, historicalEnd, pending, timer, latest, active, hours = 4;
  const historical = () => Boolean(selected || historicalEnd);
  const clock = ms => ms ? timeText(ms).slice(0, -3) : '—';
  const amount = value => (value > 0 ? '+' : '') + compact(value);
  const quote = n => price(n, digits(n, detail?.quote?.tickSize));
  const biasColor = bias => ({ '多': 'up', '空': 'down', '中性': 'neutral' })[bias] || '';

  function init() {
    chart.onInspect(inspect);
    byId('desk-resume').onclick = resume;
    byId('desk-compare').onclick = () => Workstation.compare();
    byId('open-indicators').onclick = () => {
      byId('indicator-table').focus({preventScroll:true});
      byId('indicator-table').scrollIntoView({block:'center'});
    };
    byId('desk-range').onclick = event => {
      const button = event.target.closest('[data-span]');
      if (!button) return;
      hours = Number(button.dataset.span);
      for (const b of byId('desk-range').children) b.setAttribute('aria-pressed', String(b === button));
      if (active) MarketPanels.draw(active, hours);
    };
    setInterval(fundingClock, 1000);
  }

  function fundingClock() {
    if (document.hidden || historical() || !state.quote) return;
    const q = state.quote;
    const due = Number(q.nextFundingTime);
    const elapsed = performance.now() - (state.quoteReceived ?? performance.now());
    const left = due - ((state.quoteTime || Date.now()) + elapsed);
    const valid = !state.failed && q.fresh && elapsed < 20000 && left > 0 && left <= 86400000;
    byId('due').textContent = valid ? countdownText(left) : '—';
    byId('due').title = valid ? `预计结算 ${timeText(due, true)} UTC+8` : '未取得有效的下次结算时间';
  }

  function breadth(symbols) {
    const values = symbols.filter(s => s.quote.fresh || s.quote.source === 'snapshot')
      .map(s => valueOf(s.quote.changePct)).filter(n => n != null);
    const up = values.filter(n => n > 0).length, down = values.filter(n => n < 0).length;
    const summary = element('div');
    const kind = symbols[0]?.quote.source === 'snapshot' ? '快照' : '最新';
    summary.append(element('span', `涨 ${up}`, 'up'), element('span', `${kind} · 24h`), element('span', `跌 ${down}`, 'down'));
    byId('breadth').replaceChildren(summary, track([['up', up], ['', values.length-up-down], ['down', down]]));
    byId('breadth').title = `自选 ${symbols.length} · 平 ${values.length-up-down} · 缺失 ${symbols.length-values.length}，不随回看切换`;
  }

  function cursor(at, pinned) {
    byId('market').dataset.cursor = at ? pinned ? 'pinned' : 'hover' : 'latest';
    AIDesk.cursor(at, pinned);
    byId('ticker').classList.toggle('past', Boolean(at));
    byId('latest-quotes').hidden = Boolean(at);
    byId('past-quotes').hidden = !at;
    document.querySelector('#market .forecast-panel').hidden = Boolean(at);
    byId('desk-resume').hidden = !at;
    byId('cursor-help').hidden = Boolean(at);
    byId('cursor-mode').textContent = at ? pinned ? '已锁定' : '回看中' : '最新收盘';
    byId('cursor-time').textContent = at ? `${timeText(at, true).slice(0,-3)} UTC+8` : '—';
  }

  function pastQuotes(row, lens) {
    const at = selected?.at || historicalEnd;
    byId('price').textContent = quote(row?.close);
    const delta = row?.open ? (row.close / row.open - 1) * 100 : null;
    byId('change').className = side(delta);
    byId('change').replaceChildren(percent(delta), element('small', `${frameLabel(state.frame)} 收盘`));
    const d = lens?.day;
    const blocks = [ ['开盘',quote(row?.open)], ['最高',quote(row?.high)], ['最低',quote(row?.low)],
      ['成交额 USDT',compact(row?.quoteVolume)], ['24h 涨跌',percent(d?.changePct),side(d?.changePct)],
      ['24h 振幅',d?.amplitudePct == null ? '—' : `${d.amplitudePct.toFixed(2)}%`],
      ['上次结算费率',percent(lens?.funding.paidPct,4),side(lens?.funding.paidPct)], ['持仓量',compact(lens?.oi.value)] ];
    const ends = [at,at,at,at,d?.end,d?.end,lens?.funding.end,lens?.oi.end];
    byId('past-quotes').replaceChildren(...blocks.map(([name,value,tone],i) => {
      const pair = element('div');
      if (ends[i]) pair.title = `${name} · ${timeText(ends[i], true)} UTC+8`;
      pair.append(element('dt',name),element('dd',value,tone));
      return pair;
    }));
    byId('status').className = 'badge';
    byId('mode').textContent = '历史回看';
    byId('updated').textContent = clock(at);
    byId('updated').title = `收盘截止 ${timeText(at,true)} UTC+8`;
    byId('data-note').textContent = `币安 USDT 永续 · 分析截至 ${timeText(at,true)} UTC+8 · 自选列表独立显示最近报价`;
  }

  function resetPanels(message) {
    active = null;
    byId('lens-status').textContent = message;
    byId('analysis-time').textContent = '';
    byId('terminal-analysis').removeAttribute('data-ready');
    for (const name of ['signals','horizons','evidence','metric-grid','context-grid','indicator-table']) byId(name).replaceChildren();
    chart.levels(null);
  }

  function cancel() {
    clearTimeout(timer);
    timer = null;
    pending?.abort();
    pending = null;
  }

  function close() {
    cancel();
    TradeTape.close();
    detail = selected = historicalEnd = latest = null;
    AIDesk.resetBrief();
    cursor(null);
    byId('analysis-pair').textContent = '';
    resetPanels('正在读取已收盘数据…');
  }

  function go(symbol, frame, at, report) {
    if (!frames.includes(frame) || !state.symbols.some(s => s.symbol === symbol) || !Number.isSafeInteger(at)) return;
    setSymbol(symbol);
    state.frame = frame;
    for (const b of byId('frames').children) b.setAttribute('aria-pressed', String(b.dataset.frame === frame));
    historicalEnd = at;
    cursor(at, true);
    if (report) AIDesk.anchor(report, at);
    pastQuotes(null);
    location.hash = 'market';
  }

  function resume() {
    if (historicalEnd) {
      resetCandles();
      refresh();
    } else chart.resume();
  }

  function inspect(row, pinned, revised) {
    if (!detail || state.view !== 'market' || document.hidden) return;
    if (!row && historicalEnd) return resume();
    const at = row ? row.closeMs+1 : null;
    cursor(at, pinned);
    if (at && selected?.at === at && !revised) {
      selected.row = row;
      pastQuotes(row, active);
      return;
    }
    cancel();
    selected = row ? {at, row} : null;
    if (!row) {
      renderTicker({symbol:state.symbol,quote:state.quote});
      TradeTape.open(detail.symbol, null, detail.quote.source === 'snapshot' ? detail : {symbol:state.symbol,quote:state.quote});
      if (latest && !state.failed && performance.now()-latest.arrival < 15000) display(latest);
      else {
        resetPanels('正在读取最新分析…');
        load(null);
      }
      return;
    }
    pastQuotes(row);
    if (revised) latest = null;
    TradeTape.close();
    resetPanels('正在对齐收盘时点…');
    timer = setTimeout(() => {
      timer = null;
      TradeTape.open(detail.symbol, at, detail);
      load(at);
    }, pinned ? 0 : 145);
  }

  function open(data, history) {
    detail = data;
    byId('analysis-pair').textContent = data.symbol;
    if (history?.cutoff) {
      const last = history.candles.at(-1);
      if (last?.closeMs+1 !== historicalEnd || !chart.pin(last.openMs)) {
        pastQuotes(null);
        resetPanels('未找到该收盘时刻，点击「返回最新」退出回放。');
      }
      return;
    }
    if (historical()) {
      if (selected && !timer) {
        TradeTape.open(data.symbol, selected.at, data);
        if (!pending && !active) load(selected.at);
      }
      return;
    }
    cursor(null);
    TradeTape.open(data.symbol, null, data);
    load(null);
  }

  async function load(at) {
    pending?.abort();
    const job = pending = new AbortController();
    const timeout = setTimeout(() => job.abort(), 9000);
    try {
      const args = new URLSearchParams({symbol:detail.symbol});
      if (at) args.set('at', at);
      const data = await request(`/api/lens?${args}`, job.signal);
      if (pending !== job || data.symbol !== state.symbol || (at && data.at !== at)) return;
      if (!at) latest = {...data, arrival:performance.now()};
      display(data);
    } catch (error) {
      if (pending !== job) return;
      if (!at) latest = null;
      resetPanels(`分析暂不可用 · ${job.signal.aborted ? '请求超时' : error.message}，可点击刷新重试。`);
    } finally {
      clearTimeout(timeout);
      if (pending === job) pending = null;
    }
  }

  function display(data) {
    active = data;
    if (selected) pastQuotes(selected.row, data);
    else byId('cursor-time').textContent = `${clock(data.timeline.points.at(-1).t)} UTC+8`;
    byId('analysis-time').textContent = `${data.historical ? '回看' : data.source === 'snapshot' ? '快照' : '截至'} ${clock(data.at)} · 5m 分组`;
    byId('lens-status').textContent = data.warnings.join(' ');
    renderTrends(data);
    MarketPanels.draw(data, hours);
    byId('terminal-analysis').dataset.ready = String(data.at);
  }

  function renderTrends(data) {
    const current = data.frames.find(f => f.frame === state.frame);
    chart.levels(current);
    const frame = current || data.frames[1];
    const values = [ ['市场阶段',data.stage, {'上升趋势':'up','下降趋势':'down'}[data.stage]],
      ['1h 主动净额',amount(data.spot.perpNet1h),side(data.spot.perpNet1h)],
      ['1h 持仓变化',percent(data.oi.change1h),side(data.oi.change1h)],
      [`${frame.frame} 支撑`,quote(frame.support),'up'], [`${frame.frame} 压力`,quote(frame.resistance),'down'] ];
    byId('signals').replaceChildren(...values.map(([label,value,tone]) => {
      const item = element('div');
      item.append(element('span', label), element('strong', value, value === '—' ? 'muted' : tone));
      return item;
    }));
    byId('horizons').replaceChildren(...data.frames.map(f => {
      const row = element('button');
      row.title = `${frameLabel(f.frame)} 收盘 ${clock(f.end)} · 趋势强度 ${price(f.strength,0)} / 100 · 点击切换周期`;
      row.onclick = () => document.querySelector(`#frames [data-frame="${f.frame}"]`).click();
      row.setAttribute('aria-pressed', String(f === current));
      const bar = element('span', null, 'strength');
      const fill = element('i', null, biasColor(f.bias));
      fill.style.width = `${f.strength || 0}%`;
      bar.append(fill);
      row.append(element('b',frameLabel(f.frame)), element('span',f.bias || '—',biasColor(f.bias)), bar,
        element('span', price(f.rsi14,1), f.rsi14 >= 70 || (f.rsi14 != null && f.rsi14 <= 30) ? 'neutral' : ''));
      return row;
    }));
  }

  return { init, open, close, go, historical, cutoff:() => historicalEnd, fundingClock, breadth };
})();
