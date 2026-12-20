'use strict';

window.Maintenance = (() => {
  const id = key => byId(`ops-${key}`);
  const number = n => price(n, 0);
  const states = { ok:'正常', warn:'需关注', error:'异常', idle:'空闲', pending:'排队中', running:'进行中', done:'完成', info:'信息' };
  const tones = { ok:'up', warn:'neutral', error:'down', idle:'muted', pending:'neutral', running:'neutral', done:'up', info:'muted' };
  const modes = { manual:'仅手动', full:'每日全量', incremental:'每日增量' };
  const tasks = { full:'全量备份', incremental:'增量备份', verify:'快照校验', drill:'恢复演练' };
  const badge = key => element('span', states[key] || key, `ops-badge ${tones[key] || 'muted'}`);
  const filterKey = 'mdh-ops-log-filter';
  let data, busy = false, selected, mode, service = '';

  function init() {
    // Only the fixed layout is HTML. All server data, including log entries, uses text nodes.
    byId('maintenance').innerHTML = `
      <article class="panel">
        <div class="panel-heading"><h2>采集与归档</h2><span id="ops-updated" class="muted"></span></div>
        <dl id="ops-flow" class="ops-stats"></dl>
        <div id="ops-services"></div>
      </article>
      <article class="panel">
        <div class="panel-heading"><h2>分层存储</h2><span class="tag">UTC 事件日</span></div>
        <dl id="ops-files" class="ops-stats"></dl>
        <div id="ops-tiers"></div>
        <p class="note">三层共用行情卷。压缩级别只用于后续多分片合并，不单独重写旧文件，不按层删除数据。</p>
      </article>
      <article class="panel ops-wide" id="ops-backup">
        <div class="panel-heading"><h2>行情备份与恢复演练</h2><span class="tag" id="ops-backup-status"></span></div>
        <p class="note" id="ops-backup-note"></p>
        <div class="ops-controls">
          <div>
            <label for="ops-mode">定时计划 · UTC</label>
            <div class="ops-actions">
              <select id="ops-mode"><option value="manual">仅手动</option><option value="full">每日全量</option><option value="incremental">每日增量</option></select>
              <button id="ops-schedule">保存计划</button>
            </div>
            <div class="ops-actions"><button id="ops-full">全量备份</button><button id="ops-incremental">增量备份</button></div>
          </div>
          <div>
            <label for="ops-snapshot">最近快照 · 最多 30 份</label>
            <div class="ops-actions"><select id="ops-snapshot"></select></div>
            <div class="ops-actions"><button id="ops-verify">校验快照</button><button id="ops-drill">恢复演练</button></div>
          </div>
        </div>
        <dl id="ops-snapshot-info" class="ops-stats"></dl>
        <p class="note">增量仅复用备份盘上未变化的分片。演练在临时目录恢复并校验，需要额外空间，不修改在线数据。请另存异地副本，单独备份管理员卷与部署配置。</p>
        <p id="ops-message" role="status" hidden></p>
        <div id="ops-jobs" class="table-wrap"></div>
      </article>
      <article class="panel ops-wide">
        <div class="panel-heading"><h2>运行日志 <span class="count" id="ops-log-count"></span></h2>
          <div class="ops-actions">
            <select id="ops-log-service" aria-label="筛选日志服务"></select>
            <select id="ops-log-level" aria-label="筛选日志级别"><option value="">全部级别</option><option value="info">信息</option><option value="warn">需关注</option><option value="error">异常</option></select>
          </div>
        </div>
        <div id="ops-logs" class="table-wrap"></div>
      </article>`;
    id('mode').onchange = () => {
      mode = id('mode').value === data.backup.mode ? undefined : id('mode').value;
      lock();
    };
    id('snapshot').onchange = () => { selected = id('snapshot').value; snapshot(); };
    id('schedule').onclick = () => submit({ action:'schedule', mode:id('mode').value });
    for (const action of ['full','incremental']) id(action).onclick = () => submit({ action });
    for (const action of ['verify','drill']) id(action).onclick = () => submit({ action, snapshot:id('snapshot').value });
    try {
      const saved = JSON.parse(sessionStorage.getItem(filterKey));
      if (typeof saved?.service === 'string') service = saved.service;
      if (['info','warn','error'].includes(saved?.level)) id('log-level').value = saved.level;
    } catch { /* Filters still work when browser storage is disabled. */ }
    id('log-service').onchange = id('log-level').onchange = () => {
      service = id('log-service').value;
      try { sessionStorage.setItem(filterKey, JSON.stringify({service, level:id('log-level').value})); } catch {}
      logs();
    };
  }

  function stats(key, fields) {
    id(key).replaceChildren(...fields.map(([label, value]) => {
      const group = element('div');
      group.append(element('dt', label), element('dd', value));
      return group;
    }));
  }

  function drain({pending, drainSeconds:t}) {
    if (pending === 0) return '无积压';
    if (!Number.isFinite(t)) return '暂无法估算';
    return t < 60 ? `${Math.ceil(t)} 秒` : t < 3600 ? `${Math.ceil(t/60)} 分` : `${price(t/3600, 1)} 小时`;
  }

  function operations() {
    const {files, flow, services, tiers} = data;
    id('updated').textContent = `${timeText(data.updated)} UTC+8`;
    stats('flow', [['入队 · 条/秒', price(flow.inRate, 1)], ['归档 · 条/秒', price(flow.outRate, 1)],
      ['待写事件', number(flow.pending)], ['预计清空', drain(flow)]]);
    stats('files', [['行情主库', bytes(files.db)], ['WAL 日志', bytes(files.wal)], ['接收缓冲', bytes(files.spool)]]);
    id('services').replaceChildren(...services.map(item => {
      const row = element('div');
      row.append(element('strong', item.name), badge(item.state), element('time', timeText(item.updated), 'muted'));
      if (item.detail) row.append(element('p', item.detail, 'muted'));
      return row;
    }));
    const total = tiers.reduce((sum, tier) => sum+tier.bytes, 0);
    id('tiers').replaceChildren(...tiers.map(item => {
      const row = element('div'), bar = element('progress');
      bar.max = total || 1;
      bar.value = item.bytes;
      bar.setAttribute('aria-label', `${item.name}占归档容量`);
      row.append(element('strong', item.name), element('span', item.range, 'muted'), element('b', bytes(item.bytes)), bar,
        element('span', `${number(item.rows)} 条 · ${number(item.parts)} 片`, 'muted'), element('span', `ZSTD ${item.level}`, 'muted'));
      return row;
    }));
  }

  function options(key, entries, value) {
    const input = id(key), signature = JSON.stringify(entries);
    if (input.dataset.options !== signature) {
      input.replaceChildren(...entries.map(([value, text]) => new Option(text, value)));
      input.dataset.options = signature;
    }
    if (input.value !== value) input.value = value;
  }

  function lock() {
    const {configured, jobs, snapshots, scheduledBusy} = data.backup;
    const disabled = busy || !configured || scheduledBusy || jobs.some(job => ['pending','running'].includes(job.state));
    id('mode').disabled = id('full').disabled = id('incremental').disabled = disabled;
    id('schedule').disabled = disabled || id('mode').value === data.backup.mode;
    id('snapshot').disabled = busy || !configured || !snapshots.length;
    id('verify').disabled = id('drill').disabled = disabled || !snapshots.some(row => row.name === id('snapshot').value);
  }

  async function submit(payload) {
    if (busy || id(payload.action).disabled) return;
    busy = true;
    lock();
    const message = id('message');
    message.className = 'muted';
    message.hidden = false;
    message.textContent = '正在提交…';
    try {
      await mutate('/api/maintenance', { method:'POST', body:JSON.stringify(payload) });
      message.className = 'up';
      if (payload.action === 'schedule') {
        mode = undefined;
        message.textContent = `定时计划已保存：${modes[payload.mode]}。`;
      } else {
        message.textContent = `${tasks[payload.action]}已提交，请在任务列表查看结果。`;
      }
      if (state.view === 'system') await refresh();
    } catch (error) {
      message.className = 'down';
      message.textContent = `提交失败：${error.message}`;
    } finally {
      busy = false;
      lock();
    }
  }

  function snapshot() {
    const row = data.backup.snapshots.find(item => item.name === id('snapshot').value);
    id('snapshot-info').hidden = !row;
    if (row) stats('snapshot-info', [['归档行数', number(row.rows)], ['归档总量', bytes(row.bytes)],
      ['复制分片', bytes(row.copiedBytes)], [`复用 ${number(row.reusedParts)} 片`, bytes(row.reusedBytes)]]);
    lock();
  }

  function backup() {
    const {configured, snapshots, jobs, scheduledBusy} = data.backup;
    const active = jobs.find(job => ['pending','running'].includes(job.state));
    id('backup-status').textContent = scheduledBusy ? '定时备份进行中' : active ? tasks[active.operation]+states[active.state]
      : configured ? modes[data.backup.mode] : '备份目录未就绪';
    id('backup-note').textContent = active || scheduledBusy ? '任务尚未完成，大型归档可能需要较长时间。请等待结果再更新服务。'
      : configured ? '每日计划启用后，当天尚未完成定时备份时可能立即执行。手动备份会创建新快照。'
      : '备份操作不可用。受管一键更新部署请勿更改挂载，可用宿主机定时任务备份。仅自管编排可为 collector 单独挂载备份盘并设置 MDH_BACKUP_DIR。';
    if (mode === data.backup.mode || !configured) mode = undefined;
    id('mode').value = mode || data.backup.mode;
    const choices = snapshots.map(item => [item.name, `${timeText(item.started, true)} UTC+8 · ${item.mode === 'full' ? '全量' : '增量'}`]);
    // Never silently retarget a manually chosen snapshot when the inventory rolls over.
    if (selected && !snapshots.some(item => item.name === selected)) choices.unshift([selected, '所选快照已移出列表，请重选']);
    if (!choices.length) choices.push(['','暂无可选快照']);
    options('snapshot', choices, selected || choices[0][0]);
    snapshot();
    table('jobs', ['更新 · 北京时间','备份任务','状态','结果'], jobs.map(job => [timeText(job.updated, true),
      `#${job.id} ${tasks[job.operation]}`, badge(job.state), [job.snapshot, job.message].filter(Boolean).join(' · ') || '—']), '暂无手动备份任务');
  }

  function table(key, headings, rows, empty) {
    const area = id(key), top = area.scrollTop;
    if (!rows.length) return area.replaceChildren(element('p', empty, 'placeholder'));
    const grid = element('table'), head = grid.createTHead().insertRow(), body = grid.createTBody();
    head.append(...headings.map(text => element('th', text)));
    for (const fields of rows) {
      const row = body.insertRow();
      fields.forEach(value => row.insertCell().append(value));
    }
    area.replaceChildren(grid);
    area.scrollTop = top;
  }

  function logs() {
    const names = new Set(data.logs.map(row => row.service));
    if (service) names.add(service);
    options('log-service', [['','全部服务'], ...[...names].sort().map(name => [name, name])], service);
    const level = id('log-level').value;
    const rows = data.logs.filter(row => (!service || row.service === service) && (!level || row.level === level));
    id('log-count').textContent = `${rows.length} / ${data.logs.length}`;
    table('logs', ['时间 · 北京时间','服务','级别','事件'], rows.map(row => [timeText(row.updated, true),
      row.service, badge(row.level), row.message]), data.logs.length ? '暂无符合筛选的事件' : '暂无运行事件');
  }

  function render(payload) {
    if (!data) init();
    data = payload;
    operations();
    backup();
    logs();
  }
  return { render };
})();
