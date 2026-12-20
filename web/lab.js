'use strict';

// The lab is deliberately independent of the live quote and forecast ledger.
// Only a fresh visit, symbol change or explicit submit starts a simulation.
window.Lab = (() => {
  const get = key => byId(`lab-${key}`);
  const ranges = {train:'样本内', test:'样本外'};
  const strategies = {trend:'趋势跟随', reversal:'均值反转'};
  const modes = {latest:'最新修订', aligned:'修订对照', asof:'当时已知'};
  const fundingStates = {off:'未启用', unknown:'无可用结算', partial:'部分计入', observed:'计入已观测值'};
  const endpoint = '/api/experiments';
  const pct = n => Number.isFinite(n) ? `${n.toFixed(2)}%` : '—';
  const signed = n => element('span', percent(n, 4), side(n));
  const ratio = n => Number.isFinite(n) ? n.toFixed(3) : '—';
  const fillPrice = n => n.toLocaleString('en-US', {maximumSignificantDigits:15});
  const date = ms => new Date(ms).toISOString().slice(0, 10);
  const time = ms => timeText(ms, true).slice(0, 16);
  const precise = ms => Number.isSafeInteger(ms) ? `${timeText(ms, true)}.${String(ms%1000).padStart(3, '0')}` : '—';
  const count = n => price(n, 0);
  let symbol, task, listTask, saving, result, sample = 'test';

  function init() {
    byId('lab').innerHTML = `
      <form id="lab-form" class="panel">
        <div class="panel-heading"><h2>历史策略回测</h2><span class="tag">模拟交易 · 不计入预测核验</span></div>
        <div class="lab-controls">
          <div class="lab-window">
            <label>信号策略<select id="lab-strategy" name="strategy"><option value="trend">趋势跟随</option><option value="reversal">均值反转</option></select></label>
            <label>周期<select id="lab-frame" name="frame"><option>5m</option><option>15m</option><option>1h</option><option>4h</option></select></label>
            <label>持有 · 根<input id="lab-hold" name="hold" type="number" min="1" max="48" required value="3" inputmode="numeric"></label>
            <div class="lab-dates">
              <label>回测区间<select id="lab-range"><option value="rolling">最近天数</option><option value="custom">指定日期</option></select></label>
              <label>天数 · 1–90<input id="lab-days" name="days" type="number" min="1" max="90" required value="7" inputmode="numeric"></label>
              <label hidden>开始 · UTC<input id="lab-start" name="start" type="date" required disabled></label>
              <label hidden>结束 · UTC<input id="lab-end" name="end" type="date" required disabled></label>
            </div>
          </div>
          <div class="lab-cost">
            <label>信号数据口径<select id="lab-mode" name="mode" aria-describedby="lab-assumptions"><option value="latest">最新修订 · 次根开盘</option><option value="asof">当时已知 · 延后一根</option><option value="aligned">修订对照 · 延后一根</option></select></label>
            <label>历史资金费<select id="lab-funding" name="funding"><option value="off">不计入</option><option value="observed">按观测结算</option></select></label>
            <label>单边费率 · bp<input id="lab-fee" name="fee" type="number" min="0" max="100" step="0.01" required value="4" inputmode="decimal"></label>
            <label>单边滑点 · bp<input id="lab-slippage" name="slippage" type="number" min="0" max="100" step="0.01" required value="2" inputmode="decimal"></label>
            <label>样本外占比<select id="lab-oos" name="oos"><option value="20">20%</option><option value="30" selected>30%</option><option value="40">40%</option><option value="50">50%</option></select></label>
            <button type="submit" id="lab-run" class="primary-button">运行回测</button>
          </div>
        </div>
        <p class="note" id="lab-assumptions"></p>
      </form>
      <section class="panel" id="lab-library" aria-label="实验快照">
        <div class="panel-heading">
          <div><h2>实验快照</h2><p id="lab-origin"></p></div>
          <div class="lab-actions">
            <button id="lab-experiments" aria-controls="lab-archive" aria-expanded="false">查看记录</button>
            <button id="lab-save" disabled>保存实验</button>
          </div>
        </div>
        <p id="lab-save-state" role="status"></p>
        <div id="lab-archive" hidden>
          <div class="lab-actions"><span id="lab-list-state" role="status"></span><button id="lab-refresh">刷新列表</button></div>
          <div class="table-wrap lab-stack" id="lab-list"></div>
        </div>
      </section>
      <p id="lab-status" role="status"></p>
      <div id="lab-result" hidden>
        <p id="lab-snapshot" tabindex="-1" hidden></p>
        <div id="lab-warnings"></div>
        <div class="lab-split"><article class="panel" id="lab-train"></article><article class="panel" id="lab-test"></article></div>
        <article class="panel lab-block">
          <div class="panel-heading"><h2>滚动前推验证</h2><span class="tag">固定规则 · 扩展训练窗</span></div>
          <div id="lab-walk" class="table-wrap lab-stack"></div>
          <p class="note">每轮只扩展训练区间，验证区间互不重叠。每段独立预热、结算，不自动选参；没有足够连续行情时留空。时间均为北京时间，结束时刻不含在内。</p>
        </article>
        <div class="lab-focus"><div class="switch" id="lab-samples" aria-label="明细区间">
          <button data-sample="train">样本内</button><button data-sample="test">样本外</button>
        </div><span id="lab-focus-note"></span></div>
        <div class="lab-analysis">
          <article class="panel">
            <div class="panel-heading"><h2>已实现权益</h2><time id="lab-stamp"></time></div>
            <div id="lab-legend"></div>
            <div id="lab-equity"></div>
            <p class="note" id="lab-curve-note"></p>
          </article>
          <article class="panel">
            <div class="panel-heading"><h2>持仓风险</h2><span class="tag">按笔 · 不年化</span></div>
            <dl id="lab-risk"></dl>
            <div id="lab-funding-note"></div>
            <div id="lab-regimes" class="table-wrap lab-stack"></div>
            <p class="note">MAE / MFE 是单笔最不利 / 最有利的价格变动幅度。持仓回撤相对已实现峰值估算，不推断同根高低先后。行情按信号窗口划分，净贡献相对期初本金。</p>
          </article>
        </div>
        <article class="panel lab-block">
          <div class="panel-heading"><h2>因子有效性</h2><span class="tag" id="lab-forward"></span></div>
          <div id="lab-factors" class="table-wrap lab-stack"></div>
          <p class="note" id="lab-coverage-note"></p>
          <p class="note">覆盖率按全部候选窗口计算。IC 衡量因子与后续毛涨跌幅的相关性，至少需 6 对观测且双方有波动。只有方向因子统计非零信号的命中率，未来走平算未命中。缺失不记为零。</p>
        </article>
        <article class="panel">
          <div class="panel-heading"><h2>模拟交易明细</h2><span id="lab-count" class="tag"></span></div>
          <div id="lab-trades" class="table-wrap lab-stack"></div>
          <p class="note">北京时间 · 入场、出场为原始开收价。净收益已扣双边手续费与滑点，资金费正为支付、负为收取。未模拟杠杆、强平或实际撮合。</p>
        </article>
        <details class="panel lab-method"><summary>计算口径与使用限制</summary>
          <p>“当时已知”只用入场前有接收凭据的信号版本，跳过无法核实的窗口；“修订对照”使用最新修订，延迟与前者一致。所有模式均以查询时的已收盘合约行情结算。反复参考样本外结果调参，会削弱验证的独立性。</p>
          <p>比较当前与 6 根前的收盘价，走平则跳过。每隔持有根数评估一次，按所选口径在开盘入场，到期收盘出场，不跨缺口或样本边界。基准在相同交易窗口始终做多，扣费口径相同。</p>
          <p>每笔净收益 = 方向 ×（平仓价 / 开仓价 − 1）−（1 + 平仓价 / 开仓价）×（单边费率 + 单边滑点）/ 10,000 − 已计入资金费率成本。收益按平仓复利计算；最大回撤只看平仓点。利润因子为盈利金额与亏损幅度之比，夏普和索提诺至少需 6 笔，分母为零时留空。</p>
          <p>因子比较不重叠的前瞻区间。收盘位置为（2 × 收盘 − 最高 − 最低）/（最高 − 最低），带方向量比为当根成交额相对前 6 根均额的倍数乘以实体方向。样本少时，方向命中和相关性都可能不稳定。</p>
          <p id="lab-fingerprint"></p>
        </details>
      </div>`;
    const today = Date.now();
    get('start').max = get('end').max = get('end').defaultValue = date(today);
    get('start').defaultValue = date(today-6*86400000);
    get('form').oninput = () => {
      dates();
      invalidate('参数已更改，请重新运行回测。');
      explain();
    };
    get('form').onsubmit = event => { event.preventDefault(); run(); };
    get('save').onclick = save;
    get('experiments').onclick = () => archive(get('archive').hidden);
    get('refresh').onclick = list;
    get('list').onclick = event => {
      const id = event.target.closest('button')?.dataset.experiment;
      if (id) restore(id);
    };
    get('samples').onclick = event => {
      const key = event.target.closest('button')?.dataset.sample;
      if (result && key && key !== sample) { sample = key; detail(); }
    };
    explain();
  }

  function dates() {
    const custom = get('range').value === 'custom';
    for (const key of ['days','start','end']) {
      get(key).disabled = key === 'days' ? custom : !custom;
      get(key).parentElement.hidden = get(key).disabled;
    }
  }

  function explain() {
    const action = get('strategy').value === 'trend' ? '顺势' : '反向';
    const timing = {
      latest:'以最新修订数据生成信号，下一根开盘入场。',
      asof:'多等一根再开盘入场，仅用入场前收到的信号版本；无凭据则跳过。结算仍用最新行情。可切换“修订对照”比较。',
      aligned:'以最新修订数据生成信号，和“当时已知”一样多等一根再开盘入场，便于比较修订影响。'
    };
    const costs = get('funding').value === 'observed' ? '资金费仅计已观测且有标记价的结算。' : '不计资金费。';
    get('assumptions').textContent = `按 6 根收盘动量${action}。${timing[get('mode').value]}1 bp = 0.01%，进出均计费。${costs}`;
  }

  function archive(visible) {
    get('archive').hidden = !visible;
    get('experiments').setAttribute('aria-expanded', visible);
    get('experiments').textContent = visible ? '收起记录' : '查看记录';
    if (visible) return list();
    listTask?.abort();
    listTask = null;
    get('list').replaceChildren();
  }

  async function list() {
    listTask?.abort();
    const controller = listTask = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    get('list-state').textContent = '读取实验记录…';
    get('list').replaceChildren();
    get('refresh').disabled = true;
    try {
      const {items, limit} = await request(endpoint, controller.signal);
      if (controller !== listTask) return;
      get('list-state').textContent = `${count(items.length)} / ${count(limit)} 份 · 打开快照不会重新计算`;
      table('list', ['实验','合约 / 周期','信号口径','样本外净收益','保存时间 · 北京','结果指纹'], items.map(item => {
        const button = element('button', `打开 #${item.id}`);
        button.dataset.experiment = item.id;
        return [button, `${item.symbol} · ${item.frame}`, modes[item.mode], signed(item.netPct),
          timeText(item.savedMs, true), item.fingerprint.slice(0, 12)];
      }), '尚未保存实验。运行后点击“保存实验”即可保留快照。');
    } catch {
      if (controller === listTask) get('list-state').textContent = '实验列表读取失败，请重新刷新。';
    } finally {
      clearTimeout(timeout);
      if (controller === listTask) { listTask = null; get('refresh').disabled = false; }
    }
  }

  function canSave() {
    return !saving && result?.fingerprint && result.bars > 0 && !byId('lab').dataset.experiment && !get('save').dataset.saved;
  }

  async function save() {
    if (!canSave()) return;
    // A submitted write may complete even after the user edits the form.
    // Do not re-submit or let its response label a different simulation.
    const pending = saving = result;
    const {args, asOf, fingerprint} = pending;
    const status = get('save-state');
    status.textContent = '正在复核输入并保存…';
    status.className = '';
    get('save').disabled = true;
    try {
      const {id} = await mutate(endpoint, {method:'POST', body:JSON.stringify({args, asOf, fingerprint}), signal:AbortSignal.timeout(45000)});
      if (!Number.isSafeInteger(id)) throw new Error();
      if (!get('archive').hidden) list();
      if (pending !== result) return;
      get('save').dataset.saved = id;
      status.textContent = `已保存实验 #${id}，可在记录中打开。`;
      status.className = 'up';
    } catch (error) {
      if (pending !== result) return;
      status.textContent = error.name === 'Error' && error.message ? `保存未完成：${error.message}`
        : '无法确认保存结果，请先在记录中核对，避免重复保存。';
      status.className = 'down';
    } finally {
      saving = null;
      get('save').disabled = !canSave();
    }
  }

  async function restore(id) {
    if (!symbol) return;
    invalidate('正在打开历史快照…');
    const controller = task = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    get('run').disabled = true;
    try {
      const record = await request(`${endpoint}?id=${encodeURIComponent(id)}`, controller.signal);
      if (controller !== task) return;
      if (String(record.id) !== id || !record.result?.args) throw new Error();
      result = record.result;
      get('form').reset();
      const {args} = result;
      for (const field of get('form').elements) {
        if (field.name && Object.hasOwn(args, field.name)) field.value = args[field.name];
      }
      get('range').value = args.start ? 'custom' : 'rolling';
      dates();
      explain();
      show(record);
      archive(false);
      get('snapshot').focus();
    } catch {
      if (controller !== task) return;
      invalidate('历史快照无法打开，请刷新记录后重试。');
      get('status').className = 'down';
    } finally {
      clearTimeout(timeout);
      if (controller === task) { task = null; get('run').disabled = false; }
    }
  }

  function invalidate(text) {
    task?.abort();
    result = task = null;
    delete byId('lab').dataset.ready;
    delete byId('lab').dataset.experiment;
    delete get('save').dataset.saved;
    get('save').disabled = true;
    get('save-state').textContent = '';
    get('origin').textContent = '只在点击保存时记录参数和结果，与预测台账分开。';
    get('snapshot').hidden = true;
    get('result').hidden = true;
    get('run').textContent = '运行回测';
    get('run').disabled = !symbol;
    get('status').textContent = text;
    get('status').className = '';
  }

  async function run() {
    if (!symbol) return;
    invalidate('正在读取已收盘 K 线…');
    if (!get('form').reportValidity()) return invalidate('请检查参数范围。');
    const args = new URLSearchParams(new FormData(get('form')));
    // HTML accepts e.g. ".5" and "03". Send the bounded input values in
    // canonical decimal notation, not the browser's raw number spelling.
    for (const key of ['fee','slippage','hold','days']) {
      if (args.has(key)) args.set(key, String(get(key).valueAsNumber));
    }
    if (args.has('start')) {
      const span = Date.parse(args.get('end'))-Date.parse(args.get('start'));
      if (span < 0 || span >= 90*86400000) return invalidate('请按日期先后选择 1–90 天，含首尾 UTC 日期。');
    }
    args.set('symbol', symbol);
    const controller = task = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 45000);
    get('run').disabled = true;
    try {
      const response = await request(`/api/lab?${args}`, controller.signal);
      if (controller !== task) return;
      if (response.symbol !== symbol) throw new Error('unexpected symbol');
      result = response;
      show();
    } catch (error) {
      if (controller !== task) return;
      invalidate(error.name === 'AbortError' ? '计算超时，请缩短回测区间后重试。'
        : error.message === 'HTTP 503' ? '回测或保存正在执行，或行情服务暂不可用。请稍后点击“运行回测”。'
        : error.message === 'HTTP 400' ? '请检查回测参数和 UTC 日期范围。' : '回测未完成，请确认行情服务和历史数据是否可用。');
      get('status').className = 'down';
    } finally {
      clearTimeout(timeout);
      if (controller === task) { task = null; get('run').disabled = false; }
    }
  }

  function open(current) {
    if (!get('form')) init();
    if (!current || current === symbol) return;
    symbol = current;
    return run();
  }

  function close() {
    symbol = null;
    if (get('form')) { archive(false); invalidate(''); }
  }

  function show(record) {
    const {frame, strategy, bars, expected, missing, warnings, mode, asOf, fingerprint} = result;
    if (record) {
      byId('lab').dataset.experiment = record.id;
      get('snapshot').hidden = false;
      get('snapshot').textContent = `正在查看 ${result.symbol} 历史快照 #${record.id}，保存于 ${timeText(record.savedMs, true)} 北京时间。参数已回填，重新运行将读取当前 ${symbol} 的数据。`;
      get('run').textContent = '重新运行';
    }
    get('origin').textContent = `${record ? `历史快照 #${record.id}` : '本次计算'} · ${result.symbol} · ${timeText(asOf, true)} 北京时间 · ${fingerprint.slice(0, 12)}`;
    get('fingerprint').textContent = `计算方法：${result.method} · 程序版本：${result.build.version} · 实验指纹：${fingerprint}`;
    get('save').disabled = !canSave();
    const costs = result.funding === 'observed' ? '按观测计资金费' : '不计资金费';
    get('status').textContent = `${result.symbol} · ${frame} · ${strategies[strategy]} · ${modes[mode]} · ${costs}　收盘覆盖 ${count(bars)} / ${count(expected)} 根　缺失 ${count(missing)} 根`;
    get('warnings').replaceChildren(...warnings.map(text => element('p', text, 'study-warning')));
    for (const [key, title] of Object.entries(ranges)) {
      const p = result[key];
      const heading = element('div', null, 'panel-heading');
      heading.append(element('h2', title), element('time', `${time(p.start)} 至 ${time(p.end)}`));
      const grid = element('dl');
      for (const [label, value, cls] of [
        ['净收益', percent(p.netPct), side(p.netPct)], ['毛收益', percent(p.grossPct), side(p.grossPct)],
        ['最大回撤', pct(p.drawdownPct), p.drawdownPct > 0 ? 'down' : ''], ['同窗做多', percent(p.benchmarkPct), side(p.benchmarkPct)],
        ['胜率', pct(p.winPct)], ['盈利 / 交易', `${count(p.wins)} / ${count(p.count)}`]
      ]) {
        const field = element('div');
        field.append(element('dt', label), element('dd', value, cls));
        grid.append(field);
      }
      const text = `收盘 ${count(p.bars)} / ${count(p.expected)} 根 · ${count(p.segments)} 个连续区间` +
        (mode === 'asof' ? ` · 缺接收凭据跳过 ${count(p.skipped)} / ${count(p.candidates)} 个候选窗口` : '');
      get(key).replaceChildren(heading, grid, element('p', p.count ? text : `${text} · 暂无完整交易`, 'note'));
    }
    walk();
    get('result').hidden = false;
    detail();
    byId('lab').dataset.ready = 'true';
  }

  function table(key, labels, rows, empty) {
    const grid = element('table');
    for (const [part, tag, items] of [['thead','th',[labels]], ['tbody','td',rows]]) {
      const block = element(part);
      for (const fields of items) {
        const row = element('tr');
        for (const [index, value] of fields.entries()) {
          const cell = element(tag);
          if (tag === 'td') cell.dataset.label = labels[index];
          else cell.scope = 'col';
          cell.append(value);
          row.append(cell);
        }
        block.append(row);
      }
      grid.append(block);
    }
    get(key).replaceChildren(rows.length ? grid : element('p', empty, 'placeholder'));
    get(key).scrollTo(0, 0);
  }

  function paired(primary, secondary) {
    const pair = element('span', null, 'lab-pair');
    pair.append(primary, element('small', secondary));
    return pair;
  }

  function walk() {
    const window = p => paired(time(p.start), `至 ${time(p.end)}`);
    table('walk', ['轮次','训练时间','训练笔数','训练净收益','训练回撤','验证时间','验证笔数','验证净收益','验证回撤'],
      result.walkForward.map(({train, test}, i) => [
        `第 ${i+1} 轮`, window(train), count(train.count), signed(train.netPct), pct(train.drawdownPct),
        window(test), count(test.count), signed(test.netPct), pct(test.drawdownPct)
      ]), '当前区间过短，无法进行滚动验证。');
  }

  function risk(p) {
    const r = p.risk, f = r.funding;
    const fields = [
      ['最大 MAE', pct(r.maxMaePct)], ['最大 MFE', pct(r.maxMfePct)], ['持仓回撤', pct(r.intratradeDrawdownPct)],
      ['最长连亏 · 笔', count(r.maxLossStreak)], ['利润因子', ratio(r.profitFactor)], ['夏普', ratio(r.sharpe)],
      ['索提诺', ratio(r.sortino)], ['资金费 / 本金', percent(f.costPct, 4)]
    ];
    get('risk').replaceChildren(...fields.map(([label, value]) => {
      const field = element('div');
      field.append(element('dt', label), element('dd', value));
      return field;
    }));
    const funding = get('funding-note');
    funding.replaceChildren(element('strong', `资金费 · ${fundingStates[f.state]}`));
    if (f.state !== 'off') {
      funding.append(element('span', `已计入 ${count(f.applied)} / ${count(f.observed)} 条 · 缺标记价 ${count(f.missingMark)} · 无效 ${count(f.invalid)} · ${count(f.unknownTrades)} 笔交易无可用结算。未观测不等于零。`));
    }
    funding.classList.toggle('lab-incomplete', f.state === 'partial' || f.state === 'unknown');
    table('regimes', ['信号行情','盈利 / 交易','胜率','平均每笔','净贡献'], r.regimes.map(row => [
      row.name, `${count(row.wins)} / ${count(row.count)}`, pct(row.winPct), signed(row.meanPct), signed(row.netPct)
    ]), '此段暂无交易，无法按行情分组。');
  }

  function factors(p) {
    const warehouse = p.warehouse;
    const span = ({count:n, first, last}) => n ? `${n}/${p.expected} 根（${time(first)} 至 ${time(last)}）` : '无归档观测';
    get('coverage-note').textContent = !warehouse ? '旧实验未记录归档覆盖。' :
      `${result.warehouseState === 'idle' ? '已索引当前归档' : '归档索引未完成，数据可能不全'} · 盘口 ${span(warehouse.depth)} · 强平 ${span(warehouse.force)}。仅统计有观测的时间格；缺桶、未观测或接收晚于入场均可能导致无有效样本。强平为公开快照，非市场总量。`;
    get('forward').textContent = `${count(p.candidates)} 个候选窗口 · 前瞻 ${result.hold} 根 · ${result.frame}`;
    table('factors', ['因子','有效样本','覆盖率','IC','方向信号','命中率'], [...p.factors, ...p.extraFactors].map(row => {
      const ic = element('span', ratio(row.ic), `lab-ic ${side(row.ic)}`);
      if (Number.isFinite(row.ic)) ic.style.setProperty('--magnitude', `${Math.abs(row.ic)*50}%`);
      const coverage = element('span', p.candidates ? pct(100*row.n/p.candidates) : '—', 'lab-coverage');
      if (p.candidates) coverage.style.setProperty('--coverage', `${100*row.n/p.candidates}%`);
      return [row.name, count(row.n), coverage, ic, count(row.signals), pct(row.hitPct)];
    }), '没有足够的连续 K 线来评估因子。');
  }

  function detail() {
    const p = result[sample];
    for (const button of get('samples').children) button.setAttribute('aria-pressed', button.dataset.sample === sample);
    get('focus-note').textContent = `${ranges[sample]} · ${time(p.start)} 至 ${time(p.end)}`;
    risk(p);
    factors(p);
    get('count').textContent = `最近 ${p.trades.length} / ${count(p.count)} 笔`;
    const asof = result.mode === 'asof';
    table('trades', [asof ? '信号收盘 / 已知时间' : '信号收盘','方向 / 行情','入场时间 / 价格','出场时间 / 价格',
      '毛收益','资金费','净收益','MAE / MFE','持仓回撤'], p.trades.map(row => [
        asof ? paired(precise(row.signalMs), precise(row.knownMs)) : timeText(row.signalMs, true),
        paired(row.side === 'long' ? element('span','多','up') : element('span','空','down'), row.regime),
        paired(timeText(row.entryMs, true), fillPrice(row.entry)), paired(timeText(row.exitMs, true), fillPrice(row.exit)),
        signed(row.grossPct), paired(percent(row.fundingPct, 4), row.fundingApplied ? `${fundingStates[row.fundingState]} · ${count(row.fundingApplied)} 条` : fundingStates[row.fundingState]),
        signed(row.netPct), paired(pct(row.maePct), pct(row.mfePct)), pct(row.intratradeDrawdownPct)
      ]), '此段暂无完整交易，可尝试扩大回测区间。');
    equity(p);
  }

  function equity(p) {
    const points = p.equity, root = get('equity');
    root.replaceChildren();
    get('legend').replaceChildren();
    get('stamp').textContent = '';
    get('curve-note').textContent = '';
    if (!points.length) {
      root.append(element('p', '无已结算交易，不绘制收益或回撤。', 'placeholder'));
      return;
    }
    const sampled = points.length < p.count+1;
    get('curve-note').textContent = `${sampled ? `交易较多，曲线抽样至 ${points.length} 点，统计仍用全部交易。` : ''}上图为平仓后累计收益，下图为距已实现峰值的回撤幅度；指针或 ← → 查看结算点。`;
    const values = points.flatMap(row => [row.netPct, row.benchmarkPct]);
    const low = Math.min(...values), high = Math.max(...values);
    const padding = (high-low)*.08 || .1;
    const a = low-padding, b = high+padding;
    const x = t => 1000*(t-p.start)/(p.end-p.start);
    const y = value => 210*(b-value)/(b-a);
    const dd = value => 230+60*value/(p.drawdownPct || 1);
    const area = element('div', null, 'lab-grid');
    area.tabIndex = 0;
    area.setAttribute('aria-label', '累计收益与回撤，按左右键切换结算点');
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 1000 300');
    svg.setAttribute('preserveAspectRatio', 'none');
    area.append(svg);
    const path = (d, cls) => {
      const node = document.createElementNS(svg.namespaceURI, 'path');
      node.setAttribute('class', cls);
      node.setAttribute('d', d);
      svg.append(node);
    };
    const label = (top, text) => {
      const node = element('span', text, 'lab-tick');
      node.style.top = `${top/3}%`;
      area.append(node);
    };
    for (let i = 0; i < 5; i++) {
      const value = b-(b-a)*i/4;
      path(`M0 ${y(value)} H1000 M${i*250} 0 V290`, 'lab-line');
      label(y(value), pct(value));
    }
    path(`M0 ${y(0)} H1000 M0 230 H1000`, 'lab-zero');
    label(230, '回撤 0%');
    if (p.drawdownPct) label(290, pct(p.drawdownPct));
    function trace(key, height) {
      // Full resolution is a step function. With a decimated curve the line
      // merely joins the retained points; don't invent intermediate closes.
      return points.map((row, ix) => `${ix ? sampled ? 'L' : 'H' : 'M'}${x(row.t)}${ix && !sampled ? 'V' : ' '}${height(row[key])}`).join(' ');
    }
    path(`${trace('drawdownPct', dd)} V230 Z`, 'lab-drawdown');
    path(trace('netPct', y), 'lab-net');
    path(trace('benchmarkPct', y), 'lab-base');
    const marker = element('i', null, 'lab-marker');
    area.append(marker);
    const axis = element('div', null, 'lab-axis');
    for (let i = 0; i <= 4; i++) {
      const stamp = timeText(p.start+(p.end-p.start)*i/4);
      axis.append(element('span', stamp.slice(0, 11)));
    }
    root.append(area, axis);
    let cursor;
    function inspect(index) {
      cursor = Math.max(0, Math.min(points.length-1, index));
      const point = points[cursor];
      marker.style.left = `${x(point.t)/10}%`;
      get('stamp').textContent = `${timeText(point.t, true)} UTC+8`;
      get('legend').replaceChildren(element('span', `净收益 ${percent(point.netPct)}`, 'lab-net'),
        element('span', `同窗做多 ${percent(point.benchmarkPct)}`, 'lab-base'),
        element('span', `回撤 ${pct(point.drawdownPct)}`, 'lab-drawdown'));
    }
    area.onpointermove = area.onpointerdown = event => {
      const rect = area.getBoundingClientRect();
      const stamp = p.start+(p.end-p.start)*(event.clientX-rect.left)/rect.width;
      let nearest = 0;
      points.forEach((point, i) => {
        if (Math.abs(point.t-stamp) < Math.abs(points[nearest].t-stamp)) nearest = i;
      });
      if (nearest !== cursor) inspect(nearest);
    };
    area.onkeydown = event => {
      const targets = { ArrowLeft:cursor-1, ArrowRight:cursor+1, Home:0, End:points.length-1 };
      if (!Object.hasOwn(targets, event.key)) return;
      event.preventDefault();
      inspect(targets[event.key]);
    };
    inspect(points.length-1);
  }
  // SVG geometry is relative, and its theme colours come from CSS variables.
  return { open, close };
})();
