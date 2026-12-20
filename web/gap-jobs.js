'use strict';

window.GapJobs = (() => {
  const id = name => byId(`gap-${name}`);
  const endpoint = '/api/gap-jobs';
  const labels = { openInterestHist:'历史持仓', takerlongshortRatio:'主动买卖比',
    globalLongShortAccountRatio:'全市场账户比', topLongShortAccountRatio:'大户账户比', topLongShortPositionRatio:'大户持仓比' };
  const stages = { pending:'等待执行', running:'执行中', paused:'任务暂停', cancelled:'任务取消',
    done:'复核完成', error:'仍有缺口', unknown:'缺少观测依据' };
  const actions = { pause:'暂停任务', resume:'继续任务', cancel:'取消任务', retry:'重试失败项', details:'子项明细' };
  const active = job => ['pending','running','paused'].includes(job.state);
  const count = value => price(value, 0);
  const shift = (day, n) => new Date(Date.parse(day)+n*86400000).toISOString().slice(0, 10);
  const selected = key => [...id(key).querySelectorAll('input:checked')].map(input => input.value);
  const source = name => labels[name] || (name.startsWith('spot_') ? `现货 ${name.slice(5)}` : `永续 ${name}`);
  let data, loading, paging, busy = false, usable = false;

  function init() {
    byId('qc-gaps').innerHTML = `
      <article class="panel">
        <div class="panel-heading"><h2 id="gap-title">历史缺口修补 <span class="count" id="gap-active"></span></h2>
          <button class="primary-button" id="gap-new" aria-haspopup="dialog" disabled>新建补缺任务</button></div>
        <p class="note neutral" id="gap-pressure" role="status" hidden></p>
        <p class="note" id="gap-message" role="status" hidden></p>
        <div class="table-wrap" id="gap-jobs"></div>
        <p class="note">全部未结束任务及最近 24 个已结束任务。进度按已检查子项计，包含失败和无依据项。初始缺口和剩余缺口只统计已核查的时间格，并非整个区间的缺失量。</p>
      </article>
      <dialog id="gap-editor" aria-labelledby="gap-create-title">
        <form id="gap-form">
          <div class="panel-heading"><h2 id="gap-create-title">新建补缺任务</h2>
            <button id="gap-dismiss" type="button" class="icon-button" aria-label="关闭补缺表单"></button></div>
          <fieldset id="gap-fields">
            <div class="gap-dates">
              <label>开始 · UTC<input type="date" id="gap-start" required></label>
              <label>结束 · UTC<input type="date" id="gap-end" required></label>
              <div class="gap-buttons"><button type="button" data-days="1">昨日</button>
                <button type="button" data-days="7">近 7 日</button><button type="button" data-days="30">近 30 日</button></div>
            </div>
            <div class="gap-line"><strong id="gap-symbol-label">关注币种</strong>
              <button type="button" id="gap-calendar">套用日历筛选</button></div>
            <div id="gap-symbols" class="gap-choices" role="group" aria-labelledby="gap-symbol-label"></div>
            <div class="gap-line"><strong id="gap-source-label">数据源</strong><div class="gap-buttons">
              <button type="button" data-preset="minutes">双市场 1m</button>
              <button type="button" data-preset="bars">全部 K 线</button>
              <button type="button" data-preset="stats">衍生品统计</button>
              <button type="button" data-preset="all">全选来源</button></div></div>
            <div id="gap-names" class="gap-choices" role="group" aria-labelledby="gap-source-label"></div>
            <p class="muted">仅补有观测依据的缺口，不覆盖已有数据。衍生品统计可补范围有限；不重建逐笔推送或强平。完成后自动排队重算覆盖。</p>
          </fieldset>
          <div class="gap-line gap-footer"><div><div id="gap-size" aria-live="polite"></div>
            <p id="gap-validation" class="neutral" role="status"></p></div>
            <button id="gap-submit" type="submit" class="primary-button" disabled>提交补缺任务</button></div>
        </form>
      </dialog>
      <dialog id="gap-details" aria-labelledby="gap-detail-title">
        <div class="panel-heading"><h2 id="gap-detail-title"></h2>
          <button id="gap-close" class="icon-button" aria-label="关闭补缺明细"></button></div>
        <div id="gap-rows" class="table-wrap"></div>
        <div class="qc-actions qc-pager"><span id="gap-page" role="status"></span>
          <button id="gap-prev">前一页</button><button id="gap-next">后一页</button></div>
      </dialog>`;
    id('title').prepend(icon('history'));
    id('new').append(icon('arrow'));
    for (const [button, dialog] of [['dismiss','editor'], ['close','details']]) {
      id(button).append(icon('close'));
      id(button).onclick = () => id(dialog).close();
    }
    id('new').onclick = () => {
      configure();
      id('editor').showModal();
    };
    id('form').oninput = validate;
    id('form').onsubmit = event => {
      event.preventDefault();
      const payload = validate();
      if (payload) change(payload);
    };
    id('fields').onclick = event => {
      const {days, preset} = event.target.dataset;
      if (days) {
        id('end').value = shift(data.today, -1);
        id('start').value = shift(data.today, -Number(days));
      } else if (preset) {
        for (const input of id('names').querySelectorAll('input')) {
          input.checked = preset === 'all' || (preset === 'minutes' ? ['1m','spot_1m'].includes(input.value)
            : Boolean(labels[input.value]) === (preset === 'stats'));
        }
      } else return;
      validate();
    };
    id('calendar').onclick = () => {
      const symbol = byId('qc-symbol').value, market = byId('qc-market').value, name = byId('qc-source').value;
      id('start').value = id('end').value = byId('qc-day').value;
      for (const input of id('symbols').querySelectorAll('input')) input.checked = !symbol || input.value === symbol;
      for (const input of id('names').querySelectorAll('input')) {
        input.checked = (!name || name === input.value) && (!market || input.value.startsWith('spot_') === (market === 'spot'));
      }
      validate();
    };
    id('details').onclose = () => { if (!id('details').open) paging?.abort(); };
    window.addEventListener('hashchange', () => {
      if (location.hash === '#quality') return;
      loading?.abort();
      id('editor').close();
      id('details').close();
    });
  }

  function configure() {
    const first = !id('start').max;
    for (const key of ['start','end']) {
      id(key).min = '2017-01-01';
      id(key).max = shift(data.today, -1);
      if (first) id(key).value = id(key).max;
    }
    for (const key of ['symbols','names']) {
      const root = id(key);
      if (root.dataset.keys === JSON.stringify(data[key])) continue;
      const checked = first ? [key === 'symbols' ? data.symbols[0] : '1m'] : selected(key);
      const lost = checked.filter(value => value && !data[key].includes(value));
      root.replaceChildren(...[...data[key], ...lost].map(value => {
        const label = element('label'), input = element('input');
        input.type = 'checkbox';
        input.value = value;
        input.checked = checked.includes(value);
        label.append(input, element('span', key === 'names' ? source(value) : value));
        if (lost.includes(value)) label.append(element('span','已移除','down'));
        return label;
      }));
      root.dataset.keys = JSON.stringify(data[key]);
    }
    validate();
  }

  function validate() {
    const start = id('start').value, end = id('end').value;
    const symbols = selected('symbols'), names = selected('names');
    const days = Math.max(0, (Date.parse(end)-Date.parse(start))/86400000+1) || 0;
    const total = days*symbols.length*names.length, limits = data.limits;
    const duplicate = data.jobs.find(j => active(j) && j.start <= end && j.end >= start &&
      j.symbols.some(s => symbols.includes(s)) && j.names.some(n => names.includes(n)));
    const error = !usable ? '任务服务暂不可用。'
      : !days || start < id('start').min || end >= data.today || days > limits.days ? `请选择 1–${limits.days} 个已结束的 UTC 日。`
      : !symbols.length || symbols.length > limits.symbols ? `请选择 1–${limits.symbols} 个关注币种。`
      : !names.length ? '请至少选择一种数据源。'
      : symbols.some(s => !data.symbols.includes(s)) || names.some(n => !data.names.includes(n)) ? '请取消勾选已移除的项目。'
      : total > limits.units ? `单次最多 ${limits.units} 项，请缩小范围。`
      : duplicate ? `与未结束的任务 #${duplicate.id} 重叠，请调整范围。`
      : data.jobs.filter(active).length >= limits.active ? '未结束任务已达上限，请等待或取消已有任务。' : '';
    id('size').textContent = `${days} 日 × ${symbols.length} 币 × ${names.length} 来源 · ${count(total)} 项`;
    id('validation').textContent = error;
    id('submit').disabled = busy || Boolean(error);
    if (!id('submit').disabled) return {action:'create', start, end, symbols, names};
  }

  function table(key, headers, rows) {
    const grid = element('table'), root = id(key);
    const top = root.scrollTop, left = root.scrollLeft;
    grid.createTHead().insertRow().append(...headers.map(text => element('th', text)));
    const body = grid.createTBody();
    for (const values of rows) {
      const row = body.insertRow();
      values.forEach((value, index) => {
        const cell = row.insertCell();
        cell.dataset.label = headers[index];
        cell.append(value);
      });
    }
    root.replaceChildren(grid);
    root.scrollTop = top;
    root.scrollLeft = left;
  }

  function status(item) {
    const label = item.state === 'done' && item.unknown === item.total && item.total ? '全部无依据' : stages[item.state];
    const tone = item.state === 'error' ? 'down' : item.unknown || ['paused','unknown'].includes(item.state) ? 'neutral'
      : ['done','running'].includes(item.state) ? 'up' : '';
    const box = element('span', label, tone);
    if (item.message) box.append(element('small', item.message));
    if (item.nextAt) box.append(element('small', `下次尝试 ${timeText(item.nextAt)}`));
    return box;
  }

  function draw() {
    const {jobs, limits, ready, pressure, symbols} = data;
    id('active').textContent = ready ? `未结束 ${jobs.filter(active).length} / ${limits.active}` : '服务未就绪';
    id('pressure').hidden = !pressure;
    id('pressure').textContent = pressure ? `修补让行 · ${pressure}` : '';
    if (!jobs.length) {
      const hint = !ready ? '等待采集器初始化任务中心' : !symbols.length ? '请先在系统状态页添加关注币种'
        : '暂无历史补缺任务。可按日期、币种与数据源批量复核，只补已确认的缺口。';
      id('jobs').replaceChildren(element('p', hint, 'placeholder'));
      return;
    }
    table('jobs', ['任务 / UTC 日期','状态','复核进度','初始缺口','本次补入','仍缺','操作'], jobs.map(job => {
      const title = element('strong', `#${job.id} · ${job.start}${job.start === job.end ? '' : ` — ${job.end}`}`);
      title.append(element('small', `${job.symbols.join(' / ')} · ${job.names.length} 个来源`));
      const progress = element('div', null, 'qc-progress'), bar = element('progress');
      bar.max = job.total;
      bar.value = job.completed;
      bar.setAttribute('aria-label', `补缺任务 ${job.id} 复核进度`);
      progress.append(bar, `${job.completed} / ${job.total}`);
      const summary = element('div');
      summary.append(progress, element('small', `失败 ${job.failed} · 无依据 ${job.unknown}`));
      const controls = element('div', null, 'gap-buttons');
      controls.dataset.job = job.id;
      const choices = active(job) ? [job.state === 'paused' ? 'resume' : 'pause','cancel'] : job.state === 'error' ? ['retry'] : [];
      for (const action of ['details', ...choices]) {
        const button = element('button', actions[action]);
        button.dataset.action = action;
        button.onclick = () => {
          if (action === 'details') return details(job.id, 0);
          if (action !== 'cancel' || window.confirm(`取消补缺任务 #${job.id}？已补入的数据会保留，取消后不能继续。`)) {
            change({action, id:job.id});
          }
        };
        controls.append(button);
      }
      const measured = job.completed > job.unknown || job.missing > 0;
      return [title, status(job), summary, measured ? count(job.missing) : '—', count(job.inserted),
        element('span', measured ? count(job.remaining) : '—', job.remaining ? 'neutral' : ''), controls];
    }));
  }

  async function details(job, offset) {
    paging?.abort();
    const controller = paging = new AbortController();
    id('detail-title').textContent = `补缺明细 · #${job}`;
    id('rows').replaceChildren();
    id('page').textContent = '加载中…';
    id('prev').disabled = id('next').disabled = true;
    if (!id('details').open) id('details').showModal();
    try {
      const {rows, total, limit} = await request(`${endpoint}?id=${job}&offset=${offset}`, controller.signal);
      if (controller.signal.aborted || !id('details').open) return;
      table('rows', ['日期 · UTC','币种','数据源','状态','初始缺口','已补入','仍缺','请求次数','更新 · 北京时间'],
        rows.map(r => [r.day, r.symbol, source(r.name), status(r), count(r.missing), count(r.inserted),
          count(r.remaining), count(r.attempts), timeText(r.updated,true)]));
      id('page').textContent = `${offset+1}–${offset+rows.length} / ${total} 项`;
      id('prev').disabled = !offset;
      id('next').disabled = offset+limit >= total;
      id('prev').onclick = () => details(job, Math.max(0,offset-limit));
      id('next').onclick = () => details(job, offset+limit);
    } catch {
      if (!controller.signal.aborted) id('page').textContent = '无法读取明细，请重新打开。';
    }
  }

  function lock() {
    id('new').disabled = busy || !usable || !data?.symbols.length;
    id('fields').disabled = id('dismiss').disabled = busy;
    id('jobs').querySelectorAll('button').forEach(button => { button.disabled = busy || !usable; });
    if (id('editor').open) validate();
  }

  function notice(message, tone) {
    id('message').className = `note ${tone}`;
    id('message').textContent = message;
    id('message').hidden = !message;
  }

  async function load() {
    loading?.abort();
    const controller = loading = new AbortController();
    try {
      const payload = await request(endpoint, controller.signal);
      if (controller.signal.aborted) return;
      if (!usable) notice('', '');
      data = payload;
      usable = data.ready;
      draw();
      if (id('editor').open) configure();
    } catch {
      if (controller.signal.aborted) return;
      usable = false;
      notice('暂时无法确认任务状态，请刷新后核实，勿重复提交。','down');
    } finally {
      if (!controller.signal.aborted) lock();
    }
  }

  async function change(payload) {
    if (busy || !usable) return;
    busy = true;
    loading?.abort();
    lock();
    let error;
    try {
      const result = await mutate(endpoint, {method:'POST', signal:AbortSignal.timeout(15000), body:JSON.stringify(payload)});
      id('editor').close();
      notice(`补缺任务 #${result.id} · ${actions[payload.action] || '创建'}成功。`, 'up');
    } catch (exception) {
      error = `操作未确认：${exception.message} 请核对任务状态。`;
      notice(error, 'down');
    } finally {
      if (state.view === 'quality') await load();
      busy = false;
      lock();
      if (error && id('editor').open) id('validation').textContent = error;
    }
  }

  async function render() {
    if (!id('new')) init();
    if (!busy) await load();
  }
  return {render};
})();
