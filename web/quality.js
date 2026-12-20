'use strict';

window.QualityDesk = (() => {
  const id = key => byId(`qc-${key}`);
  const frames = ['1m','5m','15m','30m','1h','2h','4h','6h','12h','1d','1w'];
  const sources = { ...Object.fromEntries(frames.map(f => [f, `永续 ${f} K 线`])),
    spot_1m:'现货 1m K 线', spot_5m:'现货 5m K 线',
    openInterestHist:'历史持仓', takerlongshortRatio:'主动买卖比', globalLongShortAccountRatio:'全市场账户比',
    topLongShortAccountRatio:'大户账户比', topLongShortPositionRatio:'大户持仓比' };
  const venues = { spot:'现货', futures:'永续' };
  const states = { pending:'待处理', daily:'待日包核对', running:'核对中', done:'已完成',
    unavailable:'未能恢复', paused:'已暂停', error:'核对失败', legacy:'旧版待核查' };
  const number = n => price(n, 0);
  const known = row => row.expected > 0 && Number.isFinite(row.missing);
  const venue = row => row.name.startsWith('spot_') ? 'spot' : 'futures';
  const shift = (day,n) => new Date(Date.parse(day+'T00:00:00Z') + n*86400000).toISOString().slice(0,10);
  const url = () => end ? `/api/quality?end=${end}` : '/api/quality';
  const barLabels = ['开盘时间','开盘价','最高价','最低价','收盘价','成交量','收盘时间','成交额','成交笔数','主动买入量','主动买入额'];
  let data, dates, busy = false, offset = 0, requestId = 0, failures = [], loading = false;
  let end = '', period = 'day', jobOffset = 0, reportRequest, jobRequest, detailRequest;

  function init() {
    // Static template only. All external labels, observations and errors are text nodes.
    byId('quality-center').innerHTML = `
      <div class="desk-controls"><h1>数据质量中心</h1>
        <div class="qc-actions" id="qc-navigation">
          <label>截止日 · UTC <input type="date" id="qc-end" required></label>
          <div class="qc-actions"><button id="qc-earlier">前 30 日</button><button id="qc-later">后 30 日</button>
          <button id="qc-latest">回到最新</button></div>
        </div>
      </div>
      <dl class="panel" id="qc-stats" aria-label="全部币种质量摘要"></dl>
      <section id="qc-diagnostics" hidden></section>
      <p id="qc-message" role="status" hidden></p>
      <div class="qc-panels">
        <article class="panel">
          <div class="panel-heading"><h2>覆盖日历 <span class="muted" id="qc-window"></span></h2><div class="qc-legend">
            <span class="up">完整</span><span class="neutral">有缺口</span><span class="down">零覆盖</span><span>无依据</span></div></div>
          <div id="qc-filters">
            <select id="qc-symbol" aria-label="筛选币种"></select>
            <select id="qc-market" aria-label="筛选市场"><option value="">全部市场</option><option value="futures">永续</option><option value="spot">现货</option></select>
            <select id="qc-source" aria-label="筛选数据源"></select>
          </div>
          <div id="qc-calendar" role="group" aria-label="已结束的 UTC 日期"></div>
          <p class="note">按应有点数加权。横线表示缺少统计依据；带 * 的日期仅部分数据源可测。选择日期查看详情。</p>
        </article>
        <form id="qc-form" class="panel">
          <div class="panel-heading"><h2>币安官方日包核对</h2>
            <button id="qc-auto" type="button" aria-label="每日自动核对 1m K 线" aria-pressed="false"></button></div>
          <div class="qc-fields">
            <label>交易对<select id="qc-verify-symbol" required></select></label>
            <label>市场<select id="qc-verify-market"><option value="futures">USDT 永续</option><option value="spot">现货</option></select></label>
            <label>归档日期 · UTC<input id="qc-verify-day" type="date" required></label>
            <button class="primary-button" id="qc-verify" type="submit">提交核对</button>
          </div>
          <p class="note">自动核对关注币种的 1m K 线，文件延迟时稍后重试。可单独提交历史日期；仅补缺失的分钟线，已有数据保留原值。</p>
        </form>
      </div>
      <section id="qc-gaps"></section>
      <article class="panel">
        <div class="panel-heading"><h2>每日覆盖 <span class="count" id="qc-total"></span></h2>
          <div class="qc-actions"><select id="qc-day" aria-label="覆盖日期 UTC"></select>
            <button id="qc-audit" title="重算该日所有币种的本地覆盖率">重算当日覆盖</button></div></div>
        <div id="qc-coverage" class="table-wrap"></div>
        <p class="note">按 UTC 开盘日统计完整周期，周线从周一开始，收盘后再计入。更新时间为北京时间。重算仅使用本地记录；「核对」会预填分钟线核对表单，需手动提交。</p>
      </article>
      <article class="panel">
        <div class="panel-heading"><h2>币种质量报告</h2><div class="switch" id="qc-period" role="group" aria-label="报告周期">
          <button data-period="day">日报</button><button data-period="week">周报</button><button data-period="month">月报</button></div></div>
        <div id="qc-range" class="muted" role="status"></div>
        <div id="qc-report" class="table-wrap"></div>
        <p class="note">按所选日期的自然日、周或月统计，仅汇总已计算的已结束日期。沿用币种及市场筛选；包含全部来源，缺少统计依据的时间格不计入覆盖率。</p>
      </article>
      <article class="panel" id="qc-official">
        <div class="panel-heading"><h2>官方核对记录</h2><select id="qc-job-mode" aria-label="核对记录范围">
          <option value="recent">最近 64 条</option><option value="day">所选日期</option></select></div>
        <div id="qc-jobs" class="table-wrap"></div>
        <div class="qc-actions qc-pager" id="qc-job-pager" hidden><span id="qc-job-page" class="muted" role="status"></span>
          <button id="qc-job-prev">上一页</button><button id="qc-job-next">下一页</button></div>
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
      <dialog id="qc-detail" aria-labelledby="qc-title">
        <div class="panel-heading"><h2 id="qc-title"></h2><div class="qc-actions">
          <button id="qc-detail-history">当日回放</button><button id="qc-detail-close">关闭</button></div></div>
        <p class="note" id="qc-description"></p>
        <div id="qc-evidence" class="table-wrap"></div>
        <div class="qc-actions qc-pager"><span class="muted" id="qc-detail-page" role="status"></span>
          <button id="qc-detail-prev">上一页</button><button id="qc-detail-next">下一页</button></div>
      </dialog>`;
    for (const key of ['symbol', 'market']) id(key).onchange = () => { offset = 0; draw(); };
    id('state').onchange = () => { offset = 0; loadTrades(); };
    id('source').onchange = coverage;
    id('day').onchange = selectDay;
    id('end').onchange = () => { if (id('end').checkValidity()) chooseEnd(id('end').value); };
    id('earlier').onclick = () => chooseEnd(shift(dates[0],-1));
    id('later').onclick = () => chooseEnd(shift(dates.at(-1),30));
    id('latest').onclick = () => chooseEnd('');
    id('auto').onclick = () => submit({action:'auto',enabled:!data.auto});
    for (const button of id('period').children) button.onclick = () => { period = button.dataset.period; report(); };
    id('job-mode').onchange = () => { jobOffset = 0; jobs(); };
    id('detail-close').onclick = () => id('detail').close();
    id('detail').onclose = () => { if (!id('detail').open) detailRequest?.abort(); };
    window.addEventListener('hashchange', () => {
      if (location.hash === '#quality') return;
      id('detail').close();
      reportRequest?.abort();
      jobRequest?.abort();
    });
    id('retry-all').onclick = () => { if (failures.length) submit({action:'retry',ids:failures}); };
    id('calendar').onclick = event => {
      const button = event.target.closest('[data-day]');
      if (button && !button.disabled) {
        id('day').value = button.dataset.day;
        selectDay();
      }
    };
    id('form').onsubmit = event => {
      event.preventDefault();
      submit({ action:'verify', symbol:id('verify-symbol').value, market:id('verify-market').value, day:id('verify-day').value });
    };
    id('verify-symbol').onchange = lock;
    id('audit').onclick = () => submit({ action:'audit', day:id('day').value });
  }

  function chooseEnd(value) {
    end = value >= shift(data.today,-1) ? '' : value;
    refresh();
  }

  function selectDay() {
    if (id('job-mode').dataset.day !== id('day').value) {
      id('job-mode').dataset.day = id('day').value;
      jobOffset = 0;
    }
    coverage();
    report();
    jobs();
  }

  function lock() {
    id('audit').disabled = busy || !id('day').value;
    id('auto').disabled = busy || typeof data.auto !== 'boolean';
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
        : payload.action === 'auto' ? `每日自动核对已${payload.enabled ? '开启' : '关闭'}。`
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
      cell.disabled = day < id('end').min;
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

  function action(label, type, value, click) {
    const button = element('button',label,'qc-inline');
    button.type = 'button';
    button.dataset[type] = value;
    button.onclick = click;
    return button;
  }

  function trace(row) {
    const frame = row.name.replace(/^spot_/, '');
    if (!frames.includes(frame)) return '—';
    const target = {symbol:row.symbol,market:venue(row),frame,day:row.day};
    const group = element('div',null,'qc-links');
    group.append(action('修订','revisions',frame,() => evidence(target)));
    if (typeof HistoryDesk.locate === 'function') {
      group.append(action('回放','history',frame,() => HistoryDesk.locate(target)));
    }
    if (frame === '1m' && data.symbols.includes(row.symbol)) {
      group.append(action('核对','prepare',row.symbol,() => {
        id('verify-day').value = row.day;
        id('verify-market').value = target.market;
        id('verify-symbol').value = row.symbol;
        lock();
        id('form').scrollIntoView({block:'center'});
        id('verify').focus({preventScroll:true});
      }));
    }
    return group;
  }

  function coverage() {
    const symbol = id('symbol').value, market = id('market').value, source = id('source').value;
    const matches = row => (!symbol || row.symbol === symbol) && (!market || (row.market || venue(row)) === market);
    const history = data.days.filter(row => matches(row) && (!source || row.name === source));
    calendar(history);
    const rows = history.filter(row => row.day === id('day').value);
    id('total').textContent = `可测 ${rows.filter(known).length} / ${rows.length}`;
    table('coverage', ['交易对','数据源','应有','实有','缺口','覆盖率','更新时间','追溯'], rows.map(r => [
      r.symbol, sources[r.name] || r.name, number(r.expected), number(r.count),
      element('span', number(r.missing), r.missing ? 'neutral' : ''),
      progress(known(r) ? r.expected-r.missing : null, r.expected, '覆盖率'), timeText(r.updated), trace(r)
    ]), '该日暂无符合筛选的巡检记录');
  }

  async function report() {
    reportRequest?.abort();
    const ctrl = reportRequest = new AbortController();
    for (const b of id('period').children) b.setAttribute('aria-pressed', b.dataset.period === period);
    const query = new URLSearchParams({view:'report',day:id('day').value,period});
    for (const name of ['symbol','market']) if (id(name).value) query.set(name, id(name).value);
    if (id('report').dataset.selection !== String(query)) {
      id('report').dataset.selection = query;
      id('report').replaceChildren();
      id('report').scrollTop = 0;
      id('range').textContent = '正在汇总…';
    }
    try {
      const result = await request(`/api/quality?${query}`,ctrl.signal);
      if (ctrl.signal.aborted) return;
      id('range').textContent = `${result.start} — ${result.end} UTC · 已计算 ${result.computed} / ${result.days} 天`;
      table('report',['交易对','市场','已知应有','已知实有','缺口','覆盖率','无依据 · 来源日'],result.rows.map(r => [
        r.symbol, venues[r.market], number(r.expected),number(r.count),
        element('span',number(r.missing),r.missing ? 'neutral' : ''),progress(r.count,r.expected,'已知覆盖率'),number(r.unknown)
      ]),'所选区间暂无已计算的报告，可在每日覆盖中提交重算');
    } catch {
      if (ctrl.signal.aborted) return;
      id('range').textContent = '报告暂不可用，请刷新';
      id('report').replaceChildren();
    }
  }

  function jobRows(rows) {
    table('jobs', ['归档日 · UTC','交易对','市场','触发','已核对','补入','差异','状态','更新 · 北京时间'], rows.map(r => [
      r.day, r.symbol, `${venues[r.market]} ${r.frame || '1m'}`, r.mode === 'auto' ? '自动' : '手动',
      number(r.checked), number(r.inserted), r.different ? action(`差异 ${number(r.different)}`,'diff',r.id,
        () => evidence({symbol:r.symbol,market:r.market,day:r.day,frame:r.frame || '1m'},r.id)) : number(r.different),
      status(r), timeText(r.updated,true)
    ]), '暂无核对任务');
  }

  function pager(key, position, {total,limit,rows}, go) {
    id(key+'-page').textContent = total ? `${number(position+1)}–${number(position+rows.length)} / ${number(total)}` : '0 条';
    id(key+'-prev').disabled = !position;
    id(key+'-next').disabled = position+limit >= total;
    id(key+'-prev').onclick = () => go(Math.max(0,position-limit));
    id(key+'-next').onclick = () => go(position+limit);
  }

  async function jobs() {
    jobRequest?.abort();
    const day = id('day').value;
    id('job-mode').options[1].text = `${day} UTC`;
    id('job-pager').hidden = id('job-mode').value !== 'day';
    if (id('job-pager').hidden) {
      id('jobs').dataset.selection = '';
      return jobRows(data.jobs);
    }
    const ctrl = jobRequest = new AbortController();
    const query = new URLSearchParams({view:'jobs',day,offset:jobOffset});
    id('job-prev').disabled = id('job-next').disabled = true;
    if (id('jobs').dataset.selection !== String(query)) {
      id('jobs').dataset.selection = query;
      id('job-page').textContent = '加载中…';
      id('jobs').replaceChildren();
    }
    try {
      const page = await request(`/api/quality?${query}`,ctrl.signal);
      if (ctrl.signal.aborted) return;
      jobRows(page.rows);
      pager('job',jobOffset,page,n => { jobOffset = n; jobs(); });
    } catch {
      if (ctrl.signal.aborted) return;
      id('job-page').textContent = '核对记录暂不可用，请刷新';
      id('jobs').replaceChildren();
    }
  }

  function field(bar, index) {
    const value = bar?.[index];
    if (value == null) return '—';
    return index === 0 || index === 6 ? `${timeText(value,true)} (${value})` : String(value);
  }

  function comparisons(rows) {
    const differences = rows.flatMap(r => (r.fields.length ? r.fields : [null]).map(i => [
      timeText(r.opened,true), i == null ? '格式异常' : barLabels[i] || `字段 ${i}`,
      element('span',field(r.local,i),'neutral'),field(r.official,i)
    ]));
    table('evidence',['开盘时间','差异字段','核对时本地值','官方值'],differences,'该任务未保留差异明细，请重新核对');
  }

  function revisions(rows) {
    const labels = {legacy:'旧版',websocket:'实时推送',rest:'REST','rest-repair':'历史修补',daily:'官方日包'};
    table('evidence',['开盘时间','版本','来源','接收时间','开 / 收','高 / 低','成交量','成交额','成交笔数','主动买入量','主动买入额'],
      rows.map(r => [timeText(r.opened,true), `#${r.revision}`, labels[r.source] || r.source, timeText(r.received,true),
        `${field(r.bar,1)} / ${field(r.bar,4)}`, `${field(r.bar,2)} / ${field(r.bar,3)}`,
        ...[5,7,8,9,10].map(i => field(r.bar,i))]), '未找到当日修订记录，可在回放中查看已收盘的 K 线');
  }

  async function evidence(target, job, position=0) {
    detailRequest?.abort();
    const ctrl = detailRequest = new AbortController();
    const query = new URLSearchParams(job ? {view:'diff',id:job,offset:position} : {view:'revisions',...target,offset:position});
    id('title').textContent = job ? `官方差异 · #${job}` : 'K 线修订记录';
    id('description').textContent = `${target.symbol} · ${venues[target.market]} ${target.frame} · ${target.day} UTC · 明细为北京时间。`
      + (job ? '按 K 线分页，一根可有多个差异字段，未覆盖原值。' : '仅显示发生过修订的 K 线及其各个版本，旧版可能缺少接收时间。');
    id('detail-history').hidden = typeof HistoryDesk.locate !== 'function';
    id('detail-history').onclick = () => { id('detail').close(); HistoryDesk.locate(target); };
    id('detail-page').textContent = '加载中…';
    id('detail-prev').disabled = id('detail-next').disabled = true;
    id('evidence').replaceChildren();
    if (!id('detail').open) id('detail').showModal();
    try {
      const page = await request(`/api/quality?${query}`,ctrl.signal);
      if (ctrl.signal.aborted || !id('detail').open) return;
      if (job) comparisons(page.rows);
      else revisions(page.rows);
      pager('detail',position,page,n => evidence(target,job,n));
    } catch {
      if (!ctrl.signal.aborted) id('detail-page').textContent = '明细暂不可用，请重新打开';
    }
  }

  function draw() {
    const market = id('market').value;
    selectDay();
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
    const latest = shift(data.today,-1), last = data.end || latest, earliest = data.earliest || '2017-01-01';
    const changed = dates && last !== dates.at(-1);
    dates = Array.from({length:30}, (_, i) => shift(last,i-29));
    const calendarEnd = id('end');
    calendarEnd.min = earliest;
    calendarEnd.max = latest;
    if (first || changed || calendarEnd !== document.activeElement) calendarEnd.value = last;
    id('earlier').disabled = dates[0] <= earliest;
    id('later').disabled = last >= latest;
    id('latest').disabled = last >= latest && !end;
    id('auto').hidden = typeof data.auto !== 'boolean';
    id('auto').setAttribute('aria-pressed', Boolean(data.auto));
    id('auto').textContent = `每日自动 · ${data.auto ? '开' : '关'}`;
    id('window').textContent = `${dates[0]} — ${dates.at(-1)} · UTC`;
    const metrics = [['区间已知缺口 · 点','missing','neutral'],['待核查成交 · 段','pending','neutral'],
      ['累计补入成交 · 条','recovered','up'],['未能恢复 · 段','failed','down']];
    id('stats').replaceChildren(...metrics.map(([label, key, tone]) => {
      const group = element('div'), value = key === 'missing' && !data.days.some(known) ? null : data.summary[key];
      group.append(element('dt', label), element('dd', number(value), value ? tone : ''));
      return group;
    }));
    const symbols = new Set([...data.symbols, ...(data.tradeSymbols || []), ...data.days.map(r => r.symbol), ...data.trades.map(r => r.symbol)]);
    if (id('symbol').value) symbols.add(id('symbol').value);
    options(id('symbol'), [['','全部币种'], ...[...symbols].sort().map(s => [s,s])]);
    options(id('source'), [['','全部数据源'], ...Object.entries(sources)]);
    options(id('day'), [...dates].reverse().filter(d => d>=earliest).map(day => [day,day+' UTC']));
    if (changed) id('day').value = last;
    const date = id('verify-day');
    date.min = earliest;
    date.max = latest;
    if (first) date.value = date.max;
    const selected = id('verify-symbol').value;
    const removed = selected && !data.symbols.includes(selected) ? [[selected,`${selected} · 已移除`]] : [];
    options(id('verify-symbol'), data.symbols.length || removed.length
      ? [...data.symbols.map(s => [s,s]), ...removed] : [['','暂无可核对币种']]);
    draw();
    // The report, per-day jobs and trade list may already occupy three of
    // the four shared query slots. Keep the two new panels in a single lane.
    Promise.resolve(window.GapJobs?.render(payload)).then(() => {
      if (data === payload && state.view === 'quality') window.Diagnostics?.render(data.symbols);
    });
  }
  return { render, url };
})();
