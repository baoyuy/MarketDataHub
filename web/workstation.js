'use strict';

// One canvas, one exact 5m lattice. A missing sample must interrupt the stroke,
// even if another pane has a valid observation at that time.
window.Workstation = (() => {
  const key = 'mdh.workstation.v1';
  const panes = { volume: '成交额', oi: '持仓量', cvd: 'CVD', funding: '结算费率', ratio: '大户持仓比',
    liquidation: '爆仓', basis: '基差', depth: '盘口热力' };
  const fields = { volume: ['volume'], oi: ['oi'], cvd: ['cvd'], funding: ['funding'], ratio: ['ratio'],
    liquidation: ['long', 'short'], basis: ['basis'], depth: ['bid', 'ask'] };
  const colors = ['accent', 'blue', 'amber', 'violet', 'down', 'secondary'];
  const defaults = ['volume', 'oi', 'cvd', 'depth'];
  const prefs = { hours: 4, mode: 'chart', panes: defaults, pairs: [] };
  try {
    const saved = JSON.parse(localStorage.getItem(key));
    if ([1, 4, 12, 24].includes(saved?.hours)) prefs.hours = saved.hours;
    if (saved?.mode === 'compare') prefs.mode = 'compare';
    if (Array.isArray(saved?.panes)) prefs.panes = Object.keys(panes).filter(k => saved.panes.includes(k));
    if (Array.isArray(saved?.pairs)) prefs.pairs = saved.pairs.slice(0, 6);
  } catch { /* Storage is optional. */ }

  let symbol, universe, model, task, observer, index, requestKey, hostSignal, cursor;
  let span, first;
  const finite = Number.isFinite;
  const money = n => !finite(n) ? '—' : price(n, Math.min(14, Math.max(2, 6-Math.floor(Math.log10(Math.abs(n) || 1)))));
  const pct = n => percent(n, 4);
  const time = t => timeText(t).slice(0, 11);
  function save() {
    try { localStorage.setItem(key, JSON.stringify(prefs)); } catch { /* Keep in memory. */ }
  }
  function buttons(id, attr, entries) {
    const root = byId(id);
    root.replaceChildren(...Object.entries(entries).map(([k, title]) => {
      const button = element('button', title);
      button.dataset[attr] = k;
      return button;
    }));
  }
  function sync() {
    const compare = prefs.mode === 'compare';
    for (const [id, attr, active] of [['ws-modes', 'mode', [prefs.mode]], ['ws-hours', 'hours', [String(prefs.hours)]],
      ['ws-panes', 'pane', prefs.panes], ['ws-pairs', 'pair', prefs.pairs]]) {
      for (const b of byId(id).children) {
        const selected = active.includes(b.dataset[attr]);
        b.setAttribute('aria-pressed', String(selected));
        b.disabled = attr === 'pair' && (selected ? prefs.pairs.length === 1 : prefs.pairs.length === 6);
      }
    }
    byId('ws-pair-tools').hidden = !compare;
    byId('ws-pane-tools').hidden = compare;
    byId('ws-caption').textContent = compare ? '同起点收益率 · 窗口开盘为 0%' : `${symbol} · 5m 已收盘`;
    byId('ws-ranking').hidden = !compare;
    byId('ws-method').textContent = compare
      ? '同一窗口首柱开盘为基准，OI 取首尾时点。净流按完整窗口计算，量比为末根成交额 ÷ 此前 12 根均额。BTC 相关需至少 6 对同时间相邻收盘收益；相对强度为收益差（百分点）。费率显示近 24h 最近一次结算。'
      : '北京时间 · 横轴为 5m 收盘边界。CVD 按合约主动净成交额累计，遇缺口重置。基差取同名现货同刻收盘。结算显示实际发生费率；强平为已观测的成交快照。盘口取窗口末次前十档摘要，热力条按买卖侧挂单金额深浅着色。';
  }
  function initialize(root) {
    root.innerHTML = `<div class="desk-controls"><div id="ws-modes" class="switch" aria-label="工作台模式"></div>
        <div id="ws-hours" class="switch" aria-label="观察范围"></div></div>
      <div id="ws-pane-tools" class="ws-controls"><span>副图</span><div id="ws-panes"></div>
        <button id="ws-all">全部</button><button id="ws-reset">默认</button></div>
      <div id="ws-pair-tools" class="ws-controls"><span>合约 · 最多 6 个</span><div id="ws-pairs"></div></div>
      <p id="ws-loading" class="placeholder" role="status">正在读取联动数据…</p>
      <div id="ws-content" hidden>
        <article class="panel"><div class="panel-heading"><h2 id="ws-caption"></h2><time id="ws-stamp"></time></div>
          <div id="ws-values"></div><div id="ws-plot" tabindex="0" aria-label="联动图，移动指针或按左右键检查同一时刻的各项读数">
            <canvas></canvas><div id="ws-marker" hidden></div></div>
          <div id="ws-book" hidden><div id="ws-book-caption"></div><div id="ws-levels"></div></div>
          <div class="ws-foot"><span>指针或 ← → 联动查看</span>
            <div><button id="ws-zoom-in" aria-label="联动放大">＋</button><button id="ws-zoom-out" aria-label="联动缩小">−</button>
            <input type="range" id="ws-range" aria-label="联动平移图表" min="0" value="0" hidden>
            <button id="ws-latest">回到最新</button></div></div>
        </article>
        <div id="ws-ranking" class="panel table-wrap"><table><thead><tr>
          <th>合约</th><th>窗口涨跌</th><th>相对 BTC</th><th>持仓变化</th><th>主动净流 / USDT</th><th>结算费率 · 时间</th>
          <th>量比</th><th>BTC 相关 · 样本</th><th>收盘覆盖</th></tr></thead><tbody></tbody></table></div>
        <p id="ws-notice" class="study-warning"></p><p id="ws-method" class="note"></p>
      </div>`;
    buttons('ws-modes', 'mode', { chart: '多图联动', compare: '多币对比' });
    buttons('ws-hours', 'hours', { 1: '1H', 4: '4H', 12: '12H', 24: '24H' });
    buttons('ws-panes', 'pane', panes);
    root.addEventListener('click', e => {
      const button = e.target.closest('button');
      if (!button || button.disabled) return;
      const { mode, hours, pair, pane } = button.dataset;
      if (button.id === 'ws-latest') { cursor = first = null; draw(); return; }
      if (button.id === 'ws-zoom-in' || button.id === 'ws-zoom-out') {
        const size = index.rows.length;
        span = button.id === 'ws-zoom-in' ? Math.max(12, size/2) : Math.min(model.points.length, size*2);
        const at = model.points.findIndex(p => p.t === cursor);
        first = at < 0 ? null : model.points[Math.max(0, at-Math.floor(span/2))].t;
        draw(); return;
      }
      if (pane || ['ws-all', 'ws-reset'].includes(button.id)) {
        prefs.panes = pane ? Object.keys(panes).filter(k => prefs.panes.includes(k) !== (k === pane)) :
          button.id === 'ws-all' ? Object.keys(panes) : defaults;
        save(); sync(); draw(); return;
      }
      if (mode) prefs.mode = mode;
      if (hours) prefs.hours = Number(hours);
      if (pair) prefs.pairs = prefs.pairs.includes(pair) ? prefs.pairs.filter(s => s !== pair) : [...prefs.pairs, pair];
      save(); load();
    });
    byId('ws-range').oninput = e => {
      first = model.points[Number(e.target.value)].t;
      cursor = null; draw();
    };
    const plot = byId('ws-plot');
    const move = e => {
      if (!model) return;
      const pos = e.clientX - plot.getBoundingClientRect().left;
      const t = index.rows[Math.max(0, Math.min(index.rows.length-1, Math.floor((pos-index.left)/index.width)))].t;
      if (cursor === t) return;
      cursor = t;
      inspect();
    };
    plot.addEventListener('pointermove', move);
    plot.addEventListener('pointerdown', move);
    plot.addEventListener('keydown', e => {
      if (!model || !['ArrowLeft','ArrowRight','Home','End'].includes(e.key)) return;
      e.preventDefault();
      const rows = index.rows;
      const ix = rows.findIndex(p => p.t === cursor);
      const i = (ix < 0 ? rows.length-1 : ix)+(e.key === 'ArrowLeft' ? -1 : 1);
      cursor = e.key === 'End' ? null : rows[e.key === 'Home' ? 0 : Math.max(0, Math.min(i, rows.length-1))].t;
      inspect();
    });
    observer = new ResizeObserver(() => draw());
  }

  function inspect() {
    if (!model || !index) return;
    const ix = index.rows.findIndex(p => p.t === cursor);
    const point = index.rows[ix] || index.rows.at(-1);
    const marker = byId('ws-marker');
    marker.hidden = ix < 0;
    if (ix >= 0) marker.style.left = `${index.left+(ix+.5)*index.width}px`;
    else cursor = null;
    byId('ws-stamp').textContent = `${ix < 0 ? '末点' : '定位'}  ${time(point.t)} UTC+8`;
    const items = [];
    function read(label, amount, tone, title) {
      const span = element('span', label+' ');
      const value = element('b', amount);
      if (tone) value.style.color = `var(--${tone})`;
      span.append(value);
      if (title) span.title = title;
      items.push(span);
    }
    if (model.pairs) model.pairs.forEach((p, i) => read(p.symbol, pct(point[p.symbol]), colors[i]));
    else {
      for (const [k, name] of [['open','开'],['high','高'],['low','低'],['close','收']]) {
        read(name, money(point[k]), side(point.close-point.open));
      }
      for (const pane of prefs.panes) {
        const [a, b] = fields[pane];
        if (b) {
          const isBook = pane === 'depth';
          const label = isBook ? '挂单 买 / 卖' : '强平 多 / 空';
          read(label, `${compact(point[a])} / ${compact(point[b])}`, null, isBook ? timeText(point.depthTime) : null);
        } else {
          const value = point[a];
          const f = a === 'basis' || a === 'funding' ? pct : a === 'ratio' ? x => price(x, 3) : compact;
          read(panes[pane], f(value), ['basis','cvd','funding'].includes(a) ? side(value) : '',
            a === 'funding' ? timeText(point.fundingTime) : null);
        }
      }
    }
    byId('ws-values').replaceChildren(...items);
    byId('ws-book').hidden = Boolean(model.pairs) || !prefs.panes.includes('depth');
    if (!byId('ws-book').hidden) {
      const book = point.book;
      byId('ws-book-caption').textContent = book ? `20 档热力快照 · ${timeText(book.t)} · 由买到卖，颜色越深金额越大` :
        '当前时段无 20 档快照 · 仅保留近 30 分钟实采盘口';
      const levels = book ? [...book.bids.slice().reverse(), ...book.asks] : [];
      const peak = Math.max(0, ...levels.map(([p, q]) => p*q));
      byId('ws-levels').replaceChildren(...levels.map(([p, q], i) => {
        const bid = i < book.bids.length;
        const block = element('span', null, bid ? 'up' : 'down');
        block.title = `${bid ? '买' : '卖'} ${money(p)} × ${q} = ${compact(p*q)} USDT`;
        block.style.opacity = .12 + .88*p*q/peak;
        return block;
      }));
    }
  }

  function rank() {
    if (!model.pairs) return;
    const rows = model.pairs.map((p, i) => {
      const tr = element('tr');
      const add = (text, cls) => tr.append(element('td', text, cls));
      add(p.symbol);
      tr.firstChild.style.color = `var(--${colors[i]})`;
      add(percent(p.change), side(p.change));
      add(finite(p.relative) ? `${p.relative > 0 ? '+' : ''}${price(p.relative, 2)} pp` : '—', side(p.relative));
      add(percent(p.oiChange), side(p.oiChange));
      add(compact(p.net), side(p.net));
      add(p.fundingTime ? `${pct(p.funding)} · ${time(p.fundingTime)}` : '—');
      add(finite(p.volumeRatio) ? `${price(p.volumeRatio, 2)}×` : '—');
      add(`${price(p.correlation, 3)} · ${p.sampleSize}`);
      add(`${p.coverage}/${model.points.length}`);
      return tr;
    });
    byId('ws-ranking').querySelector('tbody').replaceChildren(...rows);
  }

  function draw() {
    if (!model) return;
    const canvas = byId('ws-plot').querySelector('canvas');
    const w = canvas.clientWidth;
    if (!w) return;
    const style = getComputedStyle(document.documentElement);
    const color = name => style.getPropertyValue(`--${name}`).trim();
    const count = span || model.points.length;
    const range = byId('ws-range');
    const max = model.points.length-count;
    const offset = first == null ? max : Math.min(max, Math.max(0, (first-model.points[0].t)/model.step));
    const rows = model.points.slice(offset, offset+count);
    range.hidden = max === 0;
    range.max = max; range.value = offset;
    byId('ws-zoom-in').disabled = count <= 12;
    byId('ws-zoom-out').disabled = !max;
    const narrow = w < 540;
    const main = model.pairs ? (narrow ? 260 : 360) : (narrow ? 220 : 286);
    const small = narrow ? 88 : 105;
    const h = main+(model.pairs ? 0 : small*prefs.panes.length)+32;
    const ratio = Math.min(2, devicePixelRatio || 1);
    canvas.style.height = `${h}px`;
    canvas.width = Math.floor(w*ratio); canvas.height = Math.floor(h*ratio);
    const ctx = canvas.getContext('2d');
    ctx.scale(ratio, ratio);
    const left = 9, right = w-(narrow ? 70 : 94), width = (right-left)/rows.length;
    index = {left, width, rows};
    const x = i => left+width*(i+.5);
    function text(value, x, y, tone='muted', align='left') {
      ctx.font = `${narrow ? 10 : 11}px sans-serif`;
      ctx.fillStyle = color(tone); ctx.textAlign = align;
      ctx.fillText(value, x, y);
    }
    function line(x0, y0, x1, y1, tone='rule', weight=1) {
      ctx.strokeStyle = color(tone); ctx.lineWidth = weight;
      ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();
    }
    const ticks = narrow ? 3 : Math.min(8, Math.floor(w/100));
    for (let j = 0; j < ticks; j++) {
      const i = Math.round((rows.length-1)*j/(ticks-1));
      line(x(i), 0, x(i), h-24);
      text(time(rows[i].t).slice(-5), x(i), h-8, 'muted', !j ? 'left' : j === ticks-1 ? 'right' : 'center');
    }
    function panel(name, keys, y0, size, title) {
      const bar = ['volume', 'liquidation', 'funding'].includes(name);
      const values = rows.flatMap(p => keys.map(k => p[k]).filter(finite));
      line(left, y0, w, y0, 'line');
      text(title, left+4, y0+15, 'secondary');
      if (!values.length) {
        text('暂无有效观测', (right+left)/2, y0+size*.6, 'muted', 'center');
        return;
      }
      if (bar || name === 'compare') values.push(0);
      let lo = Math.min(...values), hi = Math.max(...values);
      if (lo === hi) { const pad = Math.abs(lo)*.01 || 1; lo -= pad; hi += pad; }
      const top = y0+24, bottom = y0+size-(name === 'depth' ? 23 : 10);
      const y = v => bottom-(v-lo)/(hi-lo)*(bottom-top);
      const ticks = size > 200 ? 4 : 1;
      for (let i = 0; i <= ticks; i++) {
        const n = lo+(hi-lo)*i/ticks;
        const label = ['compare','basis','funding'].includes(name) ? percent(n, narrow ? 3 : 4) :
          name === 'price' || name === 'ratio' ? Number(n.toPrecision(narrow ? 6 : 8)).toString() : compact(n);
        line(left, y(n), right, y(n)); text(label, right+5, y(n)+3);
      }
      if (lo < 0 && hi > 0) line(left, y(0), right, y(0), 'line');
      const bw = Math.max(.7, Math.min(25, width*.7));
      if (name === 'price') {
        rows.forEach((p, i) => {
          if (!finite(p.close)) return;
          const tone = p.close >= p.open ? 'up' : 'down';
          line(x(i), y(p.high), x(i), y(p.low), tone);
          ctx.fillStyle = color(tone);
          ctx.fillRect(x(i)-bw/2, Math.min(y(p.open), y(p.close)), bw, Math.max(1, Math.abs(y(p.close)-y(p.open))));
        });
        return;
      }
      keys.forEach((field, j) => {
        const tone = name === 'depth' ? ['up', 'down'][j] : name === 'ratio' ? 'violet' :
          name === 'oi' ? 'blue' : name === 'basis' ? 'amber' : colors[j];
        rows.forEach((p, i) => {
          const v = p[field];
          if (!finite(v)) return;
          if (bar) {
            const c = name === 'liquidation' ? ['down','up'][j] : (name === 'volume' ? p.close-p.open : v) >= 0 ? 'up' : 'down';
            ctx.fillStyle = color(c);
            ctx.fillRect(x(i)-bw/2+bw*j/keys.length, Math.min(y(v), y(0)), bw/keys.length,
              v === 0 ? (name === 'funding' ? 1 : 0) : Math.max(1, Math.abs(y(v)-y(0))));
          } else {
            const prev = rows[i-1]?.[field];
            if (finite(prev)) line(x(i-1), y(prev), x(i), y(v), tone, 1.7);
            else { ctx.fillStyle = color(tone); ctx.fillRect(x(i)-1.6, y(v)-1.6, 3.2, 3.2); }
            if (name === 'depth') {
              ctx.globalAlpha = .12 + .88*v/hi;
              ctx.fillStyle = color(tone);
              ctx.fillRect(left+width*i, bottom+5+j*6, width, 5);
              ctx.globalAlpha = 1;
            }
          }
        });
      });
    }
    if (model.pairs) panel('compare', model.pairs.map(p => p.symbol), 0, main, '累计收益率  /  %');
    else {
      panel('price', ['high', 'low'], 0, main, '合约成交价  /  USDT');
      const units = { volume: 'USDT', cvd: 'USDT', oi: symbol.slice(0, -4), liquidation: '多红 / 空绿 · USDT',
        depth: '买绿 / 卖红 · USDT', ratio: '多 / 空', funding: '%', basis: '%' };
      prefs.panes.forEach((k, i) => panel(k, fields[k], main+i*small, small, `${panes[k]}  ·  ${units[k]}`));
    }
    inspect();
  }

  async function load() {
    task?.abort();
    const controller = task = new AbortController();
    const signal = hostSignal;
    const stop = () => controller.abort();
    signal?.addEventListener('abort', stop, { once: true });
    const root = byId('workstation');
    const args = new URLSearchParams({ hours: prefs.hours });
    if (prefs.mode === 'chart') args.set('symbol', symbol);
    else args.set('symbols', prefs.pairs.join(','));
    const current = String(args);
    if (current !== requestKey) {
      requestKey = current; span = first = cursor = model = null;
      delete root.dataset.ready;
      byId('ws-content').hidden = true;
      byId('ws-loading').hidden = false;
      byId('ws-loading').textContent = '正在读取联动数据…';
    }
    sync();
    try {
      const data = await request(`/api/workstation?${args}`, controller.signal);
      if (task !== controller || controller.signal.aborted) return;
      if (data.pairs) data.points = data.times.map((t, i) => ({t, ...Object.fromEntries(data.pairs.map(p => [p.symbol, p.curve[i]]))}));
      model = data;
      byId('ws-loading').hidden = true;
      byId('ws-content').hidden = false;
      byId('ws-notice').textContent = data.warnings.join(' ');
      byId('ws-notice').hidden = !data.warnings.length;
      rank(); draw(); root.dataset.ready = prefs.mode;
    } catch (error) {
      if (task !== controller || controller.signal.aborted) return;
      byId('ws-loading').hidden = false;
      byId('ws-loading').textContent = `读取失败，等待重试。${model ? '下方为此前数据。' : ''}`;
    } finally {
      signal?.removeEventListener('abort', stop);
    }
  }
  async function open(current, symbols, signal) {
    const root = byId('workstation');
    if (!observer) initialize(root);
    observer.observe(byId('ws-plot'));
    symbol = current;
    hostSignal = signal;
    const available = symbols.map(item => item.symbol);
    if (available.join(',') !== universe) {
      universe = available.join(',');
      prefs.pairs = [...new Set(prefs.pairs.filter(s => available.includes(s)))];
      if (!prefs.pairs.length) prefs.pairs = [...new Set([current, ...available])].slice(0, 3);
      buttons('ws-pairs', 'pair', Object.fromEntries(available.map(s => [s, s.slice(0, -4)])));
    }
    return load();
  }
  function close() {
    task?.abort(); observer?.disconnect();
    model = cursor = requestKey = task = null;
    delete byId('workstation').dataset.ready;
    if (observer) byId('ws-content').hidden = true;
  }
  function compare() {
    const available = new Set(state.symbols.map(item => item.symbol));
    const watched = (state.watchlist || []).map(item => item.symbol).filter(s => available.has(s));
    const candidates = watched.length ? watched : [...available];
    const selected = new Set([state.symbol, ...prefs.pairs.filter(s => candidates.includes(s))]);
    prefs.mode = 'compare';
    prefs.pairs = [...new Set([...selected, ...candidates])].filter(s => available.has(s))
      .slice(0, Math.min(6, Math.max(3, selected.size)));
    save();
    location.hash = 'workstation';
  }
  return { open, close, compare, theme: draw };
})();
