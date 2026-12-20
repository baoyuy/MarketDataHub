'use strict';

window.Replay = (() => {
  const names = { trend:'趋势', structure:'结构', flow:'合约主动流', spot:'现货主动流', oi:'持仓',
    momentum:'动量', levels:'支撑与阻力', crowding:'拥挤度', analogs:'相似样本' };
  const id = name => byId(`replay-${name}`);
  const quote = n => n == null ? '缺失' : Number(n).toLocaleString('en-US', {maximumSignificantDigits:12});
  const signed = n => n == null ? '—' : `${n > 0 ? '+' : ''}${Number(n).toFixed(4)}`;
  let current, timer, playing, task, base, view;

  function init(node) {
    node.setAttribute('aria-labelledby', 'replay-title');
    node.innerHTML = `
      <div class="panel-heading"><h2 id="replay-title">预测回放</h2><button id="replay-close" class="icon-button" aria-label="关闭回放" autofocus></button></div>
      <p class="placeholder" id="replay-loading" role="status"></p>
      <div id="replay-content" hidden>
        <div id="replay-header"></div><p class="muted" id="replay-clock"></p>
        <div class="rp-chart">
          <div class="rp-now"><strong id="replay-quote"></strong><time id="replay-time"></time></div>
          <svg role="img" id="replay-plot" viewBox="0 0 720 165" preserveAspectRatio="none" aria-label="截至回放进度的价格路径"></svg>
          <div id="replay-legend"></div>
        </div>
        <div class="rp-controls">
          <div><input id="replay-slider" type="range" min="0" step="1" aria-label="回放进度"><output for="replay-slider" id="replay-position"></output></div>
          <div><button id="replay-play">播放</button><button id="replay-next">下一步</button>
            <select id="replay-speed" aria-label="每秒播放步数"><option value="1">1×</option><option value="2">2×</option><option value="5">5×</option></select>
            <button id="replay-reset">回到发布</button><button id="replay-reveal">揭晓结果</button></div>
        </div>
        <p id="replay-error" class="down" role="alert" hidden></p>
        <div id="replay-result" role="status" hidden></div>
        <p class="muted" id="replay-context"></p><p class="muted">发布后展示当前库中已收盘的 5m 价格，可能含后续修订。缺口留空，最终以锁定核验报告为准。</p>
        <div class="rp-heading"><h2>发布时的因子</h2><span class="muted">因子分值 · 权重</span></div>
        <div id="replay-factors"></div>
      </div>`;
    id('close').append(icon('close'));
    id('close').onclick = close;
    node.oncancel = e => { e.preventDefault(); close(); };
    id('slider').oninput = e => seek(Number(e.target.value));
    id('next').onclick = () => seek(view.step+1);
    id('reveal').onclick = () => seek(base.steps);
    id('reset').onclick = () => seek(0);
    id('play').onclick = () => {
      if (playing) return pause();
      playing = true;
      id('play').textContent = '暂停';
      seek(view.step === base.steps ? 0 : view.step+1, true);
    };
    document.addEventListener('visibilitychange', () => { if (document.hidden && playing) pause(); });
  }

  function evidence() {
    id('header').replaceChildren(...[['发布判断',base.direction],['规则估计',`${base.confidence}%`],
      ['方向分', signed(base.score)],['发布基准价',quote(base.price)]].map(([title, value]) => {
      const box = element('div');
      box.append(element('span', title, 'muted'), element('strong', value));
      return box;
    }));
    id('clock').textContent = `${timeText(base.snapshotMs,true)} 发布 → ${timeText(base.dueMs,true)} 到期 · 北京时间 · ${base.stage} · ${base.version}`;
    id('context').textContent = base.context.length
      ? '蓝线为同一时刻原始快照中的最近 12 根 5m 收盘；圆点为发布基准价。'
      : '未找到匹配的原始行情快照。发布时仅展示正式预测中已锁定的价格、区间与因子。';
    id('factors').replaceChildren(...base.factors.map(({key, value, weight}) => {
      const row = element('div');
      const bar = element('div', null, 'rp-scale');
      const fill = element('span', null, side(value));
      fill.style.width = `${50*Math.abs(value || 0)}%`;
      bar.append(fill);
      row.append(element('span', names[key] || key), bar, element('b', signed(value), side(value)), element('small', `${weight}%`));
      return row;
    }));
  }

  function draw() {
    const graph = id('plot');
    graph.replaceChildren();
    function shape(tag, attrs) {
      const item = document.createElementNS('http://www.w3.org/2000/svg', tag);
      for (const [key, value] of Object.entries(attrs)) item.setAttribute(key, value);
      graph.append(item);
    }
    const issue = {t:base.snapshotMs, close:base.price};
    const shown = [...base.context, issue, ...view.points];
    const last = shown.at(-1);
    const prices = [base.lower, base.upper, ...shown.map(p => p.close).filter(Number.isFinite)];
    const lo = Math.min(...prices), hi = Math.max(...prices);
    const x = t => last.t === shown[0].t ? 360 : 9 + 702*(t-shown[0].t)/(last.t-shown[0].t);
    const y = v => 12 + 141*(hi-v)/(hi-lo);
    shape('rect', {x:0, width:720, y:y(base.upper), height:y(base.lower)-y(base.upper), fill:'var(--blue)', opacity:.075});
    for (const v of [base.lower, base.upper]) {
      shape('line', {x1:0, y1:y(v), x2:720, y2:y(v), stroke:'var(--blue)', 'stroke-dasharray':'5 5', opacity:.65});
    }
    shape('line', {x1:x(issue.t), x2:x(issue.t), y1:0, y2:165, stroke:'var(--amber)', 'stroke-dasharray':'3 4'});
    let prior;
    for (const point of shown) {
      const color = point.t <= issue.t ? 'var(--blue)' : 'var(--accent)';
      if (point.close != null) {
        if (prior?.close != null && point !== issue) {
          shape('line', {x1:x(prior.t), y1:y(prior.close), x2:x(point.t), y2:y(point.close), stroke:color,
            'stroke-width':2, 'vector-effect':'non-scaling-stroke'});
        }
        shape('circle', {cx:x(point.t), cy:y(point.close), r:point === issue || point === last ? 4.8 : 2.5,
          fill:point === issue ? 'var(--amber)' : color});
      }
      prior = point;
    }
    const gaps = view.points.filter(p => p.close == null).length;
    id('quote').textContent = `${view.step ? '5m 收盘' : '发布基准'}  ${quote(last.close)}`;
    id('time').textContent = timeText(last.t,true);
    id('legend').textContent = `锁定震荡区间 ${quote(base.lower)} – ${quote(base.upper)}${gaps ? ` · 已回放区间缺 ${gaps} 根` : ''}`;
    id('slider').value = view.step;
    id('position').textContent = `${view.step} / ${base.steps}`;
    id('next').disabled = id('reveal').disabled = view.step === base.steps;
    const result = id('result');
    result.replaceChildren();
    result.hidden = !view.result;
    if (view.result) {
      const {actual, correct, close, review} = view.result;
      result.append(element('strong', `${correct ? '命中' : '未命中'} · 实际${actual} · 核验收盘 ${quote(close)}`, correct ? 'up' : 'down'));
      if (last.close !== close) result.append(element('p', last.close == null ? '数据库缺少到期收盘，核验报告仍可复核。' : '当前库到期价与核验报告不一致，未重算正式成绩。'));
      if (review) result.append(element('p', review));
    }
    byId('replay').dataset.step = String(view.step);
  }

  function pause() {
    clearTimeout(timer);
    task?.abort();
    playing = false;
    id('play').textContent = '播放';
    if (view) id('slider').value = view.step;
  }

  async function seek(step, auto = false) {
    if (!auto) pause();
    task?.abort();
    const {signal} = task = new AbortController();
    const dialog = byId('replay');
    id('error').hidden = true;
    // Rewind the visible portion synchronously: never leave the final result or
    // a chart scaled by future prices on screen during a backwards request.
    if (view && step < view.step) {
      view = {step, points:view.points.slice(0,step)};
      draw();
      if (!auto) return;
    }
    try {
      const params = new URLSearchParams({...current, step});
      const next = await request(`/api/replay?${params}`, signal);
      if (signal.aborted || !dialog.open) return;
      if (!base) {
        base = next;
        id('slider').max = base.steps;
        evidence();
      }
      if (next.dueMs !== base.dueMs || next.step !== step) throw new Error('复盘窗口变动');
      view = next;
      draw();
      id('loading').hidden = true;
      id('content').hidden = false;
      if (playing && step < base.steps) {
        timer = setTimeout(() => seek(step+1,true), 1000/Number(id('speed').value));
      } else pause();
    } catch {
      if (signal.aborted) return;
      pause();
      const message = view ? id('error') : id('loading');
      message.textContent = '回放读取失败，请核对正式预测与核验记录，或稍后重试。';
      message.hidden = false;
    }
  }

  function close() {
    const dialog = byId('replay');
    if (!dialog?.open) return;
    pause();
    dialog.close();
    delete dialog.dataset.step;
    base = view = current = null;
    id('plot').replaceChildren();
    id('result').replaceChildren();
    id('result').hidden = id('content').hidden = true;
  }

  function open(symbol, unit, snapshotMs) {
    const dialog = byId('replay');
    if (!id('close')) init(dialog);
    close();
    current = {symbol, unit, snapshotMs};
    id('title').textContent = `${symbol} · ${unit} 预测回放`;
    id('loading').textContent = '正在读取锁定预测…';
    id('loading').hidden = false;
    dialog.showModal();
    dialog.scrollTop = 0;
    return seek(0);
  }
  return {open, close};
})();
