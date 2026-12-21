'use strict';

// The research ledger is independent of the live forecast ledger. Only the local
// analyst publishes reports; no model credentials or generation run in the page.
window.AIDesk = (() => {
  let listJob, briefJob, accessJob, auditJob, tokenTimer, picked, activeReport, next, latest, anchorPoint;
  let errorsOnly = false, pages = [null];
  const verdicts = { pending:'待核验', unverified:'到期缺证', correct:'命中', wrong:'错判' };
  const pct = n => Number.isFinite(n) ? `${Number(n.toFixed(2))}%` : '—';
  const stamp = t => timeText(t, true).slice(0, -3);
  const compactTime = t => timeText(t).slice(0, -3);
  const anchorTime = report => Math.floor(report.asOf / 300000) * 300000;
  const chartReady = symbol => state.symbols.some(s => s.symbol === symbol && s.quote.source === 'database');

  function button(label, onclick, cls = 'ai-action') {
    const item = element('button', label, cls);
    item.onclick = onclick;
    return item;
  }

  function verdict(report) {
    const state = report.result.state;
    return element('span', verdicts[state], `tag ai-${state}`);
  }

  function init() {
    byId('ai-all').onclick = () => filter(false);
    byId('ai-wrong').onclick = () => filter(true);
    byId('ai-symbol').onchange = () => filter(errorsOnly);
    byId('ai-latest').onclick = () => filter(errorsOnly);
    byId('ai-more').onclick = () => { if (next) load([...pages, next]); };
    byId('ai-newer').onclick = () => { if (pages.length > 1) load(pages.slice(0,-1)); };
    byId('ai-brief').onclick = () => {
      if (anchorPoint) return; // Preserve the original page and the selected report.
      setSymbols(state.symbol);
      filter(false, false);
    };
    byId('ai-settings').onclick = showAccess;
    byId('ai-rotate').onclick = () => access('rotate');
    byId('ai-revoke').onclick = () => access('revoke');
    byId('ai-dismiss').onclick = byId('ai-done').onclick = dismiss;
    byId('ai-access').oncancel = dismiss;
    byId('ai-token').onclick = event => event.target.select();
    byId('ai-copy-key').onclick = event => copy(event.currentTarget, byId('ai-token'));
    window.addEventListener('pagehide', dismiss);
  }

  function resetBrief() {
    briefJob?.abort();
    briefJob = latest = anchorPoint = null;
    byId('ai-brief').hidden = true;
    byId('ai-brief-body').replaceChildren();
    chart.aiLevels(null);
  }

  function anchor(report, at) {
    anchorPoint = {report, at};
    picked = report.id;
  }

  // A report's fixed levels replace the moving study levels only after the chart
  // has actually pinned the requested bar. Never project them onto earlier bars.
  function cursor(at, pinned) {
    const bar = byId('ai-brief'), body = byId('ai-brief-body');
    const frozen = pinned && at === anchorPoint?.at && anchorPoint.report.symbol === state.symbol;
    const r = frozen ? anchorPoint.report : !at && latest?.symbol === state.symbol ? latest : null;
    chart.aiLevels(frozen ? r.levels : null);
    bar.hidden = !r && (Boolean(at) || !latest);
    if (bar.hidden) return;
    if (!r || !r.id) {
      body.textContent = `${state.symbol} · ${latest.message}`;
    } else if (frozen) {
      const lines = r.levels.map(level => `${level.label} ${price(level.price)}`);
      body.textContent = `#${r.id} · ${at === r.due ? '到期' : '快照'}回看 · 快照 ${timeText(r.asOf)} · K 线截至 ${timeText(at)} · ${lines.join('　') || '查看报告'}`;
    } else {
      const text = r.due <= state.generatedAt ? '历史报告' : '最新报告';
      body.replaceChildren(element('time', `${text} · ${compactTime(r.asOf)}`),
        element('b', `1h ${r.direction}`, directionTone(r.direction)), element('span', r.headline), verdict(r));
    }
  }

  async function brief(detail) {
    if (detail.quote.source !== 'database' || Terminal.cutoff()) return;
    briefJob?.abort();
    const job = briefJob = new AbortController(), symbol = detail.symbol;
    const timer = setTimeout(() => job.abort(), 9000);
    try {
      const data = await request(`/api/ai/reports?symbol=${encodeURIComponent(symbol)}&limit=1`, job.signal);
      if (job !== briefJob) return;
      latest = data.items[0] || {symbol, message:'暂无报告 · 连接本地 Codex'};
    } catch {
      if (job !== briefJob) return;
      latest = {symbol, message:'暂无可用报告 · 前往研究中心'};
    } finally {
      clearTimeout(timer);
      if (job === briefJob && !Terminal.historical()) cursor(null);
    }
  }

  function setSymbols(value = byId('ai-symbol').value, reports = []) {
    const select = byId('ai-symbol');
    const symbols = new Set([...state.symbols.map(s => s.symbol), ...state.watchlist.map(s => s.symbol),
      ...reports.map(r => r.symbol), ...Array.from(select.options, opt => opt.value), value]);
    symbols.delete('');
    if (select.options.length !== symbols.size + 1) {
      select.replaceChildren(new Option('全部合约', ''), ...[...symbols].sort().map(s => new Option(s, s)));
    }
    select.value = value;
  }

  function filter(errors, reload = true) {
    auditJob?.abort();
    errorsOnly = errors;
    pages = [null];
    picked = null;
    byId('ai-all').setAttribute('aria-pressed', String(!errors));
    byId('ai-wrong').setAttribute('aria-pressed', String(errors));
    byId('ai-stats').hidden = true;
    byId('ai-archive').hidden = true;
    byId('ai-report').replaceChildren(element('p', '正在读取研究记录…', 'muted'));
    activeReport = null;
    if (reload) load();
  }

  function select(report, manual = false) {
    if (manual) picked = report.id;
    for (const node of byId('ai-list').children) {
      node.setAttribute('aria-pressed', String(Number(node.dataset.report) === report?.id));
    }
    const reader = byId('ai-report');
    const key = report ? `${report.id}:${report.result.state}:${chartReady(report.symbol)}` : null;
    if (!key || key !== activeReport) {
      auditJob?.abort();
      reader.replaceChildren(report ? article(report) : empty());
      activeReport = key;
    }
    if (manual && matchMedia('(max-width: 800px)').matches) {
      reader.focus({preventScroll:true});
      reader.scrollIntoView({block:'start'});
    }
  }

  function listing(items) {
    const list = byId('ai-list');
    const key = items.map(r => `${r.id}:${r.result.state}`).join(',');
    if (key === list.dataset.records) return;
    list.dataset.records = key;
    list.replaceChildren(...items.map(r => {
      const entry = button(null, () => select(r, true), 'ai-entry');
      entry.dataset.report = r.id;
      const row = element('span', null, 'ai-row');
      row.append(asset(r.symbol), element('b', r.direction, directionTone(r.direction)), verdict(r));
      entry.append(row, element('span', r.headline), element('time', `${compactTime(r.publishedAt)} · ${r.author} · #${r.id}`));
      return entry;
    }));
    list.scrollTop = 0;
  }

  async function load(targetPages = pages) {
    listJob?.abort();
    const changePage = targetPages !== pages;
    const job = listJob = new AbortController();
    const timer = setTimeout(() => job.abort(), 10000);
    const symbol = byId('ai-symbol').value;
    const scope = new URLSearchParams(symbol ? {symbol} : {});
    const params = new URLSearchParams(scope);
    params.set('limit', '20');
    if (errorsOnly) params.set('errors', '1');
    if (targetPages.at(-1)) params.set('before', targetPages.at(-1));
    const error = byId('ai-error');
    byId('ai-newer').disabled = byId('ai-more').disabled = true;
    try {
      const [data, stats] = await Promise.all([
        request(`/api/ai/reports?${params}`, job.signal), request(`/api/ai/evaluation?${scope}`, job.signal)
      ]);
      if (job !== listJob) return;
      let report = !changePage && data.items.find(r => r.id === picked);
      if (!changePage && picked && !report) {
        const id = picked;
        report = await request(`/api/ai/reports?id=${id}`, job.signal);
        if (job !== listJob || picked !== id) return;
      }
      // Commit navigation only after a successful response. A failed page can be retried.
      if (changePage) picked = null;
      pages = targetPages;
      next = data.next;
      setSymbols(symbol, data.items);
      error.hidden = true;
      byId('ai-archive').hidden = !data.items.length && pages.length === 1;
      byId('ai-more').hidden = !next;
      byId('ai-newer').hidden = pages.length === 1;
      renderStats(stats);
      listing(data.items);
      select(report || data.items[0]);
    } catch (reason) {
      if (job !== listJob) return;
      error.hidden = false;
      error.textContent = `研究记录没有更新 · ${job.signal.aborted ? '请求超时' : reason.message}。点击右上角刷新重试。`;
      if (!activeReport) byId('ai-report').replaceChildren();
    } finally {
      clearTimeout(timer);
      if (job === listJob) byId('ai-newer').disabled = byId('ai-more').disabled = false;
    }
  }

  function open() {
    setSymbols();
    load();
  }

  function close() {
    listJob?.abort();
    auditJob?.abort();
    listJob = null;
    dismiss();
  }

  function metric(name, value, note, tone) {
    const cell = element('div', null, 'ai-metric');
    cell.append(element('span', name), element('strong', value, tone));
    if (note) cell.append(element('small', note));
    return cell;
  }

  function renderStats(data) {
    const stats = byId('ai-stats'), reduced = data.nonOverlapping;
    const score = (title, sample) => metric(title, accuracyText(sample), `命中 ${sample.correct} / ${sample.total} 次`);
    const breakdown = element('div', null, 'ai-breakdown');
    for (const d of data.byDirection) {
      const row = element('div');
      const meter = element('div');
      const fill = element('span', null, directionTone(d.direction));
      fill.style.width = `${d.accuracyPct || 0}%`;
      meter.append(fill);
      row.append(element('span', d.direction), meter, element('span', `${d.correct} / ${d.total}`),
        element('b', pct(d.accuracyPct)));
      breakdown.append(row);
    }
    stats.replaceChildren(metric('全部发布', data.issued, `待核验 ${data.pending} · 缺证 ${data.unverified}`),
      score('1h 方向命中率', data), score('非重叠样本命中率', reduced), breakdown,
      element('p', '仅统计已发布并核验的快照方向，不受错判筛选影响。发布时间可晚于快照最多 5 分钟；非重叠口径排除同一合约窗口重叠的记录。'));
    stats.hidden = false;
  }

  function empty() {
    const panel = element('div', null, 'panel ai-empty');
    if (errorsOnly || pages.length > 1) {
      panel.append(element('h2', errorsOnly ? '目前没有可复盘的错判' : '没有更早的报告'),
        button('查看全部报告', () => filter(false)));
      return panel;
    }
    const symbol = byId('ai-symbol').value || state.symbol || 'BTCUSDT';
    panel.append(element('h2', `${byId('ai-symbol').value || '这里'}还没有研究报告`),
      element('p', '在本地用 Codex 读取行情、检查证据。确认后发布到这里，等待到期核验。'));
    const steps = element('ol');
    for (const [title, sample] of [
      ['连接数据源', '安装 marketdatahub-analyst Skill，在本地终端配置研究凭据。'],
      ['在 Codex 中分析', `$marketdatahub-analyst 分析 ${symbol} 的 1h 方向、反证与失效条件，先不发布。`],
      ['确认后留档', `$marketdatahub-analyst 确认发布刚才的 ${symbol} 报告。`]
    ]) {
      const step = element('li');
      step.append(element('strong', title), element('p', sample));
      steps.append(step);
    }
    panel.append(steps, button('配置本地接入', showAccess, 'primary-button'));
    return panel;
  }

  function section(title) {
    const node = element('section', null, 'panel ai-card');
    node.append(element('h2', title));
    return node;
  }

  function note(title, text, cls = '') {
    const block = element('div', null, `ai-note ${cls}`);
    block.append(element('h3', title), element('p', text || '未提供'));
    return block;
  }

  function evidence({id, evidence:data, forecast}) {
    const panel = section('快照证据');
    if (data.warnings.length) panel.append(note('数据限制', data.warnings.join('；'), 'ai-warning'));
    const facts = element('div', null, 'ai-facts');
    facts.append(metric('市场阶段', data.stage), metric('1h 持仓变化', percent(data.oiChange1h), null, side(data.oiChange1h)),
      metric('1h 主动净额 · USDT', compact(data.net1h), null, side(data.net1h)));
    panel.append(facts);
    const model = forecast?.horizons?.['1h'];
    if (model?.estimates) {
      const parts = ['上涨','震荡','下跌'].map(key => `${key} ${pct(model.estimates[key])}`);
      panel.append(element('p', `规则估计：${parts.join('　')}。区间宽度为基准价上下各 ${model.atrMultiple} × 15m ATR，不是校准概率。`, 'muted'));
    }
    const split = element('div', null, 'ai-split');
    for (const [legend, items, cls] of [['多方证据', data.bull, 'up'], ['空方证据', data.bear, 'down']]) {
      split.append(note(legend, items.join('\n') || '暂无明确证据', cls));
    }
    panel.append(split);
    if (data.frames.length) {
      const box = element('div', null, 'table-wrap'), table = element('table');
      table.setAttribute('aria-label', '快照多周期指标');
      const header = table.createTHead().insertRow();
      for (const title of ['周期','方向','收盘价','EMA 9','EMA 21','ATR 14','RSI 14']) header.append(element('th', title));
      const body = table.createTBody();
      for (const f of data.frames) {
        const row = body.insertRow();
        for (const value of [f.frame, f.bias, price(f.close), price(f.ema9), price(f.ema21), price(f.atr14), price(f.rsi14, 1)]) {
          row.append(element('td', value ?? '—'));
        }
      }
      box.append(table);
      panel.append(box);
    }
    const audit = element('details');
    audit.append(element('summary', '检查快照数据质量与原始分析'));
    audit.ontoggle = () => {
      if (audit.open && !audit.dataset.loaded) loadAudit(audit, id);
    };
    panel.append(audit);
    return panel;
  }

  async function loadAudit(audit, id) {
    auditJob?.abort();
    const job = auditJob = new AbortController();
    const timer = setTimeout(() => job.abort(), 10000);
    const box = element('div', '正在读取发布时保存的证据…', 'ai-audit');
    audit.replaceChildren(audit.firstChild, box);
    try {
      const {quality, analysis} = await request(`/api/ai/reports?id=${id}`, job.signal);
      if (job !== auditJob || !audit.isConnected) return;
      const facts = element('div', null, 'ai-facts');
      for (const [key, title] of [['futures','合约'],['spot','现货']]) {
        const item = quality.trades[key];
        facts.append(metric(`${title}成交分钟`, item ? `${item.minutes} / ${quality.expectedMinutes}` : '—',
          item ? `跳号 ${item.gaps} 段 · 冲突 ${item.conflicts} 条${item.truncated ? ' · 已截断' : ''}` : '无可用归档'));
      }
      const depth = quality.depth;
      facts.append(metric('合约分钟末盘口', depth ? `${quality.expectedMinutes-depth.missingMinutes} / ${quality.expectedMinutes}` : '—',
        depth ? `采样间隔 ${depth.bucketMs/1000}s` : '无可用归档'));
      const raw = element('details');
      raw.append(element('summary', '原始分析 JSON'), element('pre', JSON.stringify(analysis, null, 2)));
      box.replaceChildren(element('p', `归档观测 ${compactTime(quality.start)} 至 ${compactTime(quality.end)}`),
        facts, element('p', quality.scope, 'muted'), raw);
      audit.dataset.loaded = 'true';
    } catch {
      if (job !== auditJob) return;
      box.replaceChildren(button('重新读取快照依据', () => loadAudit(audit, id)));
    } finally {
      clearTimeout(timer);
    }
  }

  function simulation(test) {
    const panel = section('策略回测 · 样本外');
    if (!test) {
      panel.append(element('p', '这份报告没有附带回测，无法据此判断历史收益。', 'muted'));
      return panel;
    }
    const facts = element('div', null, 'ai-facts');
    facts.append(metric('净收益', percent(test.netPct), null, side(test.netPct)), metric('最大回撤', pct(test.drawdownPct)),
      metric('交易胜率', pct(test.winPct)));
    const strategy = {trend:'趋势跟随', reversal:'均值反转'}[test.strategy] || test.strategy;
    panel.append(element('p', `${strategy} · ${test.frame} · ${stamp(test.from)} 至 ${stamp(test.to)}`), facts,
      element('p', `训练 ${test.trainTrades} 笔 / 样本外 ${test.testTrades} 笔（${pct(test.oos)}） · 持有 ${test.hold} 根 · 单边手续费 ${test.fee} bps + 滑点 ${test.slippage} bps`),
      element('p', '历史模拟仅对应上述策略，不代表该报告的实际表现或未来收益。', 'muted'));
    if (test.fingerprint) {
      const info = element('details');
      info.append(element('summary', '回测口径与实验指纹'),
        element('p', `${test.mode === 'asof' ? '当时已知' : '最新修订'} · ${test.funding === 'observed' ? '计入已观测资金费' : '不计资金费'} · 缺失 ${test.missing} 根 · 分界 ${stamp(test.split)}`),
        element('p', `${test.method} · ${test.fingerprint}`, 'muted'));
      panel.append(info);
    }
    if (test.warnings?.length) panel.append(note('回测限制', test.warnings.join('；'), 'ai-warning'));
    return panel;
  }

  function review(report) {
    const result = report.result;
    const panel = section(result.state === 'wrong' ? '错判复盘' : '到期核验');
    if (result.actual) {
      const facts = element('div', null, 'ai-facts');
      facts.append(metric('预判 → 实际', `${report.direction} → ${result.actual}`, null, directionTone(result.actual)),
        metric('到期收盘价', price(result.close)), metric('相对基准涨跌', percent(result.returnPct), null, side(result.returnPct)));
      const source = result.source === 'binance-rest' ? '币安历史补查' : '采集器确认';
      panel.append(facts, element('p', `核验于 ${timeText(result.verifiedAt, true)} · ${source}的到期收盘价，不计区间内路径。`, 'muted'));
    } else {
      panel.append(element('p', result.state === 'pending' ? `等待 ${stamp(report.due)} 的收盘数据。`
        : '缺少到期收盘证据，暂不计入命中率。'));
    }
    const rule = element('details');
    rule.append(element('summary', '核验规则与未舍入价格'),
      element('p', `到期收盘严格高于 ${report.upper} 为上涨，严格低于 ${report.lower} 为下跌，含边界为震荡。`),
      element('p', `基准 ${report.price} · 到期收盘 ${result.close ?? '暂无'}。以上方原始数值判定，摘要价格仅作显示。`));
    panel.append(rule, note('原报告反证', report.counter), note('失效条件', report.invalidation), note('风险提示', report.risk, 'ai-warning'));
    return panel;
  }

  function article(report) {
    const holder = element('div', null, 'ai-article');
    holder.dataset.id = report.id;
    const lead = element('section', null, 'panel ai-card ai-lead');
    const header = element('div', null, 'ai-row');
    const copier = button('复制报告', () => copy(copier, holder));
    header.append(asset(report.symbol), element('span', `${report.author} · #${report.id}`, 'muted'), verdict(report), copier);
    const facts = element('div', null, 'ai-facts');
    facts.append(metric('1h 主方向', report.direction, `规则估计 ${pct(report.confidence)} · 非胜率`, directionTone(report.direction)),
      metric('快照基准价', price(report.price), `快照 ${compactTime(report.asOf)}`),
      metric('震荡区间', `${price(report.lower)} – ${price(report.upper)}`, `到期 ${compactTime(report.due)}`));
    lead.append(header, element('p', `快照 ${timeText(report.asOf,true)} · 发布 ${timeText(report.publishedAt, true)} UTC+8`, 'muted'),
      element('h2', report.headline), facts, note('判断依据', report.thesis));
    const levels = element('div', null, 'ai-row ai-levels');
    for (const level of report.levels) levels.append(element('span', `${level.label} ${price(level.price)}`));
    if (levels.childElementCount) lead.append(levels);
    const actions = element('div', null, 'ai-row');
    actions.classList.add('ai-links');
    if (chartReady(report.symbol)) {
      const go = at => Terminal.go(report.symbol, '5m', at, report);
      const snapshot = button('回看快照', () => go(anchorTime(report)));
      snapshot.prepend(icon('candle'));
      actions.append(snapshot);
      if (report.result.actual) actions.append(button('回看到期', () => go(report.due)));
      actions.append(element('span', '按快照时点计分。回看定位到当时已收盘的 5m K 线，标注原报告价位。历史行情可能已修订。', 'muted'));
    } else actions.append(element('span', '当前合约没有可供回看的数据库行情。', 'muted'));
    lead.append(actions);
    holder.append(lead, review(report), evidence(report), simulation(report.backtest));
    return holder;
  }

  async function copy(target, node) {
    const secret = node === byId('ai-token');
    try {
      if (secret) await navigator.clipboard.writeText(node.value);
      else {
        // Preserve rendered paragraphs and table separators without copying UI
        // buttons, secondary disclosures or a potentially large raw JSON dump.
        node.classList.add('ai-copying');
        const text = node.innerText;
        node.classList.remove('ai-copying');
        await navigator.clipboard.writeText(text);
      }
      target.textContent = '已复制';
    } catch {
      if (secret) node.select();
      else window.getSelection().selectAllChildren(node);
      target.textContent = '请手动复制';
    }
    setTimeout(() => { target.textContent = secret ? '复制' : '复制报告'; }, 2200);
  }

  function clearSecret() {
    clearTimeout(tokenTimer);
    byId('ai-token').value = '';
    byId('ai-secret').hidden = true;
    byId('ai-copy-key').textContent = '复制';
  }

  function dismiss() {
    accessJob?.abort();
    accessJob = null;
    clearSecret();
    byId('ai-access').close();
  }

  function showAccess() {
    byId('ai-configure').textContent = `python3 "$HOME/.codex/skills/marketdatahub-analyst/scripts/mdh.py" configure ${location.origin}`;
    byId('ai-revoke').hidden = true;
    byId('ai-access').showModal();
    access();
  }

  async function access(action) {
    const initial = !action, rotate = byId('ai-rotate'), revoke = byId('ai-revoke');
    const info = byId('ai-access-state');
    if (!initial && !confirm(action === 'revoke' ? '撤销后本地脚本将无法继续访问，已有报告不受影响。确认撤销？'
      : '新凭据仅显示一次，旧凭据立即失效。确认生成？')) return;
    clearSecret();
    rotate.disabled = revoke.disabled = true;
    const job = accessJob = new AbortController();
    const timer = setTimeout(() => job.abort(), 10000);
    info.textContent = initial ? '正在检查接入状态…' : '正在更新凭据…';
    try {
      const data = initial ? await request('/api/ai/access', job.signal) : await mutate('/api/ai/access', {
        method:'POST', body:JSON.stringify({action}), signal:job.signal
      });
      if (accessJob !== job) return;
      const secure = location.protocol === 'https:' || ['localhost','127.0.0.1','[::1]'].includes(location.hostname);
      info.textContent = data.configured ? `已配置 · 生成于 ${timeText(data.createdAt, true)}` : '未配置研究凭据';
      if (!secure) info.textContent += ' · 请通过 HTTPS 或本机回环地址管理凭据。';
      rotate.textContent = data.configured ? '更换凭据' : '生成凭据';
      revoke.hidden = !data.configured;
      rotate.disabled = revoke.disabled = !secure;
      if (data.token) {
        byId('ai-token').value = data.token;
        byId('ai-secret').hidden = false;
        byId('ai-token').select();
        tokenTimer = setTimeout(clearSecret, 60000);
      }
    } catch (reason) {
      if (job !== accessJob) return;
      info.textContent = `请重新打开确认接入状态。${job.signal.aborted ? '请求超时' : reason.message}`;
    } finally {
      clearTimeout(timer);
    }
  }

  return { init, open, close, brief, anchor, cursor, resetBrief };
})();
