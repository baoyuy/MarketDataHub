'use strict';

window.MarketPanels = (() => {
  const finite = Number.isFinite;
  const pct = (n, d = 1) => finite(n) ? `${n.toFixed(d)}%` : '—';
  const ratio = n => price(n, 3);
  const pp = n => finite(n) ? `${n > 0 ? '+' : ''}${n.toFixed(2)} pp` : '—';
  const money = n => (n > 0 ? '+' : '') + compact(n);
  const hm = t => t ? timeText(t).slice(6,11) : '—';
  const stamp = t => t ? timeText(t).slice(0,-3) : '—';
  const field = (key,label,color,format = compact) => ({key,label,color,format});

  function svg(tag, attrs) {
    const node = document.createElementNS('http://www.w3.org/2000/svg',tag);
    for (const [k,v] of Object.entries(attrs)) node.setAttribute(k, v);
    return node;
  }

  // One SVG path per series, including disjoint subpaths when samples are missing.
  function plot(rows, series, bars, timespan) {
    const width = 420, height = 92;
    const values = series.flatMap(s => rows.map(p => p[s.key])).filter(finite);
    if (!values.length) return element('div','该区间暂无观测','metric-empty');
    if (bars) values.push(0);
    let low = Math.min(...values), high = Math.max(...values);
    if (low === high) {
      const pad = Math.abs(low)*.01 || 1;
      low -= pad; high += pad;
    }
    const y = n => (5 + (height-10)*(high-n)/(high-low)).toFixed(2);
    const step = width / rows.length;
    const x = i => timespan ? (width * (rows[i].t-timespan[0]) / (timespan[1]-timespan[0])).toFixed(2) : ((i+.5)*step).toFixed(2);
    const chart = svg('svg',{viewBox:`0 0 ${width} ${height}`,preserveAspectRatio:'none','aria-hidden':true});
    for (const level of [low,(high+low)/2,high]) {
      chart.append(svg('path',{d:`M0 ${y(level)}H${width}`,stroke:'var(--rule)','stroke-dasharray':'3 3'}));
    }
    if (bars) chart.append(svg('path',{d:`M0 ${y(0)}H${width}`,stroke:'var(--line)'}));
    for (const s of series) {
      const color = `var(--${s.color})`;
      let line = '', positive = '', negative = '', connected = false;
      rows.forEach((row,i) => {
        const n = row[s.key];
        if (!finite(n)) { connected = false; return; }
        if (bars) {
          const segment = `M${x(i)} ${y(0)}V${y(n)}`;
          if (n < 0) negative += segment;
          else positive += segment;
        } else {
          line += `${connected ? 'L' : 'M'}${x(i)} ${y(n)}`;
          if (!finite(rows[i+1]?.[s.key])) chart.append(svg('circle',{cx:x(i),cy:y(n),r:2.4,fill:color}));
          connected = true;
        }
      });
      if (bars) {
        const thickness = Math.min(timespan ? 2 : 14, .72*step);
        for (const [d,tone] of [[positive,'up'],[negative,'down']]) {
          if (d) chart.append(svg('path',{d,stroke:`var(--${tone})`,'stroke-width':thickness,opacity:.85}));
        }
      } else if (line) chart.append(svg('path',{d:line,fill:'none',stroke:color,'stroke-width':1.65,'stroke-linejoin':'round'}));
    }
    const box = element('div',null,'metric-plot');
    const axis = element('div',null,'metric-axis');
    axis.append(element('span',series[0].format(high)),element('span',series[0].format(low)));
    box.append(chart,axis);
    return box;
  }

  function summary(entries) {
    const dl = element('dl',null,'metric-values');
    for (const [label, value, tone] of entries) {
      const item = element('div');
      item.append(element('dt',label),element('dd',value,tone));
      dl.append(item);
    }
    return dl;
  }

  function draw(data, hours) {
    const {timeline, oi, funding, spot} = data;
    let running = 0;
    const points = timeline.points.slice(-hours*12).map(p => {
      running = finite(p.net) ? running + p.net : 0;
      return {...p, cvd: finite(p.net) ? running : null,
        large: finite(p.largeBuys) ? p.largeBuys-p.largeSells : null,
        long: finite(p.longUsd) ? -p.longUsd : null};
    });
    const grid = byId('metric-grid');
    const synchronized = [];
    grid.replaceChildren();
    function card(title, series, note, {bars = false, rows = points, span, extras} = {}) {
      const box = element('article',null,'panel metric-card');
      const header = element('div',null,'metric-heading');
      const time = element('time');
      header.append(element('h3',title), time);
      const legend = element('div',null,'metric-legend');
      const graph = plot(rows, series, bars, span);
      const ruler = element('i',null,'metric-ruler');
      graph.append(ruler);
      const axis = element('div',null,'metric-times');
      axis.append(element('span',span ? stamp(span[0]).slice(0,5) : hm(rows[0].t)),
        element('span',span ? '30 日 · 实际结算' : `${hours}h · 5m`),
        element('span',span ? stamp(span[1]).slice(0,5) : hm(rows.at(-1).t)));
      const foot = element('div',null,'metric-foot');
      const hasPoint = p => series.some(s => finite(p[s.key]));
      const count = rows.filter(hasPoint).length;
      const latest = rows.findLastIndex(hasPoint);
      const markers = series.map(s => {
        const label = element('span',s.label);
        if (!bars) label.style.setProperty('--tone',`var(--${s.color})`);
        const value = element('b');
        label.append(value);
        legend.append(label);
        return value;
      });
      const render = index => {
        const p = rows[index ?? latest];
        ruler.hidden = index == null;
        if (index != null) {
          const loc = span ? (p.t-span[0])/(span[1]-span[0]) : (index+.5)/rows.length;
          ruler.style.left = `${100*loc}%`;
        }
        const label = p ? (span ? stamp(p.t) : hm(p.t)) : '缺样';
        time.textContent = `${index != null ? '定位 ' : ''}${label} · ${count}${span ? ' 次' : `/${rows.length}`}`;
        time.title = p ? `观测边界 ${timeText(p.t,true)} UTC+8 · ${count} 个时间点有数据` : '该区间没有观测';
        time.className = index == null && !span && latest !== rows.length-1 ? 'neutral' : '';
        series.forEach((s,i) => {
          const n = p?.[s.key];
          markers[i].textContent = s.format(n);
          markers[i].className = bars ? side(n) : '';
        });
        foot.textContent = typeof note === 'function' ? note(p) : note;
        if (extras) foot.append(extras(p));
      };
      render(null);
      if (!span) synchronized.push(render);
      if (rows.length) {
        const read = index => (span ? [render] : synchronized).forEach(fn => fn(index));
        graph.onpointermove = event => {
          const rect = graph.getBoundingClientRect();
          const pos = Math.max(0,Math.min(1,(event.clientX-rect.left)/rect.width));
          let i = Math.min(rows.length-1, Math.floor(pos*rows.length));
          if (span) {
            const t = span[0]+pos*(span[1]-span[0]);
            i = rows.reduce((best,p,j) => Math.abs(p.t-t)<Math.abs(rows[best].t-t) ? j : best,0);
          }
          read(i);
        };
        graph.onpointerleave = () => read(null);
      }
      box.append(header,legend,graph,axis,foot);
      grid.append(box);
    }

    card('合约主动成交 · USDT',[field('net','净额','accent',money)],
      p => `主动买 ${compact(p?.buy)}　主动卖 ${compact(p?.sell)}　买占 ${pct(p?.buyPct)}`,{bars:true});
    card('累计主动净额 · CVD',[field('cvd','合约','accent',money)],'从窗口首根开始累计，遇缺口重新起算。');
    card('未平仓合约 · OI',[field('oi','持仓量','blue')],
      p => `名义金额 ${compact(p?.notional)} USDT · ${stamp(oi.end)} 的 24h 变化 ${percent(oi.change24h)}`);
    card('多空比 · 账户与持仓',[field('global','全体','blue',ratio), field('account','大户','violet',ratio), field('position','大户仓位','amber',ratio)],
      '前两项按账户统计，最后一项按大户持仓统计。');
    card('期现价差',[field('basis','基差率','violet',n => percent(n,3))],
      p => `永续 ${price(p?.close)}　现货 ${price(p?.spot)}　同一收盘时刻`);
    card('期现主动净额 · USDT',[field('net','永续','amber',money),field('spotNet','现货','blue',money)],
      `近 1h 现货 ${money(spot.net1h)} · ${spot.opposed == null ? '样本不足' : spot.opposed ? '期现流向相反' : '未见反向'}`);
    card('大单净额 · ≥10 万 USDT',[field('large','净额','accent',money)],p => {
      const source = p?.conflicts ? '有冲突，停用' : p?.largeSource === 'sample' ? '近期样本' :
        p?.tradeMinutes ? `研究仓 ${p.tradeMinutes}/5 分钟` : '缺少仓库或样本';
      return `${source} · 买 ${compact(p?.largeBuys)}　卖 ${compact(p?.largeSells)}`;
    },{bars:true});
    card('盘口深度 · 前十档',[field('bids','买盘','up'),field('asks','卖盘','down')],
      p => `末分钟快照 · 失衡 ${percent(p?.imbalance)} · 最大买/卖档 ${compact(p?.bidWall)} / ${compact(p?.askWall)}`);
    card('强平快照 · USDT',[field('shortUsd','空单','up'),field('long','多单','down')],
      p => `${p?.forceSource === 'sample' ? '近期样本' : p?.forceSource ? '研究仓' : '缺样'} · ${p?.snapshots ?? '—'} 条 · 负柱为多单，不代表全市场总额`,{bars:true});
    const context = byId('context-grid');
    context.replaceChildren();
    card('资金费率 · 已结算',[field('rate','费率','accent',n => percent(n,4))],
      `最近结算分位　7 日 ${pct(funding.rank7d)}（${funding.n7d} 次）　30 日 ${pct(funding.rank30d)}（${funding.n30d} 次）`,
      {bars:true, rows:timeline.rates, span:[data.at-30*86400000,data.at]});
    context.append(grid.lastElementChild);
    relationships(context,data);
    evidence(data);
    indicators(data.frames);
  }

  function relationships(container, {relative:r, analog:a, symbol, timeline}) {
    const panel = (name, sub) => {
      const box = element('article',null,'panel metric-card');
      const heading = element('div',null,'metric-heading');
      heading.append(element('h3',name),element('time',sub));
      box.append(heading);
      container.append(box);
      return box;
    };
    const relative = panel('相对 BTC',stamp(r.end));
    relative.append(summary([['BTC · 1h',percent(r.btc1h),side(r.btc1h)],['BTC · 24h',percent(r.btc24h),side(r.btc24h)],
      ['相关系数',ratio(r.correlation)],['β 系数',ratio(r.beta)],...['1h','4h','24h'].map(period => {
        const n = r[`excess${period}`];
        return [`超额 ${period}`,pp(n),side(n)];
      })]),element('p',symbol === 'BTCUSDT' ? 'BTC 为基准，不与自身比较。' :
        `按小时收益计算 · ${r.hours} 个配对样本 · pp 为百分点`,'metric-foot'));
    const analog = panel('历史相似形态 · 后续 1h',`${a.count} 次`);
    analog.append(element('p', a.pattern.join(' · ') || '15m 连续样本不足','metric-pattern'));
    if (a.distribution.length) {
      const bins = element('div',null,'metric-bins');
      a.distribution.forEach((n,i) => {
        const bin = element('div',null, i<2 ? 'down' : i>2 ? 'up' : 'muted');
        const bar = element('i');
        bar.style.height = `${40*n / Math.max(...a.distribution)}px`;
        bin.append(element('b',n),bar,element('span',['<−2%','−2~−0.5','±0.5','0.5~2','≥2%'][i]));
        bins.append(bin);
      });
      analog.append(bins,element('p',`上涨占比 ${pct(a.upPct)} · 中位 ${percent(a.medianPct)} · 未扣成本`,'metric-foot'));
    } else analog.append(element('p','不足 5 个不重叠样本，不展示分布。','metric-foot'));
    const events = panel('该币异动记录','近 24h · 最多 6 条');
    events.classList.add('desk-events');
    for (const event of timeline.events) {
      const line = element('div');
      line.append(element('time',stamp(event.t)),element('span',event.detail));
      events.append(line);
    }
    if (!timeline.events.length) events.append(element('p','近期提醒记录中没有该时段的匹配项。','metric-foot'));
  }

  function evidence({bull,bear,risks,oi}) {
    const context = finite(oi.price1h) && finite(oi.change1h) ? `价格 ${percent(oi.price1h)} · 持仓 ${percent(oi.change1h)}` : '缺少对齐样本';
    byId('evidence').replaceChildren(...[
      ['偏多依据',bull,'up'],['偏空依据',bear,'down'],['波动与风险',risks,'neutral'],['1h 价仓关系',[context,`截至 ${stamp(oi.end)}`],'']
    ].map(([title,items,tone]) => {
      const item = element('div');
      item.append(element('strong',title,tone),element('p',items.join('；') || '无可用依据'));
      return item;
    }));
  }

  function indicators(frames) {
    const wrap = element('div',null,'table-wrap');
    const table = element('table');
    const qty = n => price(n, digits(n,state.quote?.tickSize));
    const head = table.createTHead().insertRow();
    for (const title of ['周期','收盘时刻','收盘价','涨跌','EMA9','EMA21','RSI14','MACD 柱','ATR14','振幅分位','额比',
      'VWAP20','支撑','压力','布林上轨','中轨','下轨','样本']) head.append(element('th',title));
    const body = table.createTBody();
    for (const f of frames) {
      const tr = body.insertRow();
      for (const v of [frameLabel(f.frame),stamp(f.end),qty(f.close),percent(f.changePct),qty(f.ema9),qty(f.ema21),price(f.rsi14,1),
        price(f.macd,Math.min(16,digits(f.close)+2)),qty(f.atr14),pct(f.volRank),finite(f.volumeRatio) ? `${f.volumeRatio.toFixed(2)}×` : '—',
        qty(f.vwap),qty(f.support),qty(f.resistance),qty(f.bollUpper),qty(f.bollMiddle),qty(f.bollLower),f.n]) tr.append(element('td',v));
      tr.cells[3].className = side(f.changePct);
    }
    wrap.append(table);
    const h = element('div',null,'metric-heading');
    h.append(element('h3','多周期指标明细'),element('span','仅已收盘 · 可横向滚动'));
    byId('indicator-table').replaceChildren(h,wrap,element('p','强度为 6 根收盘变动的方向效率。支撑 / 压力为前 20 根低 / 高点；额比与前 20 根成交额中位数比较。振幅分位取近 100 根，至少 24 根。','metric-foot'));
  }

  return {draw};
})();
