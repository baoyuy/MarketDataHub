'use strict';

window.Diagnostics = (() => {
  const id = name => byId('diag-'+name);
  const phases = { receive:'接收', process:'处理', archive:'归档' };
  const ms = value => Number.isFinite(value) ? `${price(value,0)} ms` : '—';
  let active, last, selected, hours = 24;

  function init(root) {
    root.innerHTML = `<article class="panel">
      <div class="panel-heading"><h2>质量诊断 <span class="tag">当前关注</span></h2>
        <select id="diag-symbol" aria-label="诊断币种"></select></div>
      <p id="diag-status" class="note" role="status"></p>
      <div id="diag-body" hidden><div class="diag-grid">
        <div class="diag-grade"><div id="diag-gauge"><strong id="diag-score"></strong><small>已知项得分</small></div>
          <div><b id="diag-weight"></b><small id="diag-days"></small></div></div>
        <div id="diag-measures"></div>
      </div>
      <p class="note">仅按有依据的项目重新加权，得分不代表全量捕获率。收盘、统计和官方比对取最近 7 个完整 UTC 日，巡检取含今天的 7 日片次。实时项看近 24 小时；成交相邻率衡量序号连续性，不等于漏单率。</p>
      <div class="panel-heading"><h2>分钟线来源 <span class="tag">近 7 个完整 UTC 日</span></h2><small id="diag-files"></small></div>
      <dl id="diag-origins"></dl>
      <p class="note">按日、市场各取最后一次成功核对，仅统计有来源汇总的日包。前三项按首次入库区分，以日包实有根数为分母；历史补录含 REST 和日包。修订可与前三项重叠。独立一致只比较有 WebSocket 或 REST 接收证据的当前值，日包重复核对不算独立验证。</p>
      <div class="panel-heading"><h2>实时链路 <span class="muted" id="diag-clock"></span></h2>
        <div class="switch" id="diag-hours" aria-label="链路观测窗口"><button data-hours="24">24 小时</button><button data-hours="168">7 天</button></div></div>
      <dl id="diag-summary"></dl>
      <div class="diag-chart"><div class="diag-tools"><select id="diag-metric" aria-label="小时趋势指标">
        <option value="receive">接收 · P95</option><option value="process">处理 · P95</option><option value="archive">归档 · P95</option>
        <option value="rate">收包速率</option><option value="reconnects">重连次数</option></select>
        <output id="diag-hover"></output></div>
        <div id="diag-plot" tabindex="0" role="slider" aria-label="逐小时趋势，方向键查看" aria-valuemin="1"></div>
        <div id="diag-axis"></div></div>
      <p class="note">每柱一小时，含当前格；空格表示无样本，时间为 UTC+8。分位数为毫秒直方图上界，接收差含时钟偏移。速率按自然窗口已过秒数计算；采集时间不满整窗时会偏低。</p></div>
    </article>`;
    id('symbol').onchange = load;
    id('hours').onclick = event => {
      const next = Number(event.target.closest('button')?.dataset.hours);
      if (next && next !== hours) { hours = next; load(); }
    };
    id('metric').onchange = () => { if (last) plot(); };
    window.addEventListener('hashchange', () => { if (location.hash !== '#quality') active?.abort(); });
  }

  function grade(data) {
    id('score').textContent = price(data.score,1);
    id('gauge').style.setProperty('--arc', `${data.weight}%`);
    id('weight').textContent = `证据权重 ${data.weight} / 100`;
    id('days').textContent = `有覆盖依据 ${data.days} / 7 日`;
    id('measures').replaceChildren(...data.measures.map(({label,unit,weight,good,count,value}) => {
      const row = element('div'), known = Number.isFinite(value);
      const ratio = known ? `${price(value,2)}%` : '无依据';
      const line = element('progress');
      line.max = 100;
      line.value = value || 0;
      line.setAttribute('aria-label', label+' '+ratio);
      const fraction = known ? `${price(good,0)} / ${price(count,0)} ${unit}` : '未计入';
      row.append(element('span',`${label} · ${weight}`), line,
        element('strong',ratio,!known ? 'muted' : good < count ? 'neutral' : 'up'),element('small',fraction));
      return row;
    }));
    const o = data.origins || {};
    id('files').textContent = `${o.reports || 0} 份日包有来源汇总` + (o.untracked ? ` · ${o.untracked} 份旧记录未计入` : '');
    id('origins').replaceChildren(...[
      ['原始实时', o.realtime, o.checked], ['历史补录', o.backfill, o.checked], ['未知来源', o.unknown, o.checked],
      ['有过修订', o.revised, o.checked], ['独立一致', o.matched, o.compared]
    ].map(([label, n, total]) => {
      const item = element('div');
      item.append(element('dt', label), element('dd', total ? `${price(100*n/total,2)}%` : '—'),
        element('small', total ? `${price(n,0)} / ${price(total,0)} 根` : '无可用样本'));
      return item;
    }));
  }

  function plot() {
    const key = id('metric').value, points = last.trend, root = id('plot');
    const values = points.map(item => phases[key] ? item[key].p95 : item[key]);
    const max = Math.max(1,...values.filter(Number.isFinite));
    root.replaceChildren(...values.map(value => {
      const bar = element('span', null, value == null ? 'unknown' : '');
      if (value != null) bar.style.height = `${Math.max(2,100*value/max)}%`;
      return bar;
    }));
    root.setAttribute('aria-valuemax', values.length);
    const time = i => timeText(points[i].t).slice(0,11);
    id('axis').replaceChildren(...[0,points.length/2,points.length-1].map(i => element('span',time(i))));
    function inspect(index) {
      const i = Math.max(0, Math.min(values.length-1,index)), v = values[i];
      const text = v == null ? '无样本' : phases[key] ? ms(v) : key === 'rate' ? `${price(v,2)} 条/s` : `${v} 次`;
      id('hover').textContent = `${time(i)} · ${text}`;
      root.children[selected]?.classList.remove('selected');
      root.children[i].classList.add('selected');
      selected = i;
      root.setAttribute('aria-valuenow',i+1);
      root.setAttribute('aria-valuetext',id('hover').textContent);
    }
    root.onpointermove = root.onpointerdown = e => {
      const rect = root.getBoundingClientRect();
      inspect(Math.floor((e.clientX-rect.left)*values.length/rect.width));
    };
    root.onkeydown = e => {
      const target = {ArrowLeft:selected-1,ArrowRight:selected+1,Home:0,End:values.length-1}[e.key];
      if (Number.isInteger(target)) { e.preventDefault(); inspect(target); }
    };
    inspect(values.length-1);
  }

  function draw(data) {
    grade(data);
    const row = data.summary;
    id('clock').textContent = `交易所时差 ${ms(data.clockOffsetMs)}`;
    const volume = element('div');
    volume.append(element('dt', `接收 ${price(row.events,0)} 条 · ${row.coveredHours}/${data.hours} 小时格`),
      element('dd', `${price(row.rate,2)} 条/s`), element('small', `重连 ${price(row.reconnects,0)} 次`));
    id('summary').replaceChildren(volume,...Object.entries(phases).map(([key,label]) => {
      const item = element('div'), v = row[key];
      item.append(element('dt', `${label} P95 · ${price(v.count,0)} 样本`),element('dd',ms(v.p95)),
        element('small',`P50 ${ms(v.p50)} · P99 ${ms(v.p99)}`));
      return item;
    }));
    plot();
  }

  async function load() {
    active?.abort();
    const ctrl = active = new AbortController(), symbol = id('symbol').value;
    for (const b of id('hours').children) b.setAttribute('aria-pressed',Number(b.dataset.hours) === hours);
    if (last?.symbol !== symbol || last?.hours !== hours) {
      id('body').hidden = true;
      id('status').hidden = false;
      id('status').textContent = '正在汇总最新观测…';
    }
    try {
      const params = new URLSearchParams({view:'diagnostics',symbol,hours});
      const data = await request(`/api/quality?${params}`, ctrl.signal);
      if (ctrl.signal.aborted) return;
      if (!data.ready || data.symbol !== symbol) throw new Error();
      last = data;
      draw(data);
      id('status').hidden = true;
      id('body').hidden = false;
    } catch {
      if (ctrl.signal.aborted) return;
      last = null;
      id('body').hidden = true;
      id('status').hidden = false;
      id('status').textContent = '诊断暂不可用，等待下一轮刷新。';
    }
  }

  function render(symbols) {
    const root = byId('qc-diagnostics');
    root.hidden = !symbols.length;
    if (root.hidden) return active?.abort();
    if (!id('symbol')) init(root);
    const select = id('symbol'), key = symbols.join(',');
    if (select.dataset.key !== key) {
      const before = select.value;
      select.replaceChildren(...symbols.map(s => new Option(s,s)));
      if (symbols.includes(before)) select.value = before;
      select.dataset.key = key;
    }
    load();
  }
  return {render};
})();
