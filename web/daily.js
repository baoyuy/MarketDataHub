'use strict';

window.DailyDesk = (() => {
  const id = key => byId('daily-'+key);
  const channels = {telegram:'Telegram',wecom:'企业微信',feishu:'飞书'};
  const delivery = {web:'仅站内',queued:'等待推送',sending:'正在推送',sent:'已推送',off:'未投递',failed:'推送失败',partial:'部分送达'};
  const index = {idle:'当时已入仓',building:'建仓中',waiting:'暂停',error:'部分异常',unavailable:'不可用'};
  const number = n => price(n,0);
  const signed = n => (n > 0 ? '+' : '')+compact(n);
  const ratio = n => n == null ? '—' : `${price(n,2)}%`;
  const score = n => (n > 0 ? '+' : '')+price(n,3);
  const columns = [
    ['changePct','涨跌幅',n => percent(n),true], ['turnover','成交额',n => compact(n)], ['rangePct','振幅',ratio],
    ['oiPct','持仓变化',n => percent(n),true], ['fundingPct','极值费率',n => percent(n,4),true],
    ['netFlow','主动净流',signed,true], ['largeNet','大单净流',signed,true],
    ['longUsd','多头强平',n => compact(n)], ['shortUsd','空头强平',n => compact(n)],
    ['tradeMinutes','成交分钟',number], ['conflicts','冲突',number], ['bars','5m 根数',number]
  ];
  let active = false, sending = false, draft = false, controller, data, selected = '', onScreen = '', descending = true;
  let queuedDay = '';

  function mount() {
    byId('daily').innerHTML = `
      <article class="panel">
        <div class="panel-heading"><h1>研究日报</h1><span id="daily-status" class="tag">正在读取…</span></div>
        <form id="daily-form">
          <label>已归档日期<select id="daily-history"></select></label>
          <label>查询日期 · UTC<input type="date" id="daily-day" min="2017-01-01" required></label>
          <button id="daily-query" type="submit" class="primary-button">查看日报</button>
          <button id="daily-generate" type="button" disabled>补报此日</button>
        </form>
        <div class="day-line">
          <label><input type="checkbox" id="daily-notify" disabled>同步新自动日报到外部通道</label>
          <span id="daily-channels"></span>
        </div>
        <p class="note">每日 UTC 00:15 起生成昨日快照。可补报最近 90 个完整 UTC 日，保存后不再改写。仅自动日报会尝试推送一次，手动补报不外发。</p>
        <p role="status" id="daily-message" hidden></p>
        <div id="daily-jobs" hidden></div>
      </article>
      <article class="panel" id="daily-empty" hidden><p class="note"></p></article>
      <section id="daily-content" hidden>
        <article class="panel day-hero">
          <div class="panel-heading"><h2 id="daily-title"></h2><a class="link" id="daily-csv" download>逐币 CSV ↓</a></div>
          <div class="day-headline">
            <div id="daily-breadth"></div><dl id="daily-summary"></dl>
          </div>
          <dl id="daily-leaders"></dl>
          <div id="daily-warnings"></div>
        </article>
        <article class="panel">
          <div class="panel-heading"><h2>逐币观察</h2>
            <div class="day-sort"><select id="daily-sort" aria-label="按字段排序"></select><button id="daily-direction">降序 ↓</button></div>
          </div>
          <div class="table-wrap" id="daily-table" role="region" aria-label="逐币数据表" tabindex="0">
            <table><thead id="daily-head"></thead><tbody id="daily-rows"></tbody></table>
          </div>
          <p class="note">币安 USDT 永续 · 金额单位 USDT。交易按成交时间计算，单笔聚合成交额 ≥ 10 万为大单。强平仅为公开快照，缺失用 — 表示。表格可横向滚动。</p>
        </article>
        <div class="day-pair">
          <article class="panel">
            <div class="panel-heading"><h2>日内因子表现</h2><span class="tag">前瞻 5m</span></div>
            <div class="table-wrap" role="region" aria-label="因子表现表" tabindex="0">
              <table><thead><tr><th>因子</th><th>样本</th><th>当日 IC</th><th>前日</th><th>变化</th></tr></thead><tbody id="daily-factors"></tbody></table>
            </div>
            <p class="note">合并各币的连续 5 分钟样本，对照下一根开收毛收益。至少 6 对且双方有波动。只与前一 UTC 日同方法、同币池的已存日报比较。</p>
          </article>
          <article class="panel">
            <div class="panel-heading"><h2>采集与归档 · 生成时</h2><span class="tag" id="daily-index"></span></div>
            <dl id="daily-quality"></dl>
            <p class="note">覆盖率相对每币 288 根。核对取各币最近成功的合约 1m 日包；归档按提交日期统计整个项目，磁盘净增含同卷其他写入及清理。</p>
          </article>
        </div>
        <article class="panel" id="daily-official">
          <div class="panel-heading"><h2>官方 1m 日包核对</h2><a href="#quality" class="link" id="daily-official-link">查看数据质量 →</a></div>
          <div class="table-wrap" role="region" aria-label="生成时和后续核对对照表" tabindex="0">
            <table><thead><tr><th>统计时点 · UTC+8</th><th>已核对合约</th><th>核对行</th><th>补入</th><th>差异</th><th>独立比较</th><th>独立匹配</th></tr></thead>
              <tbody><tr id="daily-frozen"></tr><tr id="daily-latest"></tr></tbody></table>
          </div>
          <p class="note" id="daily-official-note"></p>
        </article>
        <details class="panel" id="daily-proof">
          <summary>快照指纹与研究口径</summary>
          <p id="daily-meta"></p><code id="daily-fingerprint"></code>
          <p>按生成时关注列表和最新已收盘版本复盘，并非当时已知信号。仅首尾齐全的合约计入涨跌；成交额与振幅需 288 根完整。流量、大单和强平合计仅覆盖已观测数据。</p>
          <p>持仓变化比较 00:00 与 23:55，费率取当日实际结算中绝对值最大的一次，保留符号。振幅 ≥ 10%、绝对费率 ≥ 0.05%、绝对持仓变化 ≥ 10% 或持仓与价格反向且持仓变化 ≥ 2% 会标注。仅供研究。</p>
        </details>
      </section>`;
    for (const [key,name] of columns) id('sort').add(new Option(name,key));
    id('sort').onchange = () => { descending = true; table(); };
    id('direction').onclick = () => { descending = !descending; table(); };
    id('day').oninput = () => {
      controller?.abort();
      draft = true;
      id('empty').hidden = id('content').hidden = true;
      id('generate').disabled = true;
      id('status').textContent = '等待查询';
      message('日期已更改，请点击“查看日报”。');
    };
    id('form').onsubmit = event => { event.preventDefault(); choose(id('day').value); };
    id('history').onchange = () => choose(id('history').value);
    id('notify').onchange = () => write({action:'notify',enabled:id('notify').checked});
    id('generate').onclick = () => write({action:'generate',day:selected});
  }

  function message(text, bad = false) {
    id('message').textContent = text;
    id('message').hidden = !text;
    id('message').classList.toggle('down',bad);
  }

  function metric(label, text, hint, tone = '') {
    const box = element('div');
    box.append(element('dt',label),element('dd',text,tone));
    if (hint) box.append(element('small',hint));
    return box;
  }

  function headline({summary:s,rows}) {
    const width = id('breadth');
    const track = element('div',null,'day-track');
    const labels = element('div',null,'day-legend');
    for (const [key,name,tone] of [['up','涨','up'],['flat','平','muted'],['down','跌','down']]) {
      const part = element('span',null,tone);
      part.style.flexGrow = s[key] || 0;
      track.append(part);
      labels.append(element('span',`${name} ${number(s[key])}`,tone));
    }
    width.replaceChildren(element('span',`涨跌中位 · ${s.valid}/${s.symbols} 个合约`, 'muted'),
      element('strong',percent(s.medianPct),side(s.medianPct)),track,labels);
    const scope = n => `${n} 个合约有观测`;
    id('summary').replaceChildren(metric('全天成交额',compact(s.turnover),`${s.turnoverSymbols} 个完整合约`),
      metric('主动净流',signed(s.netFlow),scope(s.tradeSymbols),side(s.netFlow)),
      metric('大单净流',signed(s.largeNet),scope(s.tradeSymbols),side(s.largeNet)),
      metric('强平快照',compact(s.liquidations),scope(s.forceSymbols)));
    const leader = (label,key,rank = n => n) => {
      const top = rows.filter(r => r[key] != null).sort((a,b) => rank(b[key])-rank(a[key]))[0];
      const fmt = columns.find(([k]) => k === key)[2];
      return metric(label,top?.symbol || '—',top ? fmt(top[key]) : '无观测');
    };
    id('leaders').replaceChildren(leader('涨跌最高','changePct'),leader('涨跌最低','changePct',n => -n),
      leader('成交额最高','turnover'),leader('持仓变化最大','oiPct',Math.abs),leader('绝对费率最高','fundingPct',Math.abs));
  }

  function table() {
    if (!data?.report) return;
    const sort = id('sort').value;
    const header = element('tr');
    header.append(element('th','合约'));
    for (const [key,label] of columns) {
      const th = element('th',label);
      if (key === sort) th.setAttribute('aria-sort',descending ? 'descending' : 'ascending');
      header.append(th);
    }
    header.append(element('th','风险与缺口'));
    id('direction').textContent = descending ? '降序 ↓' : '升序 ↑';
    id('head').replaceChildren(header);
    const rows = [...data.report.rows].sort((a,b) => {
      if (a[sort] == null || b[sort] == null) return Number(a[sort] == null)-Number(b[sort] == null);
      return (descending ? -1 : 1)*(a[sort]-b[sort]);
    });
    id('rows').replaceChildren(...rows.map(row => {
      const tr = element('tr');
      tr.append(element('td',row.symbol));
      for (const [key,,fmt,tone] of columns) {
        const td = element('td',fmt(row[key]),tone ? side(row[key]) : '');
        if (row[key] != null) td.title = key === 'fundingPct' ? `${timeText(row.fundingTime,true)} UTC+8` : String(row[key]);
        tr.append(td);
      }
      tr.append(element('td',row.risk.join(' · ') || '—',row.risk.length ? 'day-warning' : 'muted'));
      return tr;
    }));
    const sorted = columns.findIndex(([key]) => key === sort)+1;
    const pinned = header.firstChild.offsetWidth, cell = header.children[sorted];
    id('table').scrollTo(Math.max(0,cell.offsetLeft-pinned),0);
  }

  function stats(report) {
    id('factors').replaceChildren(...report.factors.map(f => {
      const tr = element('tr');
      const ic = element('span',score(f.ic),`day-ic ${side(f.ic)}`);
      if (f.ic != null) ic.style.setProperty('--daily-scale',`${Math.abs(f.ic)*100}%`);
      const td = element('td');
      td.append(ic);
      tr.append(element('td',f.name),element('td',number(f.n)),td,element('td',score(f.previousIc),'muted'),
        element('td',score(f.deltaIc),side(f.deltaIc)));
      return tr;
    }));
    const q = report.quality;
    id('index').textContent = index[q.warehouse] || '未知';
    id('quality').replaceChildren(metric('5m 覆盖',ratio(q.coveragePct),`${number(q.bars)} / ${number(q.expected)}`),
      metric('日包核对',number(q.checked),`${q.officialSymbols} 个合约`),metric('补入 / 差异',`${number(q.inserted)} / ${number(q.different)}`),
      metric('归档写入',bytes(q.archiveBytes),`${number(q.archiveRows)} 行`),metric('迟到行',number(q.lateRows)),metric('磁盘净增',bytes(q.diskDelta)));
    id('meta').textContent = `${report.method} · 数据截止 ${timeText(report.cutoff,true)} UTC+8 · SHA-256`;
    id('fingerprint').textContent = report.fingerprint;
  }

  function official(report, latest) {
    const line = (key,label,stamp,values) => {
      const name = element('td',label);
      name.append(element('small',stamp));
      id(key).replaceChildren(name,element('td',`${number(values?.officialSymbols)} / ${report.rows.length}`),
        ...['checked','inserted','different','compared','matched'].map(field => element('td',number(values?.[field]))));
    };
    line('frozen','生成时',`截止 ${timeText(report.cutoff,true)}`,report.quality);
    line('latest','后续核对（可能变化）',latest?.updated ? `最近成功 ${timeText(latest.updated,true)}` : '暂无成功核对',latest);
    const proof = latest?.evidenceSymbols < latest?.officialSymbols ? '部分核对缺少独立证据，比较与匹配数留空。' : '';
    id('official-note').textContent = `${latest?.automatic === false ? '当前已关闭自动核对。' : ''}启用后，自次日 UTC 06:00 起自动核对符合条件的关注合约。`+
      `后续栏取本报告币种各自最近一次成功结果，非增量，不改写快照。${proof}查询于 ${timeText(latest?.asOf,true)} UTC+8。`;
  }

  function draw() {
    const {ready,report,notify,jobs,days,earliest,yesterday,paused} = data;
    const job = jobs.find(j => j.day === selected);
    if (queuedDay === selected && job?.state !== 'pending' && !draft) {
      queuedDay = '';
      message(report ? `${selected} 日报已归档。` : '');
    }
    id('notify').checked = notify;
    id('notify').disabled = !ready || sending;
    id('channels').textContent = Object.entries(channels).map(([key,name]) =>
      `${name} ${data.channels[key]==='ready' ? '就绪' : data.channels[key]==='invalid' ? '配置异常' : '未就绪'}`).join(' · ');
    id('day').max = yesterday;
    if (!draft) id('day').value = selected;
    const options = [yesterday,...days.filter(d => d !== yesterday)];
    if (selected && !options.includes(selected)) options.push(selected);
    const key = options.join(',')+'|'+days.join(',');
    if (id('history').dataset.key !== key) {
      id('history').replaceChildren(...options.map(d => new Option(`${d}${d === yesterday ? ' · 昨日' : ''}${days.includes(d) ? ' ✓' : ''}`,d)));
      id('history').dataset.key = key;
    }
    id('history').value = selected;
    id('generate').disabled = !ready || sending || draft || !!report || !selected || selected < earliest || job?.state === 'pending';
    id('generate').textContent = job?.state === 'pending' ? '已排队' : job?.state === 'error' ? '重试补报' : '补报此日';
    id('jobs').hidden = !jobs.length && !paused;
    if (!id('jobs').hidden) {
      const lines = jobs.map(item => {
        const button = element('button',`${item.day} · ${item.message}`);
        button.onclick = () => choose(item.day);
        return button;
      });
      if (paused) lines.unshift(element('span','磁盘保护中，空间恢复后继续生成。'));
      id('jobs').replaceChildren(...lines);
    }
    if (draft) return;
    id('status').textContent = report ? `已归档 · ${delivery[data.delivery] || '仅站内'}` : ready ? '等待归档' : '未就绪';
    id('content').hidden = !report;
    id('empty').hidden = !!report;
    if (!report) {
      id('empty').firstChild.textContent = !ready ? '等待采集器初始化研究日报。' : `${selected} UTC 尚无日报。${job?.message || (selected < earliest ? '已超出可补报范围。' : '可在上方排队补报。')}`;
      return;
    }
    official(report,data.official);
    if (report.fingerprint === onScreen) return;
    id('title').textContent = `${report.day} UTC · 永续合约`;
    id('csv').href = `/api/daily?day=${report.day}&format=csv`;
    id('warnings').replaceChildren(...report.warnings.map(text => element('p',text)));
    id('warnings').hidden = !report.warnings.length;
    headline(report);
    table();
    stats(report);
    onScreen = report.fingerprint;
  }

  async function read() {
    controller?.abort();
    const ctrl = controller = new AbortController();
    try {
      const result = await request('/api/daily'+(selected ? '?day='+encodeURIComponent(selected) : ''),ctrl.signal);
      if (!active || ctrl.signal.aborted) return;
      data = result;
      selected ||= data.report?.day || data.yesterday;
      draw();
    } catch (error) {
      if (!ctrl.signal.aborted) message(error.message === 'HTTP 400' ? '日期或日报校验失败，请核对日期和备份。' : '读取失败，请稍后刷新。',true);
    } finally {
      if (controller === ctrl) controller = null;
    }
  }

  function choose(day) {
    draft = false;
    queuedDay = '';
    selected = day;
    id('day').value = day;
    id('status').textContent = '正在读取…';
    id('content').hidden = id('empty').hidden = true;
    id('generate').disabled = true;
    message('');
    return read();
  }

  async function write(payload) {
    if (sending || !data?.ready) return;
    sending = true;
    controller?.abort();
    id('generate').disabled = id('notify').disabled = true;
    try {
      await mutate('/api/daily',{method:'POST',body:JSON.stringify(payload)});
      queuedDay = payload.day || '';
      if (active) message(payload.action === 'generate' ? `${payload.day} 已排队，完成后自动显示。` : '推送设置已保存。');
    } catch (error) {
      id('notify').checked = data.notify;
      if (active) message(error.message,true);
    } finally {
      sending = false;
      if (active) read();
    }
  }

  function open(enter) {
    if (!id('form')) mount();
    active = true;
    if (sending || (!enter && (draft || controller))) return;
    return read();
  }

  function close() {
    active = false;
    controller?.abort();
  }

  return {open,close};
})();
