'use strict';

// A portfolio is independent of the selected live market. Periodic dashboard
// refreshes update suggestions only; simulations and snapshots are explicit.
window.PortfolioDesk = (() => {
  const id = key => byId('pf-'+key);
  const endpoint = '/api/portfolio';
  const labels = {momentum:'6 根动量',flow:'主动净买占比',cvd:'6 根 CVD',oi:'持仓变化',acceleration:'持仓加速度',
    book:'盘口失衡',basis:'期现基差',large:'大单净额占比',relative:'超额收益 · BTC',breakout:'突破失败'};
  const exits = {take:'止盈',stop:'止损',trail:'移动止损',expiry:'到期'};
  const modes = {asof:'当时已知',aligned:'修订对照'};
  const samples = {train:'样本内',test:'样本外'};
  const date = ms => new Date(ms).toISOString().slice(0,10);
  const clock = ms => timeText(ms,true).slice(0,16);
  const pct = n => Number.isFinite(n) ? `${price(n,2)}%` : '—';
  const signed = n => element('span',percent(n,3),side(n));
  const pageSize = 40;
  let active = false, task, library, saving, result, savedId, sample, page, suggestions = [];

  function mount(symbol) {
    byId('portfolio').innerHTML = `
      <form id="pf-form" class="panel">
        <div class="panel-heading"><h1>组合模拟</h1><span class="tag">多空 · 无杠杆 · 仅研究</span></div>
        <div class="pf-builder">
          <div>
            <div class="pf-section"><h2>配置合约</h2><button type="button" id="pf-add">＋ 添加合约</button></div>
            <div id="pf-symbols"></div><datalist id="pf-watch"></datalist>
            <p class="muted">相对权重自动归一，最多 8 个。未入场的份额留在现金。</p>
            <div id="pf-mix" aria-label="配置权重"></div>
          </div>
          <div><div class="pf-section"><h2>信号组合</h2><small>权重 −99 至 99，不取零</small></div>
            <div id="pf-factors"></div>
            <p class="muted">选中因子按方向投票，负权重反向。缺任一因子时，该币本轮不入场。</p>
          </div>
        </div>
        <div class="pf-settings">
          <label>信号口径<select id="pf-mode" name="mode"><option value="asof">当时已知</option><option value="aligned">修订对照</option></select></label>
          <label>周期<select id="pf-frame" name="frame"><option>5m</option><option>15m</option><option>1h</option><option>4h</option></select></label>
          <label>区间<select id="pf-range"><option value="rolling">最近天数</option><option value="calendar">UTC 日期</option></select></label>
          <label>天数<input id="pf-days" name="days" type="number" min="1" max="90" value="7" required></label>
          <label hidden>开始日期<input id="pf-start" name="start" type="date" required disabled></label>
          <label hidden>结束日期<input id="pf-end" name="end" type="date" required disabled></label>
          <label>样本外 %<select id="pf-oos" name="oos"><option>20</option><option selected>30</option><option>40</option><option>50</option></select></label>
          <label>持有 · 根<input id="pf-hold" name="hold" type="number" min="1" max="48" value="6" required></label>
          <label>投票阈值 %<input id="pf-threshold" name="threshold" type="number" min="0.01" max="100" step="0.01" value="50" required></label>
          <label>总仓上限 %<input id="pf-exposure" name="exposure" type="number" min="0.01" max="100" step="0.01" value="100" required></label>
          <label>单轮风险 %<input id="pf-risk" name="risk" type="number" min="0.01" max="100" step="0.01" value="1" required></label>
          <label>止损 %<input id="pf-stop" name="stop" type="number" min="0.01" max="80" step="0.01" value="2" required></label>
          <label>止盈 %<input id="pf-take" name="take" type="number" min="0" max="99" step="0.01" value="4" required></label>
          <label>移动止损 %<input id="pf-trail" name="trail" type="number" min="0" max="99" step="0.01" value="1" required></label>
          <label>单边费率 bp<input id="pf-fee" name="fee" type="number" min="0" max="100" step="0.01" value="4" required></label>
          <label>单边滑点 bp<input id="pf-slippage" name="slippage" type="number" min="0" max="100" step="0.01" value="2" required></label>
          <label>资金费<select id="pf-funding" name="funding"><option value="off">不计</option><option value="observed">已观测</option></select></label>
        </div>
        <div class="panel-heading pf-submit"><div><strong id="pf-budget"></strong><p class="muted">止盈和移动止损填 0 可关闭。单轮风险是按止损预估的预算，不含费用和跳空。</p></div>
          <button class="primary-button" id="pf-run" type="submit">运行组合模拟</button></div>
      </form>
      <div class="panel" id="pf-library">
        <div class="panel-heading"><div><h2>组合实验记录</h2><small id="pf-library-note"></small></div>
          <div class="pf-actions"><button id="pf-refresh">刷新记录</button><button id="pf-save" disabled>保存当前实验</button></div></div>
        <p id="pf-save-state" role="status"></p><div class="table-wrap" id="pf-list"></div>
      </div>
      <p id="pf-status" role="status"></p>
      <div id="pf-result" hidden>
        <div class="pf-section"><div><h2 id="pf-origin" tabindex="-1"></h2><small id="pf-proof"></small></div>
          <div class="pf-actions"><button id="pf-json">结果 JSON ↓</button><button id="pf-csv">全部交易 CSV ↓</button></div></div>
        <p id="pf-conflicts" class="pf-caution" hidden></p>
        <article class="panel" id="pf-compare" hidden><div class="panel-heading"><h2>实验对照</h2><button id="pf-reset">关闭对照</button></div>
          <div id="pf-pair" class="table-wrap"></div><p class="note" id="pf-diff"></p></article>
        <div class="pf-panes"><article class="panel" id="pf-train"></article><article class="panel" id="pf-test"></article></div>
        <div class="pf-section"><div id="pf-samples" class="switch" aria-label="模拟区间">
          <button data-pf="train">样本内</button><button data-pf="test">样本外</button></div><small id="pf-span"></small></div>
        <article class="panel" id="pf-plot"><div class="panel-heading"><h2>调仓权益</h2><div id="pf-legend"></div></div>
          <div id="pf-equity"></div><p class="note" id="pf-chart-note"></p></article>
        <div class="pf-panes">
          <article class="panel"><div class="panel-heading"><h2>滚动样本外</h2><span class="tag">固定规则 · 独立预热</span></div>
            <div class="table-wrap" id="pf-walk"></div><p class="note">每段从现金开始，各预热 8 根，不使用后段数据调参。各段复利结果不能直接拼接。</p></article>
          <article class="panel"><div class="panel-heading"><h2>成本与参数敏感性</h2><span class="tag">同一段样本外</span></div>
            <div class="table-wrap" id="pf-stress"></div><p class="note">费率与滑点同时加倍；止损宽度上下浮动 25%，仓位随风险预算重算。所有方案沿用相同信号时钟。</p></article>
        </div>
        <article class="panel"><div class="panel-heading"><h2>逐笔模拟</h2><div class="pf-actions"><button id="pf-prev">上一页</button>
          <small id="pf-page"></small><button id="pf-next">下一页</button></div></div><div class="table-wrap" id="pf-trades"></div>
          <p class="note">北京时间 UTC+8。净收益为单笔，贡献为单笔净收益 × 本轮分配仓位。星号表示柱内触发，显示该柱结束时刻而非精确成交时间。CSV 包含样本内与样本外全部交易。</p></article>
      </div>
      <details class="panel pf-method"><summary>回测假设、数据缺口与风险口径</summary>
        <p>各段用连续 7 根收盘信号并再等 1 根后开盘入场。“当时已知”只读入场前接收的版本；“修订对照”用最终值，延迟相同。持仓结算均用最新已收盘 K 线。得分 = Σ（因子方向 × 权重）/ Σ 权重绝对值；达到正阈值做多，达到负阈值做空。</p>
        <p>仓位上限取总仓上限与单轮风险 / 止损的较小值，按币种正权重分配。每隔持有根数统一调仓，提前出场的资金本轮不再投入。基准按同一仓位与时间格配置全部币种多头，持有到期，无止盈止损。回撤仅看每轮结算点，不含持仓期间的潜在更大损失。</p>
        <p>同根触及止盈和止损先止损；不利跳空按开盘，止盈跳空仍按目标价。移动止损只使用已结束柱的有利极值，下一根才生效。费率与滑点按进出实际名义金额计，1 bp = 0.01%。启用资金费只计已观测结算，入场同刻不计，柱内触发不计该柱开盘之后可能收到的资金费，但保留可能支出的费用。</p>
        <p>任何一币持有区间缺 K 线，整轮策略与基准都不计，可能产生事后筛选偏差。缺信号保留现金，不向其他币种分摊。无交易不等于零收益。未模拟真实撮合、杠杆、保证金及强平，结果不写入预测台账。</p>
      </details>`;
    id('start').defaultValue = date(Date.now()-6*86400000);
    id('end').defaultValue = date(Date.now());
    for (const [name,label] of Object.entries(labels)) {
      const box = element('div');
      const choose = element('label');
      const check = element('input');
      check.type = 'checkbox';
      check.defaultChecked = name === 'momentum';
      check.value = name;
      choose.append(check, label);
      const weight = element('input');
      weight.setAttribute('aria-label', label+'方向权重');
      Object.assign(weight,{type:'number', min:-99, max:99, step:1, defaultValue:'1', required:true});
      box.append(choose,weight);
      id('factors').append(box);
    }
    addSymbol(symbol || 'BTCUSDT');
    id('form').oninput = changed;
    id('form').onsubmit = event => { event.preventDefault(); run(); };
    id('add').onclick = () => {
      const selected = symbols();
      addSymbol(suggestions.find(s => !selected.includes(s)) || '');
      changed();
      id('symbols').lastElementChild.querySelector('.pf-symbol').focus();
    };
    id('refresh').onclick = list;
    id('save').onclick = save;
    id('csv').onclick = () => download(true);
    id('json').onclick = () => download(false);
    id('reset').onclick = () => { id('compare').hidden = true; };
    for (const button of id('samples').children) button.onclick = () => { sample = button.dataset.pf; details(); };
    id('prev').onclick = () => trades(--page);
    id('next').onclick = () => trades(++page);
    controls();
    message('设置组合与因子后运行模拟。保存时将由服务器复核输入；不会改写原始行情。');
  }

  function addSymbol(name, weight = 1) {
    const pair = element('div');
    pair.innerHTML = `<input class="pf-symbol" aria-label="合约" list="pf-watch" maxlength="36" placeholder="BTCUSDT" required autocomplete="off">
      <input class="pf-weight" aria-label="配置权重" type="number" required min="0.01" max="100" step="0.01">
      <output></output><button type="button" aria-label="移除合约">×</button>`;
    pair.querySelector('.pf-symbol').value = name;
    pair.querySelector('.pf-weight').value = weight;
    pair.querySelector('button').onclick = () => { pair.remove(); changed(); };
    id('symbols').append(pair);
  }

  const symbols = () => [...id('symbols').querySelectorAll('.pf-symbol')].map(input => input.value.trim().toUpperCase());
  const weights = () => [...id('symbols').querySelectorAll('.pf-weight')].map(input => input.valueAsNumber);

  function controls() {
    const custom = id('range').value === 'calendar';
    for (const key of ['days','start','end']) {
      const input = id(key);
      input.parentElement.hidden = input.disabled = key === 'days' ? custom : !custom;
    }
    const all = weights(), sum = all.reduce((a,b) => a+b,0);
    id('add').disabled = all.length >= 8;
    id('mix').replaceChildren(...all.map((w,i) => {
      const row = id('symbols').children[i];
      row.querySelector('button').disabled = all.length < 2;
      row.querySelector('output').textContent = sum ? pct(100*w/sum) : '—';
      const segment = element('span');
      segment.style.flexGrow = Number.isFinite(w) && w > 0 ? w : 0;
      return segment;
    }));
    for (const box of id('factors').children) {
      const [check,weight] = box.querySelectorAll('input');
      weight.disabled = !check.checked;
      weight.setCustomValidity(check.checked && weight.valueAsNumber === 0 ? '权重不能为零；如需停用请取消勾选。' : '');
    }
    const fraction = Math.min(id('exposure').valueAsNumber, 100*id('risk').valueAsNumber/id('stop').valueAsNumber);
    id('budget').textContent = `配置 ${all.length} 个合约 · 单轮最多分配 ${pct(fraction)}`;
  }

  function message(text, error = false) {
    id('status').className = error ? 'down' : '';
    id('status').textContent = text;
  }

  function clear() {
    result = savedId = null;
    delete byId('portfolio').dataset.ready;
    delete byId('portfolio').dataset.experiment;
    id('result').hidden = id('compare').hidden = id('save').disabled = true;
    id('save-state').textContent = '';
    saveState();
  }

  function changed() {
    cancel();
    clear();
    controls();
    message('参数已更改，请重新运行模拟。');
  }

  function cancel() {
    task?.abort();
    task = null;
    id('run').disabled = false;
  }

  function run() {
    if (!id('form').reportValidity()) return;
    const args = new URLSearchParams(new FormData(id('form')));
    for (const key of args.keys()) if (id(key).type === 'number') args.set(key,String(id(key).valueAsNumber));
    const names = symbols();
    if (new Set(names).size !== names.length || names.some(s => !/^[A-Z0-9]{1,32}USDT$/.test(s))) {
      return message('请填写不重复的完整 USDT 合约。',true);
    }
    const votes = [];
    for (const box of id('factors').children) {
      const [check,weight] = box.querySelectorAll('input');
      if (check.checked) votes.push(`${check.value}:${weight.valueAsNumber}`);
    }
    if (!votes.length) return message('至少选择一个信号因子。',true);
    args.set('symbols',names.join(','));
    args.set('weights',weights().join(','));
    args.set('factors',votes.join(','));
    load(args);
  }

  function restore(record) {
    const {args,factors} = record.result;
    id('form').reset();
    for (const input of id('form').elements) if (input.name && Object.hasOwn(args,input.name)) input.value = args[input.name];
    id('range').value = args.start ? 'calendar' : 'rolling';
    const w = args.weights?.split(',');
    id('symbols').replaceChildren();
    args.symbols.split(',').forEach((s,i) => addSymbol(s,w?.[i] || 1));
    for (const box of id('factors').children) {
      const [check,weight] = box.querySelectorAll('input');
      check.checked = Object.hasOwn(factors,check.value);
      weight.value = check.checked ? factors[check.value] : 1;
    }
    controls();
  }

  async function load(args, compare = false) {
    cancel();
    if (!compare) clear();
    const ctrl = task = new AbortController();
    const timer = setTimeout(() => ctrl.abort(),45000);
    id('run').disabled = true;
    message(args.has('id') ? '读取已保存快照…' : '载入同一时点的行情与因子，计算各轮仓位与成本…');
    try {
      const response = await mutate(`${endpoint}?${args}`,{method:'GET',signal:ctrl.signal});
      if (task !== ctrl) return;
      if (compare) {
        compareWith(response);
        message('已对照两份结果，未重新计算。');
        return;
      }
      if (args.has('id')) {
        restore(response);
        savedId = response.id;
        byId('portfolio').dataset.experiment = savedId;
        result = response.result;
      } else result = response;
      show();
      message('');
    } catch (error) {
      if (task === ctrl) {
        if (!compare) clear();
        message(error.name === 'AbortError' ? '查询超时，请缩短时间范围。' : `未能读取组合结果：${error.message}`,true);
      }
    } finally {
      clearTimeout(timer);
      if (task === ctrl) cancel();
    }
  }

  function table(key, headers, rows, empty = '暂无可用数据。') {
    if (!rows.length) return id(key).replaceChildren(element('p',empty,'note'));
    const data = element('table');
    const head = data.createTHead().insertRow();
    headers.forEach(text => head.append(element('th',text)));
    const body = data.createTBody();
    for (const values of rows) {
      const row = body.insertRow();
      values.forEach((value,i) => {
        const cell = row.insertCell();
        cell.dataset.label = headers[i];
        cell.append(value ?? '—');
      });
    }
    id(key).replaceChildren(data);
    id(key).scrollTop = 0;
  }

  async function list() {
    library?.abort();
    const ctrl = library = new AbortController();
    const timer = setTimeout(() => ctrl.abort(),12000);
    id('refresh').disabled = true;
    try {
      const {items,limit} = await request(endpoint,ctrl.signal);
      if (ctrl !== library) return;
      id('library-note').textContent = `${items.length} / ${limit} 份 · 可打开任一记录，再对照另一份`;
      const rows = items.map(r => {
        const actions = element('div',null,'pf-actions');
        const open = element('button','打开'), compare = element('button','对照');
        open.dataset.open = compare.dataset.compare = r.id;
        open.onclick = () => load(new URLSearchParams({id:r.id}));
        compare.onclick = () => result ? load(new URLSearchParams({id:r.id}),true) : message('请先打开一份实验或运行一次模拟。',true);
        actions.append(open,compare);
        return [`#${r.id}`,r.symbols.join(' · '),r.frame,modes[r.mode],signed(r.netPct),clock(r.savedMs),actions];
      });
      table('list',['记录','合约','周期','口径','样本外净收益','保存 · 北京','操作'],rows,'无已保存记录。只在手动保存时写入组合快照。');
    } catch {
      if (ctrl === library) id('library-note').textContent = '记录读取失败，请点击刷新记录。';
    } finally {
      clearTimeout(timer);
      if (ctrl === library) { library = null; id('refresh').disabled = false; }
    }
  }

  function saveState() {
    const empty = !result || !(result.train.count || result.test.count);
    id('save').disabled = empty || Boolean(saving || savedId);
    id('save').textContent = saving ? '正在复核…' : savedId ? `已保存 #${savedId}` : '保存当前实验';
  }

  async function save() {
    if (!result || savedId || saving) return;
    const pending = saving = result;
    const {args,asOf,fingerprint} = pending;
    saveState();
    try {
      const record = await mutate(endpoint,{method:'POST',body:JSON.stringify({args,asOf,fingerprint}),signal:AbortSignal.timeout(45000)});
      if (active) list();
      if (pending !== result) return;
      savedId = record.id;
      id('save-state').textContent = `已保存实验 #${savedId}，可在记录中打开或对照。`;
    } catch (error) {
      if (pending === result) id('save-state').textContent = `保存未确认，请核对记录：${error.message}`;
    } finally {
      saving = null;
      saveState();
    }
  }

  function compareWith(record) {
    const b = record.result;
    const summary = (name,r) => [name,r.symbols.map((s,i) => `${s} ${pct(100*r.weights[i])}`).join(' / '),
      Object.entries(r.factors).map(([k,v]) => `${labels[k]} × ${v}`).join(' / '),modes[r.mode],r.frame,
      `${clock(r.split)} 至 ${clock(r.end)}`,`${r.stop} / ${r.take} / ${r.trail}`,r.test.count,signed(r.test.netPct),pct(r.test.drawdownPct)];
    table('pair',['实验','配置','信号','口径','周期','样本外 · 北京','止损 / 盈 / 移 %','笔数','净收益','最大回撤'],
      [summary(savedId ? `#${savedId}` : '当前',result),summary(`#${record.id}`,b)]);
    const keys = new Set([...Object.keys(result.args),...Object.keys(b.args)]);
    const changes = [...keys].filter(k => result.args[k] !== b.args[k]);
    const same = ['frame','split','end','mode','method'].every(k => result[k] === b[k]) && result.symbols.join() === b.symbols.join();
    id('diff').textContent = (same ? '同一时段和信号口径；仍需核对版本、交易数与数据覆盖。' : '区间、口径、方法或币种不同，不宜直接比较收益。') +
      (changes.length ? ' 参数差异（当前 → 对照）：'+changes.map(k => `${k} ${result.args[k] ?? '默认'} → ${b.args[k] ?? '默认'}`).join('；') : ' 请求参数相同。');
    id('compare').hidden = false;
  }

  function overview(key) {
    const p = result[key];
    const heading = element('div',null,'panel-heading');
    heading.append(element('h2',samples[key]),element('span',`${p.complete} / ${p.windows} 轮可评估`,'tag'));
    const list = element('dl');
    for (const [name,value] of [['组合净收益',signed(p.netPct)],['多头基准',signed(p.benchmarkPct)],['最大回撤',pct(p.drawdownPct)],
      ['交易笔数',price(p.count,0)],['单笔胜率',pct(p.winPct)],['平均仓位',pct(p.averagePct)]]) {
      const cell = element('div'), amount = element('dd');
      amount.append(value);
      cell.append(element('dt',name),amount);
      list.append(cell);
    }
    const notes = [`信号缺失 ${p.unavailable} 币次 · 未过阈值 ${p.neutral} 币次 · 同柱双触 ${p.ambiguous} 笔`];
    if (p.missing) notes.push(`缺 K 线剔除 ${p.missing} 轮，可能存在事后筛选偏差`);
    if (p.count < 30) notes.push(p.count ? '交易不足 30 笔，样本较少' : '无交易，检查数据与预热长度');
    if (p.fundingGaps || p.benchmarkFundingGaps) notes.push(`资金费未知或不全：策略 ${p.fundingGaps} 笔，基准 ${p.benchmarkFundingGaps} 笔`);
    if (p.uncertainFunding) notes.push(`${p.uncertainFunding} 笔采用柱内保守资金费`);
    if (p.stopped) notes.push('权益已归零，停止开仓');
    id(key).replaceChildren(heading,list,element('p',notes.join('；')+'。',notes.length > 1 ? 'note pf-caution' : 'note'));
  }

  function show() {
    const r = result;
    id('origin').textContent = `${savedId ? '实验 #'+savedId : '本次模拟'} · ${r.symbols.join(' / ')} · ${r.frame}`;
    id('proof').textContent = `${modes[r.mode]} · ${r.method} · ${r.build.version} · ${clock(r.asOf)} 北京 · ${r.fingerprint.slice(0,16)}`;
    id('proof').title = r.fingerprint;
    const conflicts = Object.entries(r.conflicts || {}).filter(([,n]) => n);
    id('conflicts').hidden = !conflicts.length;
    id('conflicts').textContent = `区间内标准化成交冲突：${conflicts.map(([s,n]) => s+' '+n+' 笔').join('、')}。大单因子采用首先入仓的记录，请结合研究仓库核对。`;
    id('csv').disabled = !(r.train.count || r.test.count);
    overview('train'); overview('test');
    table('walk',['独立区间 · 北京','有效 / 总轮','交易','净收益','最大回撤'],r.walkForward.map(p =>
      [`${clock(p.start)} 至 ${clock(p.end)}`,`${p.complete} / ${p.windows}`,p.count,signed(p.netPct),pct(p.drawdownPct)]),
      '样本外不足以独立预热并持有一轮。');
    const variants = ['原始参数','双倍交易成本','止损收窄','止损放宽'];
    table('stress',['方案','止损','仓位上限','净收益','回撤'], [r.test,...r.sensitivity].map((p,i) =>
      [variants[i],pct(p.settings?.stop ?? r.stop),pct(p.exposurePct),signed(p.netPct),pct(p.drawdownPct)]));
    sample = r.test.count || !r.train.count ? 'test' : 'train';
    details();
    saveState();
    id('result').hidden = false;
    byId('portfolio').dataset.ready = 'true';
    id('origin').focus();
  }

  function details() {
    const p = result[sample];
    for (const b of id('samples').children) b.setAttribute('aria-pressed',b.dataset.pf === sample);
    id('span').textContent = `${clock(p.start)} 至 ${clock(p.end)} 北京 · 单轮最多 ${pct(p.exposurePct)}`;
    plot(p);
    page = 0;
    trades(page);
  }

  function trades(index) {
    const all = result[sample].trades;
    const start = index*pageSize;
    id('page').textContent = all.length ? `${start+1}–${Math.min(all.length,start+pageSize)} / ${all.length}` : '0 笔';
    id('prev').disabled = !index;
    id('next').disabled = start+pageSize >= all.length;
    table('trades',['合约','入场 / 出场 · 北京','方向','得分','仓位','开仓价','平仓价','退出','双边成本','资金费','单笔净收益','贡献'],
      all.slice(start,start+pageSize).map(t => {
        const span = element('div',clock(t.entryMs));
        span.append(element('small',clock(t.exitMs)+(t.intrabar ? ' *' : '')));
        return [t.symbol,span,t.side === 'long' ? '多' : '空',percent(t.score,1),pct(t.weightPct),price(t.entry),price(t.exit),
          exits[t.reason]+(t.ambiguous ? ' · 双触' : ''),pct(t.feesPct),t.fundingState === 'off' ? '未计' : percent(t.fundingPct,4),
          signed(t.netPct),signed(t.contributionPct)];
      }),'未产生可结算的交易。请查看上方的覆盖率与信号缺失提示。');
  }

  function plot(p) {
    const points = p.equity, chart = id('equity');
    chart.replaceChildren();
    id('legend').replaceChildren();
    id('chart-note').textContent = '';
    if (!points.length) return chart.append(element('p','该段没有可绘制的组合交易。','note'));
    const values = points.flatMap(r => [r.netPct,r.benchmarkPct]);
    const min = Math.min(...values), max = Math.max(...values);
    const x = t => 1000*(t-p.start)/(p.end-p.start);
    const y = n => 18+168*(max-n)/(max-min || 1);
    const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
    svg.setAttribute('viewBox','0 0 1000 204');
    svg.setAttribute('preserveAspectRatio','none');
    svg.setAttribute('role','img');
    svg.setAttribute('aria-label','组合净收益及多头基准收益曲线');
    const path = (d,name) => {
      const shape = document.createElementNS(svg.namespaceURI,'path');
      shape.setAttribute('d',d);
      shape.setAttribute('class',name);
      svg.append(shape);
      return shape;
    };
    path(`M0 ${y(0)} H1000`,'pf-flat');
    for (const key of ['benchmarkPct','netPct']) {
      const d = points.map((r,i) => !i ? `M${x(r.t)} ${y(r[key])}` : points.length < p.complete+1
        ? `L${x(r.t)} ${y(r[key])}` : `H${x(r.t)} V${y(r[key])}`).join(' ');
      path(d,key);
    }
    const cursor = path('M0 0 V204','pf-cursor');
    const range = element('input');
    Object.assign(range,{type:'range',min:0,max:points.length-1,step:1,value:points.length-1});
    range.setAttribute('aria-label','查看历史调仓点');
    function mark(index) {
      const r = points[index];
      cursor.setAttribute('transform',`translate(${x(r.t)},0)`);
      range.value = index;
      id('legend').replaceChildren(element('span',clock(r.t)),element('span',`组合 ${percent(r.netPct,3)}`,'netPct'),
        element('span',`基准 ${percent(r.benchmarkPct,3)}`,'benchmarkPct'),element('span',`回撤 ${pct(r.drawdownPct)}`));
      range.setAttribute('aria-valuetext',id('legend').textContent);
    }
    range.oninput = () => mark(range.valueAsNumber);
    svg.onpointermove = e => {
      const rect = svg.getBoundingClientRect();
      const t = p.start+(e.clientX-rect.left)/rect.width*(p.end-p.start);
      mark(points.reduce((best,r,i) => Math.abs(r.t-t)<Math.abs(points[best].t-t) ? i : best,0));
    };
    chart.append(svg,range);
    mark(points.length-1);
    id('chart-note').textContent = `${points.length < p.complete+1 ? `抽样 ${points.length} 点，统计使用全部结算。` : ''}指针、滑杆或方向键查看每轮结算；纵轴 ${pct(min)} 至 ${pct(max)}，虚线为多头基准。`;
  }

  function download(csv) {
    if (!result) return;
    let data;
    if (csv) {
      const fields = Object.keys(result.train.trades[0] || result.test.trades[0]);
      // Values are numeric, booleans, fixed vocabulary or allowlisted symbols.
      const rows = ['sample,'+fields.join(',')];
      for (const key of Object.keys(samples)) for (const t of result[key].trades) rows.push([key,...fields.map(k => t[k])].join(','));
      data = '\ufeff'+rows.join('\r\n');
    } else data = JSON.stringify(result);
    const file = new Blob([data],{type:csv ? 'text/csv;charset=utf-8' : 'application/json'});
    const link = element('a');
    link.href = URL.createObjectURL(file);
    link.download = `portfolio-${result.fingerprint.slice(0,16)}.${csv ? 'csv' : 'json'}`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href),1000);
  }

  function open(symbol, listOfSymbols = [], enter = false) {
    if (!id('form')) mount(symbol);
    const next = listOfSymbols.map(row => row.symbol);
    if (next.join() !== suggestions.join()) {
      suggestions = next;
      id('watch').replaceChildren(...next.map(s => new Option(s,s)));
    }
    if (enter || !active) list();
    active = true;
  }

  function close() {
    active = false;
    if (task) { cancel(); message('请求已取消。'); }
    library?.abort();
    library = null;
  }

  return {open, close};
})();
