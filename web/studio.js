'use strict';

// Both views use one immutable response. A quote refresh never changes the
// decision time, universe or ranking under the reader's cursor.
window.Studio = (() => {
  const get = name => byId('studio-' + name);
  const validSymbol = s => typeof s === 'string' && /^[A-Z0-9]{1,32}USDT$/.test(s);
  const pairs = text => text.toUpperCase().replaceAll('/', '').split(/[,，\s]+/).filter(Boolean);
  const fields = ['frame','days','mode','horizon','oos','factor'];
  const savedKey = 'mdh.studio.v1';
  const finite = Number.isFinite;
  const clock = stamp => timeText(stamp,true).slice(0,16);
  const ic = n => finite(n) ? n.toFixed(3) : '—';
  const pct = n => finite(n) ? price(n,1)+'%' : '—';
  const names = n => price(n,0);
  let view, active = false, universe = [], catalog, definitions, pending, model, params, inspected;

  function mount() {
    byId('studio').innerHTML = `
      <form class="panel" id="studio-form">
        <div class="panel-heading">
          <h1 id="studio-title"></h1><span class="tag">收盘数据 · 只读研究</span>
        </div>
        <div class="st-controls">
          <label class="st-symbols">研究币池 · 首个为主币，最多 8 个
            <input id="studio-symbols" aria-describedby="studio-budget" placeholder="BTCUSDT, ETHUSDT" autocomplete="off" spellcheck="false" maxlength="320" required></label>
          <label class="st-factor">矩阵对比因子<select id="studio-factor" required></select></label>
          <label class="st-at">截止 · 北京时间，留空为当前
            <input id="studio-at" type="datetime-local" min="2017-01-01T08:00"></label>
          <label>周期<select id="studio-frame"><option>5m</option><option selected>15m</option><option>1h</option><option>4h</option></select></label>
          <label>回看天数<input id="studio-days" type="number" min="1" max="90" value="7" required></label>
          <label>信号口径<select id="studio-mode"><option value="asof">当时已知</option><option value="aligned">修订对照</option></select></label>
          <label>前瞻周期<select id="studio-horizon" required></select></label>
          <label>样本外比例<select id="studio-oos"><option value="20">20%</option><option value="30" selected>30%</option><option value="40">40%</option><option value="50">50%</option></select></label>
          <button class="primary-button" id="studio-run" type="submit" disabled>运行研究</button>
        </div>
        <div class="st-line"><span id="studio-budget"></span><button id="studio-now" type="button" hidden>清除截止时间</button></div>
        <details id="studio-watch"><summary>从关注列表选择 · 按选择顺序加入</summary><div id="studio-pairs"></div></details>
      </form>
      <div class="st-line st-status"><p id="studio-status" role="status"></p>
        <button type="button" id="studio-retry" hidden>重试</button>
        <button type="button" id="studio-csv" hidden>下载研究数据 CSV ↓</button>
      </div>
      <div id="studio-result" hidden>
        <p id="studio-scope"></p><div id="studio-warnings"></div>
        <div id="studio-factor-view">
          <article class="panel st-focus">
            <div class="panel-heading"><h2 id="studio-focus" tabindex="-1"></h2><span id="studio-stability" class="tag"></span></div>
            <dl class="st-kpis" id="studio-kpis"></dl>
            <p id="studio-description" class="note"></p>
          </article>
          <div class="st-charts">
            <article class="panel"><div class="panel-heading"><h2>前瞻衰减</h2><span class="tag">样本外 · IC / Rank IC</span></div>
              <div id="studio-decay"></div><p class="note">横条以零为中心，左右范围 −1 至 +1。前瞻长度以 K 线根数计。</p></article>
            <article class="panel"><div class="panel-heading"><h2>分组毛收益</h2><span id="studio-spread" class="tag"></span></div>
              <div id="studio-groups"></div><p class="note">样本外 · 按因子值由低到高分组。条长按本图最大绝对均值缩放，未计成本。</p></article>
          </div>
          <article class="panel">
            <div class="panel-heading"><h2>因子检验</h2>
              <div class="st-tools"><select id="studio-family" aria-label="因子分类"></select>
                <select id="studio-order" aria-label="因子排序"><option value="default">目录顺序</option>
                  <option value="ic">样本外 |IC|</option><option value="rankIc">样本外 |Rank IC|</option><option value="n">样本外有效数</option></select></div>
            </div>
            <div id="studio-stats" class="table-wrap" tabindex="0" role="region" aria-label="主币因子检验明细"></div>
            <p class="note">点击因子名查看上方衰减和分组，不改变矩阵的对比因子。IC 衡量线性相关，Rank IC 衡量秩相关；样本内外同号不代表稳定盈利。</p>
          </article>
          <article class="panel">
            <div class="panel-heading"><h2>因子相关热图</h2><span class="tag">样本外 · Pearson</span></div>
            <p id="studio-pair-value" class="st-readout" aria-live="polite"></p>
            <div id="studio-correlations" class="table-wrap" tabindex="0" role="region" aria-label="核心因子相关性，按方向键逐格查看"></div>
            <p class="note">色深表示相关系数的绝对值，绿色为正、红色为负。列号对应行号；点选、悬停或用方向键定位。</p>
          </article>
        </div>
        <div id="studio-matrix-view">
          <article class="panel st-focus">
            <div class="panel-heading"><h2>同一时点 · 市场宽度</h2><time id="studio-signal"></time></div>
            <dl class="st-kpis" id="studio-breadth"></dl>
            <p class="note" id="studio-matrix-note"></p>
          </article>
          <article class="panel">
            <div class="panel-heading"><h2 id="studio-ranking"></h2><div class="st-tools">
              <input id="studio-filter" type="search" placeholder="搜索币种" aria-label="搜索矩阵币种" autocomplete="off">
              <select id="studio-flags" aria-label="筛选市场特征"></select>
              <select id="studio-sort" aria-label="矩阵排序"><option value="value">因子值</option><option value="changePct">单根涨跌</option>
                <option value="netFlow">主动净额</option><option value="turnover">成交额</option><option value="ic">样本外 IC</option>
                <option value="rankIc">样本外 Rank IC</option><option value="n">样本外有效数</option></select>
              <button id="studio-direction" aria-label="切换排序方向" aria-pressed="false">降序 ↓</button>
            </div></div>
            <div id="studio-matrix" class="table-wrap" tabindex="0" role="region" aria-label="多币因子排名及样本内外对照"></div>
            <p class="note">金额为 USDT。按当前指标排序，空值始终在末尾。筛选仅改变排名和热图，不改变原始币池、市场宽度或下载范围。</p>
          </article>
          <article class="panel">
            <div class="panel-heading"><h2>同刻因子热图</h2><select id="studio-heat-family" aria-label="矩阵热图因子分类"></select></div>
            <div id="studio-heat" class="table-wrap" tabindex="0" role="region" aria-label="同一时点多币因子热图"></div>
            <p class="note">每列为一个因子，色深按所选币池内该列最大绝对值缩放。绿色为正、红色为负，不表示买卖建议。空值不参与比较。</p>
          </article>
        </div>
        <details class="panel st-method"><summary>研究口径与复现说明</summary>
          <p>信号使用已收盘 K 线，多等一根再决策。“当时已知”要求在决策前已收到，“修订对照”允许使用最新更正值，不能视作当时可得。未来收益只作事后评估。</p>
          <p>有效数只计能配对的观测。缺少凭证、缺口、波动不足或没有覆盖时相应数值留空，不当作零。每根 K 线滚动计算，前瞻窗口可能重叠，并非独立样本。反复查看样本外结果调参会削弱验证的独立性。</p>
          <p>只保存本机上次成功查询的配置，不保存历史截止时间或计算结果。市场修订、仓库回建都可能影响重算。</p>
        </details>
        <p class="st-hash">输入指纹 <code id="studio-fingerprint"></code></p>
      </div>`;
    get('form').onsubmit = event => { event.preventDefault(); run(); };
    get('form').oninput = edited;
    get('form').onkeydown = event => {
      if ((event.ctrlKey || event.metaKey) && event.key === 'Enter' && !get('run').disabled) {
        event.preventDefault(); get('form').requestSubmit();
      }
    };
    get('now').onclick = () => { get('at').value = ''; edited(); };
    get('pairs').onclick = event => {
      const symbol = event.target.closest('button')?.dataset.pair;
      if (!symbol) return;
      const selected = pairs(get('symbols').value);
      get('symbols').value = (selected.includes(symbol) ? selected.filter(s => s !== symbol) : selected.concat(symbol)).join(', ');
      edited();
    };
    get('csv').onclick = download;
    get('retry').onclick = loadCatalog;
    for (const key of ['family','order']) get(key).onchange = ranking;
    for (const key of ['filter','flags','sort','heat-family']) get(key).oninput = matrix;
    get('direction').onclick = () => {
      const ascending = get('direction').getAttribute('aria-pressed') !== 'true';
      get('direction').setAttribute('aria-pressed', String(ascending));
      get('direction').textContent = ascending ? '升序 ↑' : '降序 ↓';
      matrix();
    };
    get('stats').onclick = event => {
      const key = event.target.closest('button')?.dataset.focus;
      if (!key) return;
      inspect(key);
      get('focus').focus({preventScroll:true});
      get('focus').scrollIntoView({block:'center'});
    };
  }

  function message(text, error = false) {
    get('status').textContent = text;
    get('status').classList.toggle('neutral', error);
  }

  function budget() {
    const selected = pairs(get('symbols').value);
    const count = selected.length * get('days').valueAsNumber * ({'5m':288,'15m':96,'1h':24,'4h':6}[get('frame').value]);
    get('budget').textContent = `${selected.length} / 8 币 · ${names(count)} / 24,000 格 · 两种口径均延迟 1 根`;
    get('budget').classList.toggle('neutral', count > 24000 || selected.length > 8);
    get('now').hidden = !get('at').value;
    for (const button of get('pairs').children) {
      const picked = selected.includes(button.dataset.pair);
      button.setAttribute('aria-pressed', String(picked));
      button.disabled = !catalog || (!picked && selected.length >= 8);
    }
    return count;
  }

  function cancel() {
    pending?.abort();
    pending = null;
    get('run').disabled = !catalog;
    get('csv').disabled = false;
  }

  function edited() {
    budget();
    if (!catalog) return;
    cancel();
    model = params = null;
    delete byId('studio').dataset.ready;
    get('csv').hidden = get('result').hidden = true;
    message('条件已更改，请重新运行研究。');
  }

  function options(node, pairs) {
    const before = node.value;
    node.replaceChildren(...pairs.map(([key,label]) => new Option(label,key)));
    if (pairs.some(([key]) => String(key) === before)) node.value = before;
  }

  async function loadCatalog() {
    if (pending || catalog) return;
    const controller = pending = new AbortController();
    const timer = setTimeout(() => controller.abort(), 12000);
    message('正在读取因子目录…');
    for (const input of get('form').querySelectorAll('input,select')) input.disabled = true;
    get('retry').hidden = true;
    try {
      const data = await request('/api/factors', controller.signal);
      if (pending !== controller) return;
      options(get('horizon'), data.horizons.map(h => [h,h+' 根']));
      options(get('factor'), data.catalog.map(item => [item.key,`${item.group} · ${item.name}`]));
      const groups = [...new Set(data.catalog.map(x => x.group))].map(group => [group,group]);
      for (const key of ['family','heat-family']) options(get(key), [['','全部分类'], ...groups]);
      catalog = data.catalog;
      definitions = new Map(catalog.map(item => [item.key,item]));
      get('horizon').value = '3';
      if (definitions.has('momentum')) get('factor').value = 'momentum';
      let prefs;
      try { prefs = JSON.parse(localStorage.getItem(savedKey)); } catch { /* optional */ }
      for (const key of fields) {
        const value = prefs?.[key];
        if (typeof value === 'string' && (key === 'days' ? /^[1-9][0-9]?$/.test(value) && +value <= 90
          : [...get(key).options].some(o => o.value === value))) get(key).value = value;
      }
      if (typeof prefs?.symbols === 'string') {
        const saved = pairs(prefs.symbols);
        if (saved.length && saved.length <= 8 && saved.every(validSymbol)) get('symbols').value = saved.join(', ');
      }
      budget();
      message('选择币种后运行研究 · 首币检验全部因子，矩阵比较指定因子。');
    } catch {
      if (pending === controller) {
        get('retry').hidden = false;
        message('因子目录读取失败，请重试。',true);
      }
    } finally {
      clearTimeout(timer);
      if (pending === controller) {
        cancel();
        for (const input of get('form').querySelectorAll('input,select')) input.disabled = !catalog;
      }
    }
  }

  function parameters() {
    const symbols = pairs(get('symbols').value);
    if (!symbols.length || symbols.length > 8 || !symbols.every(validSymbol) || new Set(symbols).size !== symbols.length) {
      message('请填写 1–8 个不重复的 USDT 交易对，用逗号分隔。',true);
      return;
    }
    if (budget() > 24000) {
      message('超过 24,000 格，请减少天数、币种或选择更大周期。',true);
      return;
    }
    get('symbols').value = symbols.join(', ');
    const args = new URLSearchParams({symbols:symbols.join(',')});
    for (const key of fields) args.set(key, key === 'days' ? String(get(key).valueAsNumber) : get(key).value);
    if (get('at').value) {
      // HTML datetime-local has no offset. Never interpret it in the browser's zone.
      const stamp = Date.parse(get('at').value + '+08:00');
      if (!finite(stamp) || stamp > Date.now()) {
        message('请填写不晚于当前的北京时间。',true);
        return;
      }
      args.set('at',String(stamp));
    }
    return args;
  }

  async function response(args, signal) {
    const reply = await fetch(`/api/factors?${args}`, {signal, cache:'no-store'});
    if (reply.status === 401) location.replace('/login');
    if (!reply.ok) throw new Error((await reply.json().catch(() => ({}))).error || `HTTP ${reply.status}`);
    return reply;
  }

  async function run() {
    if (!catalog || !active) return;
    edited();
    const args = parameters();
    if (!args) return;
    const controller = pending = new AbortController();
    const timer = setTimeout(() => controller.abort(), 45000);
    get('run').disabled = true;
    message('正在对齐时间格并计算样本内外统计…');
    try {
      const result = await (await response(args,controller.signal)).json();
      if (pending !== controller) return;
      model = result;
      params = args;
      inspected = model.factor;
      get('filter').value = '';
      const flags = [...new Set(model.matrix.flatMap(row => row.flags))];
      options(get('flags'), [['','全部特征'], ...flags.map(flag => [flag,flag])]);
      render();
      const prefs = new URLSearchParams(args);
      prefs.delete('at');
      try { localStorage.setItem(savedKey,JSON.stringify(Object.fromEntries(prefs))); } catch { /* optional */ }
    } catch (error) {
      if (pending !== controller) return;
      model = params = null;
      message(error.name === 'AbortError' ? '计算超时，请缩小币池或缩短区间。' : `研究未完成：${error.message}`,true);
    } finally {
      clearTimeout(timer);
      if (pending === controller) cancel();
    }
  }

  async function download() {
    if (!model || pending) return;
    const args = new URLSearchParams(params);
    // Pin a previously rolling request before validating its fingerprint.
    args.set('at',String(model.asOf));
    args.set('format','csv');
    args.set('snapshot',model.fingerprint);
    const controller = pending = new AbortController();
    const timer = setTimeout(() => controller.abort(), 45000);
    get('csv').disabled = true;
    message('正在复核研究快照…');
    try {
      const blob = await (await response(args,controller.signal)).blob();
      if (pending !== controller) return;
      const link = element('a');
      link.href = URL.createObjectURL(blob);
      link.download = `${model.symbols[0]}-factors-${model.fingerprint.slice(0,12)}.csv`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href),1000);
      message('快照核对一致，已发起下载。');
    } catch (error) {
      if (pending === controller) message(`导出未完成：${error.message} 请重新运行后再试。`,true);
    } finally {
      clearTimeout(timer);
      if (pending === controller) cancel();
    }
  }

  function table(key, headers, rows) {
    const target = get(key);
    const node = element('table');
    const head = node.createTHead().insertRow();
    for (const label of headers) {
      const th = element('th',label);
      th.scope = 'col';
      head.append(th);
    }
    const body = node.createTBody();
    for (const cells of rows) {
      const tr = body.insertRow();
      for (const value of cells) {
        const td = tr.insertCell();
        td.append(value ?? '—');
      }
    }
    target.replaceChildren(node);
    if (!rows.length) target.append(element('p','没有符合条件的数据。','placeholder'));
    return node;
  }

  function kpis(key, rows) {
    get(key).replaceChildren(...rows.map(([label, text, color, description]) => {
      const box = element('div');
      box.append(element('dt',label),element('dd',text,color),element('small',description));
      return box;
    }));
  }

  function valueText(key, n) {
    if (!finite(n)) return '—';
    const unit = definitions.get(key).unit;
    if (unit === 'usd') return compact(n);
    if (unit === 'bps') return `${price(n,3)} bp`;
    if (unit === 'ratio') return percent(100*n,3);
    return price(n,3);
  }

  function colored(text, n) {
    return element('span',text,side(n));
  }

  function heat(text, n, scale = 1) {
    const node = element('span',text,`st-heat ${side(n)}`);
    if (finite(n) && scale > 0) node.style.setProperty('--intensity',`${Math.min(1,Math.abs(n)/scale)*40+3}%`);
    return node;
  }

  function bar(n, scale = 1) {
    const track = element('div',null,'st-track');
    track.setAttribute('aria-hidden','true');
    if (finite(n)) {
      const fill = element('i',null,side(n));
      fill.style.width = `${scale ? 50*Math.min(1,Math.abs(n)/scale) : 0}%`;
      track.append(fill);
    } else track.classList.add('st-missing');
    return track;
  }

  function stability({train, test}) {
    const a = train.ic, b = test.ic;
    if (!finite(a) || !finite(b)) return '不可比';
    return a*b > 0 ? '同号' : a*b < 0 ? '反号' : '含零';
  }

  // Sort only supplied values. Missing data is never neutral, even when
  // descending through an all-negative column or reversing the direction.
  function compare(read, ascending = false) {
    return (a,b) => {
      const x = read(a), y = read(b);
      if (!finite(x) || !finite(y)) return Number(finite(y))-Number(finite(x));
      return ascending ? x-y : y-x;
    };
  }

  function ranking() {
    const family = get('family').value, order = get('order').value;
    const rows = model.stats.filter(row => !family || definitions.get(row.key).group === family);
    if (order !== 'default') rows.sort(compare(row => finite(row.test[order]) ? Math.abs(row.test[order]) : null));
    table('stats',['主币因子','分类','内 · 有效','内 · IC','内 · Rank IC','外 · 有效','外 · 覆盖率','外 · IC','外 · Rank IC','IC 方向'],rows.map(row => {
      const {name, group, description} = definitions.get(row.key);
      const {train,test} = row;
      const button = element('button',name);
      button.dataset.focus = row.key;
      button.setAttribute('aria-pressed', String(row.key === inspected));
      button.title = description;
      return [button,group,names(train.n),colored(ic(train.ic),train.ic),colored(ic(train.rankIc),train.rankIc),
        names(test.n),pct(test.coveragePct),heat(ic(test.ic),test.ic),heat(ic(test.rankIc),test.rankIc),stability(row)];
    }));
  }

  function inspect(key) {
    const row = model.stats.find(item => item.key === key);
    if (!row) return;
    inspected = key;
    const {train,test,decay,groups} = row;
    const {name,description} = definitions.get(key);
    for (const button of get('stats').querySelectorAll('button')) button.setAttribute('aria-pressed',String(button.dataset.focus === key));
    get('focus').textContent = `${model.symbols[0]} · ${name}`;
    get('stability').textContent = `样本内外 IC · ${stability(row)}`;
    get('description').textContent = `${description}。前瞻 ${model.horizon} 根，周期 ${model.frame}。`;
    kpis('kpis',[
      ['样本外 IC',ic(test.ic),side(test.ic),`样本内 ${ic(train.ic)}`],
      ['样本外 Rank IC',ic(test.rankIc),side(test.rankIc),`样本内 ${ic(train.rankIc)}`],
      ['样本外有效数',names(test.n),'',`候选 ${names(test.expected)} · 覆盖 ${pct(test.coveragePct)}`],
      ['后续平均毛收益',percent(test.meanPct,3),side(test.meanPct),`样本内 ${percent(train.meanPct,3)}`]
    ]);
    get('decay').replaceChildren(...decay.map(point => {
      const line = element('div',null,'st-bars');
      const score = element('span');
      score.append(colored(ic(point.ic),point.ic),colored(ic(point.rankIc),point.rankIc));
      const tracks = element('div');
      tracks.append(bar(point.ic),bar(point.rankIc));
      line.append(element('b',`${point.horizon} 根`),tracks,score,element('small',`n ${names(point.n)}`));
      line.classList.toggle('st-selected',point.horizon === model.horizon);
      return line;
    }));
    const low = groups.find(item => item.group === 1)?.meanPct;
    const high = groups.find(item => item.group === 5)?.meanPct;
    const spread = finite(low) && finite(high) ? price(high-low,3)+' 个百分点' : '—';
    get('spread').textContent = `高−低 ${spread}`;
    const max = Math.max(0,...groups.map(g => Math.abs(g.meanPct || 0)));
    get('groups').replaceChildren(...groups.map(g => {
      const line = element('div',null,'st-bars');
      line.append(element('b',`Q${g.group}`),bar(g.meanPct,max),colored(percent(g.meanPct,3),g.meanPct),element('small',`n ${names(g.n)}`));
      return line;
    }));
    if (!groups.length) get('groups').append(element('p','有效样本不足，无法划分五组。','placeholder'));
  }

  function correlations() {
    const {keys, values, counts} = model.correlations;
    const labels = keys.map(key => definitions.get(key).name);
    const node = table('correlations',['核心因子', ...keys.map((_,i) => String(i+1))],labels.map((name,i) => [
      `${i+1} · ${name}`,...values[i].map((value,j) => {
        const cell = heat(finite(value) ? value.toFixed(2) : '—',value);
        cell.title = `${name} × ${labels[j]} · ${ic(value)} · 配对 ${names(counts?.[i]?.[j])}`;
        if (i === j) cell.classList.add('st-self');
        return cell;
      })
    ]));
    const region = get('correlations');
    get('pair-value').textContent = '选择单元格查看相关系数。';
    let row = 0, column = keys.length > 1 ? 1 : 0;
    function select(i,j,scroll = false) {
      if (!keys.length) return;
      row = Math.max(0,Math.min(keys.length-1,i));
      column = Math.max(0,Math.min(keys.length-1,j));
      node.querySelector('.st-active')?.classList.remove('st-active');
      const td = node.tBodies[0].rows[row].cells[column+1];
      td.classList.add('st-active');
      get('pair-value').textContent = td.firstElementChild.title;
      if (scroll) td.scrollIntoView({block:'nearest',inline:'center'});
    }
    node.onpointerover = node.onclick = event => {
      const cell = event.target.closest('td');
      if (cell?.cellIndex > 0) select(cell.parentNode.sectionRowIndex, cell.cellIndex-1);
    };
    region.onkeydown = event => {
      const delta = {ArrowLeft:[0,-1],ArrowRight:[0,1],ArrowUp:[-1,0],ArrowDown:[1,0]}[event.key];
      if (!Array.isArray(delta)) return;
      event.preventDefault();
      select(row+delta[0],column+delta[1],true);
    };
    select(row,column);
  }

  function matrix() {
    const filter = get('filter').value.trim().toUpperCase().replace('/', ''), flag = get('flags').value;
    const sort = get('sort').value, asc = get('direction').getAttribute('aria-pressed') === 'true';
    const key = model.factor;
    const read = row => sort === 'value' ? row.values[key] : ['ic','rankIc','n'].includes(sort) ? row.test[sort] : row[sort];
    const rows = model.matrix.filter(row => row.symbol.includes(filter) && (!flag || row.flags.includes(flag))).sort(compare(read,asc));
    const name = definitions.get(key).name;
    get('ranking').textContent = `${name} · ${rows.length} / ${model.matrix.length} 币`;
    table('matrix',['合约',name,'单根涨跌','主动净额','成交额','市场状态','特征','内 · IC','外 · IC','外 · Rank IC','IC 方向','外 · 有效','外 · 覆盖率'],rows.map(row => {
      const value = row.values[key];
      return [row.symbol,colored(valueText(key,value),value),colored(percent(row.changePct,3),row.changePct),
        colored(compact(row.netFlow),row.netFlow),compact(row.turnover),row.regime,row.flags.join(' · ') || '—',
        colored(ic(row.train.ic),row.train.ic),heat(ic(row.test.ic),row.test.ic),heat(ic(row.test.rankIc),row.test.rankIc),
        stability(row),names(row.test.n),pct(row.test.coveragePct)];
    }));
    const family = get('heat-family').value;
    const items = catalog.filter(item => !family || item.group === family);
    const scales = items.map(item => Math.max(0,...model.matrix.map(row => Math.abs(row.values[item.key] || 0))));
    const grid = table('heat',['合约',...items.map(item => item.name)],rows.map(row => [row.symbol,...items.map((item,i) => {
      const n = row.values[item.key];
      const cell = heat(valueText(item.key,n),n,scales[i]);
      cell.title = `${row.symbol} · ${item.name} · ${finite(n) ? n : '无观测'}${item.unit === 'usd' ? ' USDT' : ''}`;
      return cell;
    })]));
    items.forEach((item,i) => { grid.tHead.rows[0].cells[i+1].title = item.description; });
  }

  function render() {
    const {symbols,frame,start,end,split,step,horizon,fingerprint,warnings,breadth,mode} = model;
    const modeName = mode === 'asof' ? '当时已知' : '修订对照';
    get('scope').textContent = `${symbols.join(' · ')}　${frame} · 前瞻 ${horizon} 根 · ${modeName}　${clock(start)} 至 ${clock(end)} · 样本外自 ${clock(split)} 起（北京）`;
    get('warnings').replaceChildren(...warnings.map(text => element('p',text,'study-warning')));
    get('fingerprint').textContent = fingerprint;
    get('signal').textContent = `信号开盘 ${clock(end-2*step)} · 决策 ${clock(end)} UTC+8`;
    const total = breadth.valid;
    const width = n => total ? `占有效币种 ${pct(100*n/total)}` : '暂无有效币种';
    kpis('breadth',[
      ['收涨',names(breadth.up),'up',width(breadth.up)],['收跌',names(breadth.down),'down',width(breadth.down)],
      ['走平',names(breadth.flat),'',width(breadth.flat)],['有效币种',`${names(total)} / ${names(breadth.total)}`,'','全池同一信号时点']
    ]);
    get('matrix-note').textContent = `${definitions.get(model.factor).name}：${definitions.get(model.factor).description}。特征为统计描述，不代表交易建议。`;
    inspect(inspected);
    ranking();
    correlations();
    matrix();
    message(`快照 ${fingerprint.slice(0,12)} · 切换视图沿用本次结果，手动运行才会重算。`);
    get('csv').hidden = get('result').hidden = false;
    byId('studio').dataset.ready = 'true';
  }

  function open(symbol, symbols, enter, page) {
    if (!get('form')) {
      mount();
      get('symbols').value = [...new Set([symbol, ...symbols.map(item => item.symbol)].filter(validSymbol))].slice(0,3).join(', ');
    }
    if (!active || enter || view !== page) {
      active = true;
      view = page;
      byId('studio').dataset.view = view;
      get('title').textContent = view === 'matrix' ? '多币矩阵' : '因子研究中心';
      get('factor-view').hidden = view === 'matrix';
      get('matrix-view').hidden = view !== 'matrix';
      if (!catalog) loadCatalog();
    }
    const watch = symbols.map(item => item.symbol).filter(validSymbol);
    if (universe.join(',') !== watch.join(',')) {
      universe = watch;
      get('pairs').replaceChildren(...watch.map(name => {
        const button = element('button',name);
        button.type = 'button';
        button.dataset.pair = name;
        return button;
      }));
    }
    get('watch').hidden = !universe.length;
    budget();
  }

  function close() {
    active = false;
    if (!get('form')) return;
    if (pending) message(model ? '导出已取消，保留上次结果。' : '尚未完成计算，请重新运行。');
    cancel();
  }

  return {open, close};
})();
