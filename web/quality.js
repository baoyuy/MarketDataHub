'use strict';

window.QualityDesk = (() => {
  const id = key => byId(`qc-${key}`);
  const sources = { '1m':'永续 1m K 线', '5m':'永续 5m K 线', spot_1m:'现货 1m K 线', spot_5m:'现货 5m K 线',
    openInterestHist:'历史持仓', takerlongshortRatio:'主动买卖比', globalLongShortAccountRatio:'全市场账户比',
    topLongShortAccountRatio:'大户账户比', topLongShortPositionRatio:'大户持仓比' };
  const venues = { spot:'现货', futures:'永续' };
  const states = { pending:'待处理', daily:'待日包核对', running:'核对中', done:'已完成',
    unavailable:'未能恢复', paused:'已暂停', error:'核对失败', legacy:'旧版待核查' };
  const number = n => price(n, 0);
  const known = row => row.expected > 0 && Number.isFinite(row.missing);
  const venue = row => row.name.startsWith('spot_') ? 'spot' : 'futures';
  let data, dates, busy = false, offset = 0, requestId = 0, failures = [], loading = false;

  function init() {
    // Static template only. All external labels, observations and errors are text nodes.
    byId('quality-center').innerHTML = `
      <div class="desk-controls"><h1>数据质量中心</h1><span class="muted" id="qc-window"></span></div>
      <dl class="panel" id="qc-stats" aria-label="全部币种质量摘要"></dl>
      <p id="qc-message" role="status" hidden></p>
      <div class="qc-panels">
        <article class="panel">
          <div class="panel-heading"><h2>覆盖日历</h2><div class="qc-legend">
            <span class="up">完整</span><span class="neutral">有缺口</span><span class="down">零覆盖</span><span>无依据</span></div></div>
          <div id="qc-filters">
            <select id="qc-symbol" aria-label="筛选币种"></select>
            <select id="qc-market" aria-label="筛选市场"><option value="">全部市场</option><option value="futures">永续</option><option value="spot">现货</option></select>
            <select id="qc-source" aria-label="筛选数据源"></select>
          </div>
          <div id="qc-calendar" role="group" aria-label="近 30 个已结束的 UTC 日期"></div>
          <p class="note">按应有点数加权。横线表示缺少统计依据；带 * 的日期仅部分数据源可测。选择日期查看详情。</p>
        </article>
        <form id="qc-form" class="panel">
          <div class="panel-heading"><h2>币安官方日包核对</h2><span class="tag">1m K 线</span></div>
          <div class="qc-fields">
            <label>交易对<select id="qc-verify-symbol" required></select></label>
            <label>市场<select id="qc-verify-market"><option value="futures">USDT 永续</option><option value="spot">现货</option></select></label>
            <label>归档日期 · UTC<input id="qc-verify-day" type="date" required></label>
            <button class="primary-button" id="qc-verify" type="submit">提交核对</button>
          </div>
          <p class="note">独立选择核对对象。仅补缺失的分钟线，已有数据存在差异时保留原值。昨日文件可能尚未发布。</p>
        </form>
      </div>
      <article class="panel">
        <div class="panel-heading"><h2>每日覆盖 <span class="count" id="qc-total"></span></h2>
          <div class="qc-actions"><select id="qc-day" aria-label="覆盖日期 UTC"></select>
            <button id="qc-audit" title="重算该日所有币种的本地覆盖率">重算当日覆盖</button></div></div>
        <div id="qc-coverage" class="table-wrap"></div>
        <p class="note">只统计有明确采集范围的时间格。重算使用本地记录，不下载交易所数据。日期按 UTC 划分，更新时间为北京时间。</p>
      </article>
      <article class="panel">
        <div class="panel-heading"><h2>成交修补与断线记录</h2>
          <div class="qc-actions"><select id="qc-state" aria-label="筛选修补状态">
            <option value="open">全部未解决</option><option value="unavailable">未能恢复</option>
            <option value="pending">等待接口</option><option value="daily">等待日包</option>
            <option value="paused">暂停关注</option><option value="legacy">旧版待核查</option>
            <option value="done">已完成</option><option value="">全部修补</option>
            <option value="failures">历次失败留档</option><option value="links">连接中断与跳号</option>
          </select><button id="qc-retry-all" disabled>重试本页失败项</button></div></div>
        <div id="qc-trades" class="table-wrap"></div>
        <div class="qc-actions qc-pager"><span class="muted" id="qc-page" role="status"></span>
          <button id="qc-prev">上一页</button><button id="qc-next">下一页</button></div>
        <p class="note">进度按已处理的序号区间计算，不代表已补入的成交笔数。序号跳跃不等于实际丢失，无法重建的观测不填零。</p>
      </article>
      <article class="panel">
        <div class="panel-heading"><h2>采集延迟</h2><span class="tag">最近 5 个分钟格 · 毫秒</span></div>
        <div id="qc-timing" class="table-wrap"></div>
        <p class="note">按市场和来源合并全部币种，显示均值 / 峰值。接收为交易所事件至本机接收（含时钟偏差），处理为接收至开始处理该批，归档为接收至分片写成。缺时间戳、负值或无样本不计入。</p>
      </article>
      <article class="panel">
        <div class="panel-heading"><h2>官方核对记录</h2><span class="muted">最近 64 条 · 北京时间</span></div>
        <div id="qc-jobs" class="table-wrap"></div>
      </article>`;
    for (const key of ['symbol', 'market', 'state']) id(key).onchange = () => { offset = 0; draw(); };
    for (const key of ['source', 'day']) id(key).onchange = draw;
    id('retry-all').onclick = () => { if (failures.length) submit({action:'retry',ids:failures}); };
    id('calendar').onclick = event => {
      const button = event.target.closest('[data-day]');
      if (button) {
        id('day').value = button.dataset.day;
        draw();
      }
    };
    id('form').onsubmit = event => {
      event.preventDefault();
      submit({ action:'verify', symbol:id('verify-symbol').value, market:id('verify-market').value, day:id('verify-day').value });
    };
    id('verify-symbol').onchange = lock;
    id('audit').onclick = () => submit({ action:'audit', day:id('day').value });
  }

  function lock() {
    id('audit').disabled = busy || !id('day').value;
    id('verify').disabled = busy || !data.symbols.includes(id('verify-symbol').value);
    id('retry-all').disabled = busy || !failures.length;
    for (const button of id('trades').querySelectorAll('button')) button.disabled = busy || loading;
  }

  async function submit(payload) {
    if (busy) return;
    busy = true;
    lock();
    const notice = id('message');
    notice.className = 'muted';
    notice.hidden = false;
    notice.textContent = '正在提交…';
    try {
      await mutate('/api/quality', { method:'POST', body:JSON.stringify(payload) });
      notice.className = 'up';
      notice.textContent = payload.action === 'verify' ? `${payload.day} · ${payload.symbol} ${venues[payload.market]} 核对已提交，请查看核对记录。`
        : payload.action === 'audit' ? `${payload.day} 的覆盖重算已提交。`
        : payload.ids ? `已提交 ${payload.ids.length} 段成交重试。` : `成交区段 #${payload.id} 已提交重试。`;
      if (state.view === 'quality') await refresh();
    } catch (error) {
      notice.className = 'down';
      notice.textContent = `提交失败：${error.message}`;
    } finally {
      busy = false;
      lock();
    }
  }

  function options(input, choices) {
    const key = JSON.stringify(choices);
    if (input.dataset.choices === key) return;
    const value = input.value;
    input.replaceChildren(...choices.map(([v, text]) => new Option(text, v)));
    if (choices.some(([v]) => value === v)) input.value = value;
    input.dataset.choices = key;
  }

  function table(key, headings, rows, empty) {
    const root = id(key), top = root.scrollTop, left = root.scrollLeft;
    if (!rows.length) return root.replaceChildren(element('p', empty, 'placeholder'));
    const grid = element('table');
    const header = grid.createTHead().insertRow();
    header.append(...headings.map(text => element('th', text)));
    const body = grid.createTBody();
    for (const fields of rows) {
      const row = body.insertRow();
      fields.forEach((item, index) => {
        const cell = row.insertCell();
        cell.dataset.label = headings[index];
        cell.append(item ?? '—');
      });
    }
    root.replaceChildren(grid);
    root.scrollTop = top;
    root.scrollLeft = left;
  }

  function progress(done, total, label) {
    const group = element('span', null, 'qc-progress');
    if (!(total > 0 && Number.isFinite(done))) return element('span', '无依据', 'muted');
    const meter = element('progress');
    meter.max = total;
    meter.value = done;
    meter.setAttribute('aria-label', label);
    group.append(meter, ratio(meter.value, total));
    group.classList.add(done === total ? 'up' : done === 0 ? 'down' : 'neutral');
    return group;
  }

  function ratio(done, total) {
    if (!done || done === total) return done ? '100%' : '0%';
    // Rounding a single absent point up to 100% would hide the gap.
    const value = 100*done/total;
    return value > 99.99 ? '>99.99%' : value < .01 ? '<0.01%' : `${value.toFixed(2)}%`;
  }

  function calendar(rows) {
    const grouped = new Map(dates.map(day => [day, { expected:0, missing:0, unknown:0 }]));
    for (const row of rows) {
      const entry = grouped.get(row.day);
      if (!entry) continue;
      if (!known(row)) entry.unknown++;
      else {
        entry.expected += row.expected;
        entry.missing += row.missing;
      }
    }
    // Reuse all thirty buttons: leave keyboard focus intact across refreshes.
    const calendar = id('calendar');
    for (const [index, day] of dates.entries()) {
      const { expected, missing, unknown } = grouped.get(day);
      let cell = calendar.children[index];
      if (!cell) {
        cell = element('button');
        cell.append(element('time'), element('strong'));
        calendar.append(cell);
      }
      const score = expected ? ratio(expected-missing, expected)+(unknown ? '*' : '') : '—';
      cell.dataset.day = day;
      cell.setAttribute('aria-pressed', id('day').value === day);
      cell.className = !expected ? 'muted' : !missing ? 'up' : expected === missing ? 'down' : 'neutral';
      cell.firstChild.textContent = day.slice(5).replace('-', '/');
      cell.lastChild.textContent = score;
      cell.title = `${day} UTC · ${expected ? `${score} · 缺 ${number(missing)} / ${number(expected)} 点` : '无依据'}`;
      cell.setAttribute('aria-label', cell.title);
    }
  }

  function status(row) {
    const tone = row.state === 'done' ? 'up' : ['unavailable','error'].includes(row.state) ? 'down' : 'neutral';
    const node = element('span', states[row.state] || row.state, tone);
    if (row.error) node.append(element('small', row.error));
    return node;
  }

  function draw() {
    const symbol = id('symbol').value, market = id('market').value, source = id('source').value;
    const matches = row => (!symbol || row.symbol === symbol) && (!market || (row.market || venue(row)) === market);
    const history = data.days.filter(row => matches(row) && (!source || row.name === source));
    calendar(history);
    const rows = history.filter(row => row.day === id('day').value);
    id('total').textContent = `可测 ${rows.filter(known).length} / ${rows.length}`;
    table('coverage', ['交易对','数据源','应有','实有','缺口','覆盖率','更新时间'], rows.map(r => [
      r.symbol, sources[r.name] || r.name, number(r.expected), number(r.count),
      element('span', number(r.missing), r.missing ? 'neutral' : ''),
      progress(known(r) ? r.expected-r.missing : null, r.expected, '覆盖率'), timeText(r.updated)
    ]), '该日暂无符合筛选的巡检记录');
    const timing = v => v ? `${price(v.mean,1)} / ${number(v.peak)}` : '—';
    table('timing', ['市场','来源','数据流','接收','处理','归档'], (data.delays || []).filter(r => !market || r.market === market)
      .map(r => [venues[r.market] || r.market, r.source, r.kind, timing(r.receive), timing(r.process), timing(r.archive)]), '等待采集样本');
    loadTrades();
    lock();
  }

  async function loadTrades() {
    const key = ++requestId, filter = id('state').value;
    const view = ['failures','links'].includes(filter) ? filter : 'trades';
    const query = new URLSearchParams({view, offset});
    for (const name of ['symbol','market']) if (id(name).value) query.set(name, id(name).value);
    if (filter && view === 'trades') query.set('state', filter);
    failures = [];
    loading = true;
    lock();
    id('prev').disabled = id('next').disabled = id('retry-all').disabled = true;
    id('page').textContent = '加载中…';
    let page;
    try {
      page = await request(`/api/quality?${query}`);
    } catch {
      if (key === requestId) {
        id('page').textContent = '暂时无法读取，请刷新';
        id('trades').replaceChildren();
      }
      return;
    }
    if (key !== requestId) return;
    loading = false;
    const {trades, total, limit} = page;
    if (offset && offset >= total) {
      offset = Math.max(0, Math.floor((total-1)/limit)*limit);
      return loadTrades();
    }
    id('page').textContent = total ? `${offset+1}–${offset+trades.length} / ${number(total)}` : '0 条';
    id('prev').disabled = !offset;
    id('next').disabled = offset+limit >= total;
    id('prev').onclick = () => { offset -= limit; loadTrades(); };
    id('next').onclick = () => { offset += limit; loadTrades(); };
    failures = trades.filter(r => r.state === 'unavailable').map(r => r.id);
    id('retry-all').hidden = view !== 'trades';
    if (view === 'links') {
      table('trades', ['交易对','通道','开始','结束','记录'], trades.map(r =>
        [r.symbol,r.channel,timeText(r.started,true),timeText(r.ended,true),r.reason]), '暂无连接中断记录');
    } else if (view === 'failures') {
      table('trades', ['交易对','市场','当时未核实编号','观测起点','观测终点','当时原因'], trades.map(r =>
        [r.symbol,venues[r.market],`${r.first_id} – ${r.last_id}`,timeText(r.lower_ms,true),timeText(r.upper_ms,true),r.error]), '暂无历史失败记录');
    } else table('trades', ['交易对','市场','成交编号区间','核查进度','状态','更新时间','操作'], trades.map(r => {
      const retry = element('button','重试');
      retry.dataset.retry = r.id;
      retry.onclick = () => submit({action:'retry', id:r.id});
      const done = r.state === 'legacy' || r.next == null ? null : r.next-r.first;
      return [r.symbol, venues[r.market], `${r.first} – ${r.last}`, progress(done, r.last-r.first+1, '核查进度'),
        status(r), timeText(r.updated), r.state === 'unavailable' ? retry : '—'];
    }), '暂无符合筛选的聚合成交跳号记录');
    lock();
  }

  function render(payload) {
    const first = !data;
    if (first) init();
    data = payload;
    const midnight = Date.parse(data.today+'T00:00:00Z');
    dates = Array.from({length:30}, (_, i) => new Date(midnight-(30-i)*86400000).toISOString().slice(0,10));
    id('window').textContent = `${dates[0]} — ${dates.at(-1)} · UTC`;
    const metrics = [['近 30 日已知缺口 · 点','missing','neutral'],['待核查成交 · 段','pending','neutral'],
      ['累计补入成交 · 条','recovered','up'],['未能恢复 · 段','failed','down']];
    id('stats').replaceChildren(...metrics.map(([label, key, tone]) => {
      const group = element('div'), value = data.summary[key];
      group.append(element('dt', label), element('dd', number(value), value ? tone : ''));
      return group;
    }));
    const symbols = new Set([...data.symbols, ...(data.tradeSymbols || []), ...data.days.map(r => r.symbol), ...data.trades.map(r => r.symbol)]);
    if (id('symbol').value) symbols.add(id('symbol').value);
    options(id('symbol'), [['','全部币种'], ...[...symbols].sort().map(s => [s,s])]);
    options(id('source'), [['','全部数据源'], ...Object.entries(sources)]);
    options(id('day'), [...dates].reverse().map(day => [day,day+' UTC']));
    const date = id('verify-day');
    date.min = dates[0];
    date.max = dates.at(-1);
    if (first) date.value = date.max;
    const selected = id('verify-symbol').value;
    const removed = selected && !data.symbols.includes(selected) ? [[selected,`${selected} · 已移除`]] : [];
    options(id('verify-symbol'), data.symbols.length || removed.length
      ? [...data.symbols.map(s => [s,s]), ...removed] : [['','暂无可核对币种']]);
    table('jobs', ['归档日 · UTC','交易对','市场','已核对','补入','差异','状态','更新时间'], data.jobs.map(r => [
      r.day, r.symbol, venues[r.market], number(r.checked), number(r.inserted),
      element('span', number(r.different), r.different ? 'neutral' : ''), status(r), timeText(r.updated)
    ]), '暂无核对任务');
    draw();
  }
  return { render };
})();
