'use strict';

// Shared axes for the six research views. Points keep their true time positions;
// missing samples split a line, and signed columns always have a zero baseline.
window.Research = (() => {
  const make = (name, cls, ...children) => {
    const node = element(name, null, cls);
    node.append(...children);
    return node;
  };
  const num = (value) => value != null && Number.isFinite(value);
  const exact = (n) => !num(n) ? '—' : price(n, Math.min(14, Math.max(2, 4-Math.floor(Math.log10(Math.abs(n) || 1)))));
  const pct = (n) => percent(n, 4);
  const multiple = (n) => num(n) ? price(n, 4) : '—';
  const positive = (n) => num(n) ? `${price(n, 2)}%` : '—';
  const format = (n) => num(n) && Math.abs(n) >= 10000 ? compact(n) : exact(n);
  const stamp = (ms) => timeText(ms).slice(0, 11);
  const tones = ['accent', 'violet', 'amber', 'blue'];
  const color = (name) => `var(--${name})`;
  let period = 'daily', previousStudy, previousReview, scoreView = 'groups';

  function svg(tag, attrs) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    return node;
  }

  function metrics(items) {
    return make('div', 'desk-metrics', ...items.map(([name, value, foot, tone]) => {
      const card = make('div', 'panel', element('dt', name), element('strong', value, tone), element('small', foot));
      card.title = `${name} · ${value} · ${foot}`;
      return card;
    }));
  }

  function table(title, caption, headers, rows) {
    const grid = make('table', '', make('thead', '', make('tr', '', ...headers.map((text) => element('th', text)))),
      make('tbody', '', ...rows.map((row) => make('tr', '', ...row.map((cell) => make('td', '', cell ?? '—'))))));
    return make('article', 'panel study-table', make('div', 'panel-heading', element('h2', title),
      element('span', caption, 'muted')), rows.length ? make('div', 'table-wrap', grid) : element('p', '暂无记录', 'placeholder'));
  }

  function plot(title, unit, points, lines, options = {}) {
    const {step, zero, bounds, bar, formatY = format, formatX = stamp, caption} = options;
    const card = make('article', 'panel study-plot', make('div', 'panel-heading', element('h2', title),
      element('span', unit, 'measure')));
    const values = lines.flatMap(([key]) => points.map((point) => point[key]).filter(num));
    if (!values.length) {
      card.append(element('div', '暂无可用样本', 'placeholder'));
      return card;
    }
    let min = Math.min(...values), max = Math.max(...values);
    if (zero || bar) { min = Math.min(0, min); max = Math.max(0, max); }
    if (min === max) { const pad = Math.abs(min)*.01 || 1; min -= pad; max += pad; }
    const width = 800, height = 220;
    const [left, right] = bounds || [points[0].t, points.at(-1).t];
    const x = (ts) => left === right ? width/2 : 10 + (width-20)*(ts-left)/(right-left);
    const y = (val) => 5+(height-10)*(max-val)/(max-min);
    const labels = make('div', 'study-labels');
    const graph = svg('svg', {viewBox:`0 0 ${width} ${height}`, preserveAspectRatio:'none', 'aria-label':title, role:'img'});
    const pane = make('div', 'study-grid', graph);
    pane.tabIndex = 0;
    pane.setAttribute('aria-label', `${title}，左右键查看数据`);
    for (const n of [0, 1, 2, 3, 4]) {
      const value = max-(max-min)*n/4;
      const label = element('span', formatY(value), 'axis-y');
      label.style.top = `${100*y(value)/height}%`;
      pane.append(label);
    }
    if (min < 0 && max > 0) graph.append(svg('path', {d:`M0 ${y(0)}H${width}`, stroke:color('muted'), 'stroke-dasharray':'5 4'}));
    const readouts = [];
    lines.forEach(([key, name, tone = tones[readouts.length], formatter = formatY], index) => {
      const label = element('span');
      label.style.setProperty('--ink', color(tone));
      labels.append(label);
      readouts.push((row) => { label.textContent = `${name}  ${formatter(row[key])}`; });
      const column = Math.max(.9, Math.min(30, (width-20)*.78/(step ? (right-left)/step+1 : points.length)/lines.length));
      let segment = [];
      function flush() {
        if (!segment.length) return;
        const path = 'M'+segment.map((p) => `${x(p.t)},${y(p[key])}`).join('L');
        if (lines.length === 1) {
          graph.append(svg('path', {d:`${path} V${height} H${x(segment[0].t)}Z`, fill:color(tone), opacity:.08}));
        }
        graph.append(svg('path', {d:path, fill:'none', stroke:color(tone), 'stroke-width':1.8,
          'vector-effect':'non-scaling-stroke', 'stroke-linejoin':'round'}));
        if (segment.length === 1 || segment.at(-1) === points.at(-1)) {
          const end = segment.at(-1);
          graph.append(svg('circle', {cx:x(end.t), cy:y(end[key]), r:3.4, fill:color(tone)}));
        }
        segment = [];
      }
      for (const p of points) {
        if (!num(p[key])) { flush(); continue; }
        if (bar) {
          const ink = lines.length > 1 ? tone : p[key] < 0 ? 'down' : 'up';
          graph.append(svg('rect', {x:x(p.t)+column*(index-lines.length/2), y:Math.min(y(p[key]), y(0)),
            height:Math.abs(y(p[key])-y(0)), width:column, fill:color(ink), opacity:.85}));
        } else {
          if (step && segment.length && Math.floor(p.t/step) - Math.floor(segment.at(-1).t/step) > 1) flush();
          segment.push(p);
        }
      }
      flush();
    });
    const marker = element('span', '', 'study-marker');
    const cursor = element('time');
    labels.append(cursor);
    let i = points.length-1;
    function inspect(index, hover = true) {
      i = Math.max(0, Math.min(points.length-1, index));
      const p = points[i];
      marker.hidden = !hover;
      marker.style.left = `${100*x(p.t)/width}%`;
      cursor.textContent = formatX(p.t);
      for (const fn of readouts) fn(p);
    }
    inspect(i, false);
    pane.append(marker);
    pane.onpointermove = (event) => {
      const box = pane.getBoundingClientRect();
      const pos = width*(event.clientX-box.left)/box.width;
      let nearest = 0;
      points.forEach((p, n) => { if (Math.abs(x(p.t)-pos) < Math.abs(x(points[nearest].t)-pos)) nearest = n; });
      inspect(nearest);
    };
    pane.onpointerleave = pane.onblur = () => inspect(points.length-1, false);
    pane.onkeydown = (event) => {
      if (['ArrowLeft', 'ArrowRight'].includes(event.key)) {
        event.preventDefault();
        inspect(i + (event.key === 'ArrowLeft' ? -1 : 1));
      }
    };
    card.append(labels, pane, make('div', 'axis-x', element('span', formatX(left)), element('span', formatX(right))));
    if (caption) card.append(element('p', caption, 'note'));
    return card;
  }

  function bookPlot(data) {
    const points = [];
    for (const [side, levels] of [['bid', data.bids], ['ask', data.asks]]) {
      let sum = 0;
      for (const [p, q] of levels) {
        sum += p*q;
        points.push({t:p, [side]:sum});
      }
    }
    points.sort((a,b) => a.t-b.t);
    return plot('累计委托深度', '累计金额 · USDT', points, [['bid', '买盘', 'up'], ['ask', '卖盘', 'down']],
      {zero:true, formatX:exact, caption:'横轴为价格，纵轴为从最优价向外累计的挂单金额（USDT）。'});
  }

  function heatPlot({heat, now, heatStep}) {
    const heading = make('div', 'panel-heading', element('h2', '流动性热力图'), element('span', '近 30 分钟 · 15s', 'measure'));
    const card = make('article', 'panel study-plot heat-plot', heading);
    if (!heat.length) {
      card.append(element('p', '正在等待盘口采样', 'placeholder'));
      return card;
    }
    const levels = heat.flatMap((s) => [...s.bids, ...s.asks].map(([p]) => p));
    const lo = Math.min(...levels), hi = Math.max(...levels);
    const columns = Math.round(1800000/heatStep), rows = 64;
    const origin = Math.floor(now/heatStep)-columns+1;
    const cells = new Map();
    let peak = 0;
    for (const sample of heat) {
      const x = Math.floor(sample.t/heatStep)-origin;
      if (x < 0 || x >= columns) continue;
      for (const key of ['bids','asks']) {
        for (const [p,q] of sample[key]) {
          const y = Math.min(rows-1, Math.floor(rows*(hi-p)/(hi-lo)));
          const id = y*columns+x;
          const cell = cells.get(id) || {x, y, bids:0, asks:0, t:sample.t};
          cell[key] += p*q;
          cells.set(id, cell);
          peak = Math.max(peak, cell.asks+cell.bids);
        }
      }
    }
    const graph = svg('svg', {id:'heat-chart', viewBox:`0 0 ${columns} ${rows}`, preserveAspectRatio:'none', role:'img', 'aria-label':'盘口价格分布'});
    for (const cell of cells.values()) {
      const tone = cell.bids > cell.asks ? 'up' : 'down';
      graph.append(svg('rect', {x:cell.x, y:cell.y, width:1.02, height:1.02, fill:color(tone),
        opacity:.16+.84*Math.sqrt((cell.asks+cell.bids)/peak)}));
    }
    const hint = element('span', '亮度表示该价位区间挂单金额');
    const labels = make('div', 'study-labels', element('b', '买盘', 'up'), element('b', '卖盘', 'down'), hint);
    const pane = make('div', 'study-grid', graph);
    for (const n of [0, .5, 1]) {
      const label = element('span', exact(hi-(hi-lo)*n), 'axis-y');
      label.style.top = `${n*100}%`;
      pane.append(label);
    }
    pane.onpointermove = (event) => {
      const box = pane.getBoundingClientRect();
      const x = Math.floor(columns*(event.clientX-box.left)/box.width);
      const y = Math.floor(rows*(event.clientY-box.top)/box.height);
      const c = cells.get(y*columns+x);
      hint.textContent = c ? `${timeText(c.t)} · 买 ${format(c.bids)} / 卖 ${format(c.asks)} USDT` : '该区间无挂单样本';
    };
    card.append(labels, pane, make('div', 'axis-x', element('span', stamp(origin*heatStep)), element('span', stamp(now))));
    return card;
  }

  function render(data) {
    const {symbol, points, view, warnings, hours, step} = data;
    // Preserve crosshair focus and table scroll while the visible data is unchanged.
    const signature = JSON.stringify({...data, now: Math.floor(data.now/(data.heatStep || step))});
    if (previousStudy === signature) return;
    const root = byId('research-body');
    const scroll = root.querySelector('.table-wrap');
    const offset = scroll && [scroll.scrollLeft, scroll.scrollTop];
    byId('research').dataset.view = view;
    const base = symbol.slice(0, -4);
    const last = points.at(-1) || {};
    const row = (title, unit, keys, opts = {}) => plot(title, unit, points, keys, {step, ...opts});
    let cards, panels;
    if (view === 'derivatives') {
      cards = [['当前持仓量', format(data.oi), base], ['5m 持仓变化', percent(last.changePct), `${format(last.change)} ${base}`, side(last.change)],
        ['指数价格', exact(data.index), `标记价 ${exact(data.mark)}`], ['资金费率', pct(data.fundingPct), `下次结算 ${stamp(data.nextFunding)}`, side(data.fundingPct)]];
      panels = [row('持仓量走势', base, [['oi', 'OI']]), row('持仓增减', `${base} / 5m`, [['change', '变化']], {bar:true}),
        row('未平仓名义价值', 'USDT', [['value', '持仓价值', 'blue']]),
        plot('历史资金费率', '近 30 天 · 实际结算', data.funding, [['ratePct', '费率']], {bar:true, formatY:pct})];
    } else if (view === 'ratios') {
      const groups = [['global', '全市场账户', 'accent'], ['account', '大户账户', 'violet'], ['position', '大户持仓', 'amber']];
      cards = groups.map(([key, title]) => [title, multiple(last[key]), '多 / 空', side(last[key] == null ? 0 : last[key]-1)]);
      panels = [row('多空比对照', '多 ÷ 空', groups, {formatY:multiple}),
        ...groups.map(([key, title, tone]) => {
          const shares = points.map((p) => ({t:p.t, long:p[key] == null ? null : 100*p[key]/(1+p[key])}));
          return plot(`${title} · 多头占比`, '由多空比换算', shares, [['long', '多头', tone]], {step, formatY:positive});
        })];
    } else if (view === 'flow') {
      cards = [['主动买入', format(last.buy), `${format(last.buyQty)} ${base}`, 'up'], ['主动卖出', format(last.sell), `${format(last.sellQty)} ${base}`, 'down'],
        ['净主动成交额', format(last.net), 'USDT · 最近 5m', side(last.net)], ['主动买入占比', positive(last.buyPct), `VWAP ${exact(last.vwap)}`]];
      panels = [row('主动成交额', 'USDT / 5m', [['buy', '买入', 'up'], ['sell', '卖出', 'down']], {bar:true}),
        row('累计成交量差 · CVD', base, [['cvdQty', '累计净量', 'blue']], {zero:true,caption:'从窗口内首根已收盘 K 线起算，缺口后重新累计。'}),
        row('主动成交量', base, [['buyQty', '买入', 'up'], ['sellQty', '卖出', 'down']]),
        row('净主动成交额', 'USDT / 5m', [['net', '净额']], {bar:true}),
        row('主动买卖量比', '买量 ÷ 卖量', [['ratio', '量比', 'violet']], {formatY:multiple}),
        row('成交量加权均价', 'USDT', [['vwap', 'VWAP', 'amber']], {formatY:exact}),
        row('累计主动成交额差', 'USDT', [['cvd', '累计净额', 'blue']], {zero:true}),
        row('主动买入额占比', '%', [['buyPct', '买入占比']], {formatY:positive})];
    } else if (view === 'basis') {
      cards = [['永续收盘价', exact(last.futures), 'USDT'], ['现货收盘价', exact(last.spot), 'USDT'],
        ['基差', exact(last.basis), '合约 − 现货', side(last.basis)], ['基差率', pct(last.basisPct), '基差 ÷ 现货价', side(last.basis)]];
      panels = [row('同一时刻收盘价', 'USDT', [['futures', '永续'], ['spot', '现货']], {formatY:exact}),
        row('基差率变化', '%', [['basisPct', '基差率', 'blue']], {formatY:pct, zero:true}),
        row('期现基差', 'USDT', [['basis', '基差']], {bar:true, formatY:exact}),
        row('主动买卖净额对照', 'USDT / 5m', [['futuresNet', '永续'], ['spotNet', '现货']], {zero:true})];
    } else if (view === 'liquidations') {
      const total = data.count ? data.long + data.short : null;
      cards = [['观测强平金额', format(total), 'USDT'], ['多单强平', format(data.long), '卖出 · USDT', 'down'],
        ['空单强平', format(data.short), '买入 · USDT', 'up'], ['强平快照', String(data.count), '去重后 · 非全部撮合']];
      const chart = row('多空强平金额', 'USDT / 5m', [['long', '多单', 'down'], ['short', '空单', 'up']],
        {bar:true, bounds:[Math.floor((data.now-hours*3600000)/step)*step, Math.floor(data.now/step)*step],
          caption:'按成交时间归入 5 分钟窗口。仅统计币安推送中可确认的成交均价 × 已成交数量，空白时段不代表没有强平。'});
      panels = [chart, table('最新强平快照', '最近 100 条 · 按成交时间',
        ['时间 UTC+8', '方向', '成交均价', `数量 ${base}`, '金额 USDT'], data.events.map((e) => [timeText(e.t),
          e.side === 'long' ? element('span', '多单', 'down') : element('span', '空单', 'up'),
          exact(e.price), exact(e.qty), price(e.value, 2)]))];
    } else if (view === 'depth') {
      const spread = data.bids.length ? data.asks[0][0]-data.bids[0][0] : null;
      cards = [['买盘挂单', format(data.bid), '前十档 · USDT', 'up'], ['卖盘挂单', format(data.ask), '前十档 · USDT', 'down'],
        ['买盘金额占比', positive(data.pressurePct), '前十档 · 非主动成交'], ['最优价差', exact(spread), 'USDT']];
      panels = [bookPlot(data), row('前十档挂单金额', 'USDT', [['bid', '买盘', 'up'], ['ask', '卖盘', 'down']]),
        heatPlot(data), row('买盘压力变化', '按挂单金额', [['pressurePct', '买盘占比']], {formatY:positive}),
        table('盘口明细', '最多双侧各 20 档', ['买量', '买价', '卖价', '卖量'],
          Array.from({length:Math.max(data.asks.length, data.bids.length)}, (_, i) => [exact(data.bids[i]?.[1]),
            element('span', exact(data.bids[i]?.[0]), 'up'), element('span', exact(data.asks[i]?.[0]), 'down'), exact(data.asks[i]?.[1])]))];
    }
    const status = make('div', 'study-status', element('span', `${symbol} · 近 ${hours} 小时 · ${step/60000}m`),
      element('span', `最近观测 ${timeText(data.updated)}  UTC+8`));
    root.replaceChildren(status, ...warnings.map((w) => element('p', w, 'study-warning')),
      metrics(cards), make('div', 'study-panels', ...panels));
    previousStudy = signature;
    if (offset) root.querySelector('.table-wrap')?.scrollTo(...offset);
  }

  function clear() {
    previousStudy = previousReview = null;
    for (const id of ['research-body', 'review']) byId(id).replaceChildren(element('div', '正在读取…', 'placeholder'));
  }

  function scoreCenter(data) {
    const p = data.performance;
    const root = make('div', 'score-center');
    if (!p) return root;
    const range = pair => pair ? `${pair[0]}% – ${pair[1]}%` : '—';
    const summary = metrics([
      ['筛选后准确率', positive(p.all.accuracyPct), `命中 ${p.all.correct} / 已核验 ${p.all.total}`, 'up'],
      ['不重叠样本准确率', positive(p.independent.accuracyPct), `${p.independent.total} 个样本 · ${range(p.independent.interval)}`],
      ['发布数量', p.issued, `待核验 ${p.pending} · 到期缺证 ${p.unverified}`],
      ['最近连续命中', p.streak, '按已核验预测的发布时间排序']
    ]);
    const tabs = make('div', 'mon-tabs');
    const report = make('div', 'score-body');
    const options = {groups:'分组成绩', versions:'版本对比', calibration:'置信度校准', factors:'锁定因子'};
    if (p.plans) options.plans = '计划表现';
    const scoreTable = (heading, groups) => table(heading, '', ['分组','样本','命中','未命中','准确率'],
      Object.entries(groups).map(([name,r]) => [name, r.total, r.correct, r.wrong, positive(r.accuracyPct)]));
    const note = text => element('p', text, 'note');
    function show(key) {
      scoreView = key;
      for (const b of tabs.children) b.setAttribute('aria-pressed', String(b.dataset.score === key));
      report.dataset.view = key;
      if (key === 'groups') {
        const recent = Object.fromEntries(Object.entries(p.recent).map(([n,r]) => [`最近 ${n} 次`, r]));
        report.replaceChildren(make('div', 'score-groups', scoreTable('近期窗口', recent),
          scoreTable('预测方向',p.directions), scoreTable('市场阶段',p.stages)),
          note('范围与规则估计筛选仅作用于历史复盘。近期窗口不足时按实有数量统计。区间为不重叠样本的 95% Wilson 参考区间；市场样本仍可能相关，不代表未来表现。'));
      } else if (key === 'versions') {
        report.replaceChildren(table('预测规则版本', '按实际发布记录分组',
          ['规则版本','首条发布','末条发布','发布','已核验','准确率','不重叠样本','不重叠准确率','参考区间 · 95%'],
          p.versions.map(r => [r.version, timeText(r.first,true), timeText(r.last,true), r.issued, r.all.total,
            positive(r.all.accuracyPct), r.disjoint.total, positive(r.disjoint.accuracyPct), range(r.interval)])),
          note('规则版本不是软件版本。每个版本按自身发布时间去除重叠，首条入选后只选在上次到期时或之后发布的记录。各版本的样本和市场环境可能不同，不能视为同一行情下的对照实验。'));
      } else if (key === 'calibration') {
        report.replaceChildren(table('规则估计与实际命中', '差值 = 实际命中率 − 平均估计',
          ['估计分段','样本','平均估计','实际命中率','差值 · 百分点'], Object.entries(p.calibration).map(([name,r]) =>
            [`${name}%`,r.total,positive(r.meanEstimatePct),positive(r.accuracyPct),
              element('span', (r.accuracyPct-r.meanEstimatePct).toFixed(2), side(r.accuracyPct-r.meanEstimatePct))])),
          note('按预测时的方向估计分组，仅含已核验样本。负值代表该组历史命中率低于估计值，不会自动调整规则。'));
      } else if (key === 'factors') {
        const names = {trend:'趋势',structure:'结构',flow:'主动净流',spot:'现货',oi:'持仓变化',momentum:'动量',
          levels:'关键价位',crowding:'拥挤度',analogs:'历史相似度'};
        report.replaceChildren(table('发布时的因子方向', '不重叠样本 · 仅统计非零贡献',
          ['锁定因子','有信号','到期震荡','同向','反向','方向吻合率'], p.factors.map(r =>
            [Object.hasOwn(names,r.name) ? names[r.name] : r.name,r.signals,r.flat,r.aligned,r.opposed,positive(r.directionalPct)])),
          note('按原始因子分数 × 当时权重的正负，与到期突破方向比较。方向吻合率 = 同向 /（同向 + 反向），实际震荡另列。缺失和零信号不计入；这不是整个预测的准确率，也不证明因果关系。'));
      } else if (key === 'plans') {
        const plan = p.plans;
        const names = {TARGET:'目标',STOP:'止损',SKIPPED:'未入场',TIMEOUT:'超时',UNCERTAIN:'顺序不明',PENDING:'待核验',UNVERIFIED:'缺证'};
        report.replaceChildren(table('1h 主计划核验', '按信号去重 · 使用原计划成本',
          ['计划数','目标 / 止损已决','目标命中率','有净值记录','平均净 R','平均净变动'],
          [[plan.total, plan.decided,positive(plan.winPct),plan.priced,price(plan.meanNetR,3),percent(plan.meanNetPct,3)]]),
          note(Object.entries(names).map(([k,label]) => `${label} ${plan.outcomes[k] || 0}`).join('　·　')),
          note('仅纳入原始记录已锁定的计划，不生成新交易。目标命中率仅比较先到目标或先到止损的记录；净值均值仅含已有计价结果。'));
      }
    }
    for (const [key,title] of Object.entries(options)) {
      const button = element('button',title);
      button.dataset.score = key;
      button.onclick = () => show(key);
      tabs.append(button);
    }
    show(Object.hasOwn(options,scoreView) ? scoreView : 'groups');
    root.append(summary,tabs,report);
    return root;
  }

  function review(data) {
    const signature = JSON.stringify(data);
    if (previousReview === signature) return;
    const unit = element('select');
    unit.id = 'review-unit';
    unit.setAttribute('aria-label', '复盘周期');
    for (const name of ['15m', '1h', '4h']) unit.add(new Option(name, name, false, name === data.unit));
    const root = byId('review');
    const tabs = make('div', 'switch');
    const reports = element('div');
    const choose = (name) => {
      period = name;
      for (const tab of tabs.children) tab.setAttribute('aria-pressed', String(tab.dataset.period === name));
      reports.replaceChildren(table(name === 'daily' ? '核验日报' : '核验周报', '按预测发布日 · 北京时间',
        [name === 'daily' ? '日期' : '周一起始日', '发布', '已核验', '命中', '未命中', '准确率'],
        data[name].map((r) => [r.start, r.issued, r.total, r.correct, r.wrong, positive(r.accuracyPct)])));
    };
    for (const [key, title] of [['daily','日报'], ['weekly','周报']]) {
      const button = element('button', title);
      button.dataset.period = key;
      button.onclick = () => choose(key);
      tabs.append(button);
    }
    choose(period);
    function filter(name, title, items, format) {
      const select = element('select');
      select.id = `review-${name}`;
      select.setAttribute('aria-label', title);
      for (const value of items) select.add(new Option(format(value), value, false, value === data[name]));
      return select;
    }
    const days = filter('days','发布时间范围',[0,7,30,90,365],n => n ? `近 ${n} 天` : '全部时间');
    const minimum = filter('minimum','规则估计下限',[0,40,50,60,70],n => n ? `估计 ≥ ${n}%` : '全部估计');
    const controls = make('div', 'desk-controls', element('h2', '历史复盘'), make('div','review-filters',unit,days,minimum));
    const series = plot('累计准确率', `${data.unit} · 已核验 ${data.total} 次`, data.points,
      [['accuracy', '命中率']], {formatY:positive, caption:'横轴按预测发布时间排列，仅含已核验记录，最多显示最近 300 个累计值。'});
    const errors = table('历史错判', '最近 100 条 · 复核线索并非已证实原因',
      ['回放', '发布时间', '预测', '实际', '规则估计', '基准价', '到期收盘', '原验证区间', '复盘线索'],
      data.errors.map((e) => {
        const button = element('button','回放','review-play');
        button.onclick = () => Replay.open(state.symbol,data.unit,e.snapshotMs);
        return [button,timeText(e.snapshotMs, true), e.direction, e.actual, positive(e.confidence), exact(e.price),
          exact(e.close), `${exact(e.lower)} – ${exact(e.upper)}`, e.review];
      }));
    const body = make('div', 'study-panels', series, reports);
    root.replaceChildren(controls, ...(data.warning ? [element('p',data.warning,'study-warning')] : []), scoreCenter(data),
      make('div','desk-controls',element('h2','核验趋势'),tabs),body,errors);
    previousReview = signature;
  }

  return {clear, render, review};
})();
