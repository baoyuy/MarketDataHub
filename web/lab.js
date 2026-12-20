'use strict';

// The lab is deliberately independent of the live quote and forecast ledger.
// Only a fresh visit, symbol change or explicit submit starts a simulation.
window.Lab = (() => {
  const get = key => byId(`lab-${key}`);
  const ranges = {train:'样本内', test:'样本外'};
  const strategies = {trend:'趋势跟随', reversal:'均值反转'};
  const pct = n => Number.isFinite(n) ? `${n.toFixed(2)}%` : '—';
  const signed = n => element('span', percent(n, 4), side(n));
  const fillPrice = n => n.toLocaleString('en-US', {maximumSignificantDigits:15});
  const date = ms => new Date(ms).toISOString().slice(0, 10);
  const time = ms => timeText(ms, true).slice(0, 16);
  const count = n => price(n, 0);
  let symbol, task, result, sample = 'test';

  function init() {
    byId('lab').innerHTML = `
      <form id="lab-form" class="panel">
        <div class="panel-heading"><h2>历史策略回测</h2><span class="tag">只读模拟 · 不计入预测核验</span></div>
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
            <label>单边费率 · bp<input id="lab-fee" name="fee" type="number" min="0" max="100" step="0.01" required value="4" inputmode="decimal"></label>
            <label>单边滑点 · bp<input id="lab-slippage" name="slippage" type="number" min="0" max="100" step="0.01" required value="2" inputmode="decimal"></label>
            <label>样本外占比<select id="lab-oos" name="oos"><option value="20">20%</option><option value="30" selected>30%</option><option value="40">40%</option><option value="50">50%</option></select></label>
            <button type="submit" id="lab-run" class="primary-button">运行回测</button>
          </div>
        </div>
        <p class="note" id="lab-assumptions"></p>
      </form>
      <p id="lab-status" role="status"></p>
      <div id="lab-result" hidden>
        <div id="lab-warnings"></div>
        <div class="lab-split"><article class="panel" id="lab-train"></article><article class="panel" id="lab-test"></article></div>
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
            <div class="panel-heading"><h2>因子有效性</h2><span class="tag" id="lab-forward"></span></div>
            <div id="lab-factors" class="table-wrap"></div>
            <p class="note">IC 是因子与后续毛涨跌幅的相关系数，至少 6 对有效观测且双方均有波动才计算。命中率只看非零因子的方向，未来走平算未命中。因子测试独立于所选策略。</p>
          </article>
        </div>
        <article class="panel">
          <div class="panel-heading"><h2>模拟交易明细</h2><span id="lab-count" class="tag"></span></div>
          <div id="lab-trades" class="table-wrap"></div>
          <p class="note">北京时间 · 入场、出场为原始开收价，净收益扣除了进出两侧各自成交金额对应的手续费与滑点。不含资金费、杠杆、强平或真实撮合影响。</p>
        </article>
        <details class="panel lab-method"><summary>计算口径与使用限制</summary>
          <p>数据为当前库内已收盘的合约 K 线，可能含后续修订。按时间切分，不随机打乱；样本内和样本外分别从零收益起算，不自动选择最优参数。反复根据样本外结果调参，会削弱其独立性。</p>
          <p>以收盘价相对 6 根前的变化方向为信号，走平则本轮跳过。按设定持有根数间隔评估；下一根开盘入场，持有到期收盘出场。缺口与切分处不跨段持仓。基准在相同交易窗口始终做多，扣费口径相同。</p>
          <p>每笔净收益 = 方向 ×（平仓价 / 开仓价 − 1）−（1 + 平仓价 / 开仓价）×（单边费率 + 单边滑点）/ 10,000。收益按平仓复利计算，最大回撤仅按已实现权益计算，未体现持仓期间波动。</p>
          <p>因子比较不重叠的前瞻区间。收盘位置为（2 × 收盘 − 最高 − 最低）/（最高 − 最低），带方向量比为当根成交额相对前 6 根均额的倍数乘以实体方向。样本少时，方向命中和相关性都可能不稳定。</p>
        </details>
      </div>`;
    const today = Date.now();
    get('start').max = get('end').max = get('end').value = date(today);
    get('start').value = date(today-6*86400000);
    get('form').oninput = () => {
      const custom = get('range').value === 'custom';
      for (const key of ['days','start','end']) {
        get(key).disabled = key === 'days' ? custom : !custom;
        get(key).parentElement.hidden = get(key).disabled;
      }
      invalidate('参数已更改，请重新运行回测。');
      explain();
    };
    get('form').onsubmit = event => { event.preventDefault(); run(); };
    get('samples').onclick = event => {
      const key = event.target.closest('button')?.dataset.sample;
      if (result && key && key !== sample) { sample = key; detail(); }
    };
    explain();
  }

  function explain() {
    const action = get('strategy').value === 'trend' ? '顺势' : '反向';
    get('assumptions').textContent = `按 6 根收盘动量${action}，下一根开盘入场。1 bp = 0.01%，进出两侧均计费。按时间留出末段验证，图表和明细使用北京时间。`;
  }

  function invalidate(text) {
    task?.abort();
    result = task = null;
    delete byId('lab').dataset.ready;
    get('result').hidden = true;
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
    const timeout = setTimeout(() => controller.abort(), 20000);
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
    if (get('form')) invalidate('');
  }

  function show() {
    const {symbol, frame, strategy, bars, expected, missing, warnings} = result;
    get('status').textContent = `${symbol} · ${frame} · ${strategies[strategy]}　收盘覆盖 ${count(bars)} / ${count(expected)} 根　缺失 ${count(missing)} 根`;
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
      const text = `收盘 ${count(p.bars)} / ${count(p.expected)} 根 · ${count(p.segments)} 个连续区间`;
      get(key).replaceChildren(heading, grid, element('p', p.count ? text : `${text} · 暂无完整交易`, 'note'));
    }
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
        for (const value of fields) {
          const cell = element(tag);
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

  function detail() {
    const p = result[sample];
    for (const button of get('samples').children) button.setAttribute('aria-pressed', button.dataset.sample === sample);
    get('focus-note').textContent = `${ranges[sample]} · ${time(p.start)} 至 ${time(p.end)}`;
    get('forward').textContent = `前瞻 ${result.hold} 根 · ${result.frame}`;
    table('factors', ['因子','样本','IC','方向信号','命中率'], p.factors.map(row => {
      const ic = element('span', Number.isFinite(row.ic) ? row.ic.toFixed(3) : '—', `lab-ic ${side(row.ic)}`);
      if (Number.isFinite(row.ic)) ic.style.setProperty('--magnitude', `${Math.abs(row.ic)*50}%`);
      return [row.name, count(row.n), ic, count(row.signals), pct(row.hitPct)];
    }), '没有足够的连续 K 线来评估因子。');
    get('count').textContent = `最近 ${p.trades.length} / ${count(p.count)} 笔`;
    table('trades', ['信号收盘','方向','入场时间','出场时间','开仓价','平仓价','毛收益','净收益'], p.trades.map(row => [
      timeText(row.signalMs, true), row.side === 'long' ? element('span','多','up') : element('span','空','down'),
      timeText(row.entryMs, true), timeText(row.exitMs, true), fillPrice(row.entry), fillPrice(row.exit), signed(row.grossPct), signed(row.netPct)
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
