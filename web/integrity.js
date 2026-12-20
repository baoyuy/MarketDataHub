'use strict';

window.Integrity = (() => {
  const modes = { gaps: '统计缺口', streams: '断连与跳号', day: '每日巡检', symbol: '按币写入', kind: '按类型写入' };
  const states = { pending: '待回补', paused: '已暂停 · 未关注', repaired: '已补齐', expired: '超出范围', unsupported: '接口不支持', unavailable: '未能恢复' };
  const names = { openInterestHist: '历史持仓', takerlongshortRatio: '主动买卖比',
    globalLongShortAccountRatio: '全市场账户', topLongShortAccountRatio: '大户账户', topLongShortPositionRatio: '大户持仓' };
  let mode = 'gaps', current, day;
  function init(root) {
    root.innerHTML = `
      <div class="panel-heading"><h2>数据完整性</h2><span class="muted" id="audit-time"></span></div>
      <div id="audit-stats"></div>
      <p id="audit-ingest" class="note" hidden></p>
      <div class="mon-toolbar"><div class="mon-tabs" id="audit-tabs"></div><select id="audit-day" aria-label="巡检或写入日期 UTC"></select></div>
      <div id="audit-table" class="table-wrap"></div><p id="audit-note" class="note"></p>
      <p id="audit-backup" class="note"></p>`;
    for (const [key, label] of Object.entries(modes)) {
      const button = element('button', label);
      button.dataset.mode = key;
      button.onclick = () => { mode = key; draw(); };
      byId('audit-tabs').append(button);
    }
    byId('audit-day').onchange = (event) => { day = event.target.value; draw(); };
  }

  function draw() {
    const { streams = {}, series = {}, intake = [], days = [] } = current;
    const picker = byId('audit-day');
    const dates = mode === 'day' ? days.map(r => r.day) : ['symbol','kind'].includes(mode) ? [...new Set(intake.map(r => r.day))] : [];
    picker.hidden = !dates.length;
    picker.replaceChildren(...dates.map(d => new Option(d+' UTC', d)));
    if (dates.includes(day)) picker.value = day;
    for (const button of byId('audit-tabs').children) button.setAttribute('aria-pressed', button.dataset.mode === mode);
    const stamp = (t) => timeText(t, true);
    let headers, rows, note;
    if (mode === 'gaps') {
      headers = ['合约','数据源','起始 · 北京时间','结束','点数','尝试','状态'];
      rows = (series.recent || []).map(r => [r.symbol, names[r.name] || r.name, stamp(r.start), stamp(r.end), r.count, r.attempts, states[r.state] || r.state]);
      note = '自动回补的最近 30 段历史结果 · 按 5 分钟网格检测，尚未发布的末点不计。手动补入后请到「数据质量」查看复核后的实际覆盖。';
    } else if (mode === 'streams') {
      headers = ['合约','订阅组','起始 · 北京时间','结束','说明'];
      rows = (streams.recent || []).map(r => [r.symbol, r.channel, stamp(r.start), r.end ? stamp(r.end) : '尚未恢复', r.reason]);
      note = `累计迟到 ${streams.late || 0} 条，时间异常拒收 ${streams.rejected || 0} 条。连接恢复不代表期间事件已补齐，序号跳跃需另行核实。`;
    } else if (mode === 'day') {
      const audit = days.find(d => d.day === picker.value);
      headers = ['合约','数据源','实有点数','内部缺口','首点 UTC+8','末点 UTC+8'];
      rows = (audit?.rows || []).map(r => [r.symbol, names[r.name] || r.name, r.count, r.holes ?? '—', stamp(r.first), stamp(r.last)]);
      note = `巡检于 ${stamp(audit?.generated)} · 按当时关注列表和 UTC 日期统计首末观测之间的缺口，不推断首末以外的覆盖。`;
    } else {
      headers = [mode === 'symbol' ? '币种' : '市场 : 类型', '新增行数', mode === 'symbol' ? '估算写入量' : '压缩写入量'];
      rows = intake.filter(r => r.day === picker.value && r.by === mode).map(r => [r.name, price(r.rows, 0), bytes(r.bytes)]);
      note = '升级后按 UTC 实际入档日累计，不重复计入合并重写；币种大小按分片内行数分摊，非磁盘净增长。';
    }
    const area = byId('audit-table');
    const table = element('table');
    for (const [all, tag, section] of [[[headers], 'th', 'thead'], [rows, 'td', 'tbody']]) {
      const block = element(section);
      for (const row of all) {
        const tr = element('tr');
        tr.append(...row.map(v => element(tag, v)));
        block.append(tr);
      }
      table.append(block);
    }
    const y = area.scrollTop;
    area.replaceChildren(rows.length ? table : element('p', '暂无对应记录', 'placeholder'));
    area.scrollTop = y;
    byId('audit-note').textContent = note;
  }

  function render(data) {
    const root = byId('integrity');
    root.hidden = !data?.backup;
    if (root.hidden) return;
    if (!current) init(root);
    current = data;
    const { streams = {}, series = {}, backup } = data;
    const f = data.ingest, line = byId('audit-ingest');
    line.hidden = !f;
    if (f) {
      const status = f.stalled ? '接收超时' : f.blocked ? '提交受阻' : !f.enabled ? '空闲' : f.read ? '接收中' : '等待启动';
      line.textContent = `行情管道 · ${status}　最近心跳 ${timeText(f.read)}　最近提交 ${timeText(f.committed)}　` +
        `本次接收 ${price(f.received, 0)} / 已处理 ${price(f.processed, 0)}（含重放及控制消息）　待处理 ${f.waiting}　重试 ${f.retries}　超时重启 ${f.restarts}`;
    }
    byId('audit-time').textContent = data.updated ? `观测 ${timeText(data.updated)} UTC+8` : '等待首轮巡检';
    const stats = [['待恢复连接', streams.open], ['待修补点', series.activeMissing ?? series.missing], ['累计补齐', series.repaired],
      ['自动未补齐 · 累计', series.unavailable], ['统计修订', series.revisions], ['队首等待', data.queueAge == null ? null : data.queueAge+'s']];
    byId('audit-stats').replaceChildren(...stats.map(([label, value], i) => {
      const block = element('div');
      block.append(element('span', label, 'meta'), element('strong', value ?? '—', value && [0,1,3].includes(i) ? 'neutral' : ''));
      return block;
    }));
    const state = {disabled:'未配置定时备份', working:'正在创建', verified:'已通过校验', error:'失败'}[backup.state];
    byId('audit-backup').textContent = `行情备份 · ${state || '未知'}　上次创建完成 ${timeText(backup.lastSuccess, true)} UTC+8　可恢复至 ${backup.cutoff ? timeText(backup.cutoff, true) + ' UTC+8' : '未知'}　${backup.error || ''}`;
    draw();
  }
  return { render };
})();
