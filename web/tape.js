'use strict';

window.TradeTape = (() => {
  let current, largeOnly = false;
  const number = new Intl.NumberFormat('en-US', { maximumSignificantDigits: 6 });
  const amount = n => n >= 1e6 ? compact(n) : number.format(n);
  const clock = t => timeText(t).slice(-8);
  const format = n => price(n, digits(n, current.tick));

  function mount() {
    const heading = element('time', '', 'tape-stamp');
    heading.id = 'tape-stamp';
    byId('book-modes').before(heading);
    const tape = element('section', null, 'panel');
    tape.id = 'tape-panel';
    tape.setAttribute('aria-label', '合约聚合成交');
    tape.innerHTML = `
      <div class="panel-heading">
        <div id="tape-tabs" role="group" aria-label="成交筛选">
          <button type="button" aria-pressed="true">最近成交</button>
          <button type="button" aria-pressed="false" title="单笔合约聚合成交额 ≥ 100,000 USDT">大单 ≥10万</button>
        </div>
        <span id="tape-source"></span>
      </div>
      <div class="tape-grid" id="tape-labels"><span>价格 (USDT)</span><span>金额 (USDT)</span><span>时间</span></div>
      <div id="tape-prints"></div>`;
    byId('terminal-side').append(tape);
    for (const [i, tab] of [...byId('tape-tabs').children].entries()) {
      tab.onclick = () => {
        largeOnly = i === 1;
        for (const other of byId('tape-tabs').children) other.setAttribute('aria-pressed', String(tab === other));
        byId('tape-prints').scrollTop = 0;
        if (current) renderTrades();
      };
    }
  }

  function summary(title, metrics) {
    const box = element('div', null, 'tape-summary');
    box.append(element('strong', title));
    for (const [label, value, tone] of metrics) {
      const item = element('div', label);
      item.append(element('b', value, tone));
      box.append(item);
    }
    return box;
  }

  function emptyBook(minute) {
    const d = minute?.depth;
    if (d) return summary('分钟末盘口摘要 · 非逐档', [
      ['买盘金额 · USDT', compact(d.bids), 'up'], ['卖盘金额 · USDT', compact(d.asks), 'down'],
      ['最大买档 · USDT', compact(d.bidWall), 'up'], ['最大卖档 · USDT', compact(d.askWall), 'down'],
      ['价差', `${price(d.spreadBps, 3)} bp`], ['观测时间', timeText(d.t)]
    ]);
    return element('p', current.message || (current.at ? '该时点缺少盘口快照' : '暂无可用的盘口数据'), 'placeholder');
  }

  function ladder(rows, tone, max, wall) {
    const box = element('div', null, `tape-levels tape-${tone}`);
    const sell = tone === 'down';
    box.setAttribute('aria-label', sell ? '卖盘挂单' : '买盘挂单');
    let total = 0;
    for (const [p, q] of rows) {
      total += q;
      const row = element('div', null, 'level');
      row.style.setProperty('--size', `${100 * total / max}%`);
      row.style.setProperty('--side', `var(--${tone})`);
      row.classList.toggle('tape-wall', p === wall[0]);
      row.title = `${sell ? '卖' : '买'} ${format(p)} × ${q} ≈ ${amount(p*q)} USDT`;
      row.append(element('span', format(p)), element('span', amount(q)), element('span', amount(total)));
      box.append(row);
    }
    return box;
  }

  function renderBook() {
    if (!current) return false;
    const { data, at, snapshot, symbol } = current;
    const book = byId('book'), stamp = byId('tape-stamp'), depth = data?.depth;
    const container = book.closest('.orderbook');
    container.querySelector('.book-columns').hidden = !depth;
    byId('quantity-unit').textContent = `数量 (${symbol.slice(0, -4)})`;
    const t = depth?.t || data?.minute?.depth?.t;
    stamp.textContent = at ? '历史' : snapshot ? '快照' : t ? clock(t) : '—';
    stamp.title = t ? `${timeText(t, true)} UTC+8 · ${snapshot ? '本地快照' : '盘口时间'}` : '';
    if (!depth) {
      book.replaceChildren(emptyBook(data?.minute));
      return true;
    }
    const { asks, bids } = depth;
    const total = rows => rows.reduce((sum, [, q]) => sum + q, 0);
    const n = Math.min(asks.length, bids.length);
    const buy = total(bids.slice(0, n)), sell = total(asks.slice(0, n));
    const ratio = 100 * buy / (buy + sell);
    const peak = rows => rows.reduce((a, b) => a[0]*a[1] >= b[0]*b[1] ? a : b);
    const [bid, ask] = [peak(bids), peak(asks)];
    const max = Math.max(total(bids), total(asks));
    const mid = element('div', null, 'midpoint tape-mid');
    const midpoint = (bids[0][0]+asks[0][0])/2;
    mid.append(element('span', '中间价'), element('b', price(midpoint, Math.min(20, digits(midpoint, current.tick)+1))),
      element('span', `价差 ${format(asks[0][0]-bids[0][0])}`));
    const balance = element('div', null, 'balance');
    balance.title = `前 ${n} 档挂单数量占比，不代表成交方向`;
    balance.append(element('span', `买 ${ratio.toFixed(1)}%`, 'up'), track([['up', ratio], ['down', 100 - ratio]]),
      element('span', `${(100 - ratio).toFixed(1)}% 卖`, 'down'));
    const walls = element('div', null, 'tape-walls');
    walls.title = `当前可见档位中单档最大挂单额（USDT） · 买 ${format(bid[0])} × ${bid[1]} · 卖 ${format(ask[0])} × ${ask[1]}`;
    walls.append(element('span', `${n} 档 · 最大单档`), element('b', `买 ${compact(bid[0]*bid[1])}`, 'up'),
      element('b', `卖 ${compact(ask[0]*ask[1])}`, 'down'));
    const scroll = [...book.querySelectorAll('.tape-levels')].map(s => s.scrollTop);
    book.dataset.side = state.side;
    book.replaceChildren();
    if (state.side !== 'bids') book.append(ladder(asks, 'down', max, ask));
    book.append(mid);
    if (state.side !== 'asks') book.append(ladder(bids, 'up', max, bid));
    book.append(balance, walls);
    book.querySelectorAll('.tape-levels').forEach((s,i) => { s.scrollTop = scroll[i] || 0; });
    return true;
  }

  function renderTrades() {
    const { data, at, snapshot, message } = current;
    const list = byId('tape-prints'), source = byId('tape-source');
    const rows = (largeOnly ? data?.large : data?.trades) || [];
    byId('tape-labels').hidden = !rows.length;
    source.textContent = at ? `历史 ${clock(at)}` : snapshot ? '快照' : largeOnly ? '30m 抽样' : '60s 抽样';
    source.title = '币安 USDT 永续 · 仅热缓存中的聚合成交，非完整逐笔 · 按成交时间排序';
    if (rows.length) {
      list.replaceChildren(...rows.map(r => {
        const side = r.side === 'buy' ? '主动买' : '主动卖';
        const item = element('div', null, 'tape-grid tape-trade');
        item.title = `${timeText(r.t, true)} · ${side} ${r.qty} · #${r.id}`;
        item.setAttribute('aria-label', item.title);
        const label = element('span', format(r.price), r.side === 'buy' ? 'up' : 'down');
        label.prepend(element('i', r.side === 'buy' ? '↑' : '↓'));
        item.append(label, element('span', amount(r.value)), element('time', clock(r.t)));
        return item;
      }));
      return;
    }
    const flow = data?.minute?.flow;
    if (flow) {
      const buy = largeOnly ? flow.largeBuys : flow.buys, sell = largeOnly ? flow.largeSells : flow.sells;
      list.replaceChildren(summary(`${clock(data.minute.t)} 起 1 分钟 · 入仓额 (USDT)`, [
        ['主动买入', compact(buy), 'up'], ['主动卖出', compact(sell), 'down'],
        ['净额', compact(buy-sell), side(buy-sell)],
        [flow.conflicts ? '存在来源冲突' : '聚合统计', '非逐笔明细', flow.conflicts ? 'neutral' : 'muted']
      ]));
      return;
    }
    const empty = element('div', null, 'placeholder');
    empty.append(icon('pulse'), element('span', message || (snapshot ? '离线快照不含逐笔成交'
      : at ? '该时点暂无成交样本' : largeOnly ? '近 30 分钟未观测到大单' : '等待合约成交推送')));
    list.replaceChildren(empty);
  }

  async function refresh(ctx) {
    if (document.hidden || ctx !== current) return;
    const ctrl = new AbortController();
    ctx.request = ctrl;
    const timeout = setTimeout(() => ctrl.abort(), 5500);
    try {
      const params = new URLSearchParams({ symbol: ctx.symbol });
      if (ctx.at) params.set('at', ctx.at);
      const data = await request(`/api/tape?${params}`, ctrl.signal);
      if (current !== ctx) return;
      if (data.symbol !== ctx.symbol || data.at !== ctx.at) throw new Error('盘口时点不匹配');
      // The archive worker regularly empties the queue. Preserve only actually
      // observed rows in this same live window, never across symbols or cursors.
      if (!ctx.at && ctx.data?.trades?.length && data.source === 'database') {
        const seen = new Map(ctx.data.trades.map(row => [row.id, row]));
        for (const r of data.trades) seen.set(r.id, r);
        data.trades = [...seen.values()].filter(r => r.t <= data.now && data.now-r.t < 60000)
          .sort((a,b) => b.t-a.t || b.id.length-a.id.length || b.id.localeCompare(a.id)).slice(0,40);
      }
      ctx.data = data;
      ctx.message = '';
    } catch {
      if (current !== ctx) return;
      ctx.message = '暂时无法读取盘口与成交';
      ctx.data = null;
    } finally {
      clearTimeout(timeout);
      ctx.request = null;
    }
    renderBook();
    renderTrades();
    if (!ctx.at) ctx.timer = setTimeout(() => refresh(ctx), 2500);
  }

  function open(symbol, at = null, detail) {
    if (!byId('tape-panel')) mount();
    const quote = detail?.symbol === symbol ? detail.quote : null;
    const snapshot = quote?.source === 'snapshot';
    if (current && symbol === current.symbol && at === current.at && current.snapshot === snapshot && !snapshot) {
      current.tick = quote?.tickSize || current.tick;
      if (!current.request && current.message) {
        clearTimeout(current.timer);
        refresh(current);
      }
      return;
    }
    close();
    const ctx = current = { symbol, at, snapshot, tick: quote?.tickSize };
    if (!at && detail?.symbol === symbol && detail.depth) {
      ctx.data = { depth: { ...detail.depth, t: snapshot ? quote.updated : null } };
    } else if (!snapshot) ctx.message = '正在读取盘口与成交…';
    renderBook();
    renderTrades();
    if (!snapshot) refresh(ctx);
  }

  function close() {
    if (!current) return;
    current.request?.abort();
    clearTimeout(current.timer);
    current = null;
    byId('book').replaceChildren();
    byId('tape-prints').replaceChildren();
    byId('tape-source').textContent = byId('tape-stamp').textContent = '';
  }

  document.addEventListener('visibilitychange', () => { if (document.hidden) close(); });
  return { open, close, renderBook };
})();
