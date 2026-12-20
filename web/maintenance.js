'use strict';

window.Maintenance = (() => {
  const id = key => byId(`ops-${key}`);
  const number = n => price(n, 0);
  const states = { ok:'正常', warn:'需关注', error:'异常', idle:'空闲', pending:'排队中', running:'进行中', done:'完成', info:'信息',
    waiting:'等待归档积压消退', partial:'还有待同步批次' };
  const tones = { ok:'up', warn:'neutral', error:'down', idle:'muted', pending:'neutral', running:'neutral', done:'up', info:'muted',
    waiting:'neutral', partial:'neutral' };
  const modes = { manual:'仅手动', full:'每日全量', incremental:'每日增量' };
  const tasks = { full:'全量备份', incremental:'增量备份', verify:'快照校验', drill:'恢复演练' };
  const badge = key => element('span', states[key] || key, `ops-badge ${tones[key] || 'muted'}`);
  const filterKey = 'mdh-ops-log-filter';
  let data, busy = false, selected, mode, service = '';
  let intake, intakeRequest, chosenDay, scrubbing = false;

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
      <article class="panel ops-wide" id="ops-storage" hidden>
        <div class="panel-heading"><h2>存储趋势与预算</h2><span id="ops-sampled" class="muted"></span></div>
        <dl id="ops-capacity" class="ops-stats"></dl>
        <p id="ops-warning" class="neutral" role="status" hidden></p>
        <div class="ops-split">
          <section>
            <h3>日均净增长</h3>
            <div id="ops-growth"></div>
          </section>
          <section>
            <h3>扩容预算 <span class="muted">扣除预留空间</span></h3>
            <div id="ops-forecast"></div>
            <p class="note">优先采用近 7 天日均值，样本不足时用近 24 小时。磁盘与行情数据取较高的净增值，不相加。合并节省已计入净增长。</p>
          </section>
        </div>
        <div class="panel-heading ops-subhead">
          <h2>每日归档写入 <span class="tag">UTC 写入日</span></h2>
          <div class="ops-actions">
            <input type="date" id="ops-intake-day" min="1970-01-01" aria-label="归档写入日 UTC" required>
            <button id="ops-latest">最新</button>
            <select id="ops-intake-kind" aria-label="写入明细分组"><option value="symbols">按币种</option><option value="kinds">按类型</option></select>
          </div>
        </div>
        <div id="ops-days" role="group" aria-label="近期有记录的 UTC 写入日，选择查看明细"></div>
        <dl id="ops-intake-stats" class="ops-stats" hidden></dl>
        <div id="ops-intake" class="table-wrap" role="region" aria-label="当日写入明细"></div>
        <p class="note">上方列出近 30 天有记录的写入日，随采样更新；可选更早日期查实时汇总。统计不计合并重写。跨日补写是写入更早事件日的部分。币种大小按分片内行数分摊；无法区分时显示「—」。</p>
      </article>
      <article class="panel ops-wide" id="ops-protection" hidden>
        <div class="panel-heading"><h2>归档巡检与冷副本</h2>
          <div class="ops-actions"><span id="ops-scrub-state"></span><button id="ops-scrub">立即巡检</button></div>
        </div>
        <p id="ops-scrub-message" role="status" hidden></p>
        <dl id="ops-scrub-stats" class="ops-stats"></dl>
        <p id="ops-scrub-time" class="note"></p>
        <div id="ops-issues"></div>
        <p class="note">采集器定期分批巡检。发现异常后，用命令行从可信快照恢复到独立目录，以在线索引的 SHA-256 校验，不在线覆盖原件。</p>
        <div id="ops-cold"></div>
      </article>
      <article class="panel ops-wide" id="ops-backup">
        <div class="panel-heading"><h2>行情备份与恢复演练</h2><span class="tag" id="ops-backup-status"></span></div>
        <dl id="ops-recovery" class="ops-stats" aria-label="行情快照恢复点，时间为 UTC+8"></dl>
        <p class="note" id="ops-recovery-note"></p>
        <p id="ops-recovery-warning" class="neutral" role="status" hidden></p>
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
    id('intake-day').onchange = () => chooseDay(id('intake-day').value);
    id('latest').onclick = () => chooseDay(undefined);
    id('intake-kind').onchange = () => { id('intake').scrollTop = 0; if (intake) breakdown(); };
    id('scrub').onclick = startScrub;
    window.addEventListener('hashchange', () => {
      if (location.hash !== '#system') intakeRequest?.abort();
    });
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
    id(key).replaceChildren(...fields.map(([label, value, tone]) => {
      const group = element('div');
      group.append(element('dt', label), element('dd', value, tone));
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
      const row = element('div'), bar = meter(item.bytes, total || 1, `${item.name}占归档容量`);
      row.append(element('strong', item.name), element('span', item.range, 'muted'), element('b', bytes(item.bytes)), bar,
        element('span', `${number(item.rows)} 条 · ${number(item.parts)} 片`, 'muted'), element('span', `ZSTD ${item.level}`, 'muted'));
      return row;
    }));
  }

  function meter(value, total, label) {
    const bar = element('progress');
    bar.max = total;
    bar.value = value;
    bar.setAttribute('aria-label', label);
    return bar;
  }

  function capacity() {
    const c = data.capacity;
    id('storage').hidden = !c;
    if (!c) return intakeRequest?.abort();
    id('sampled').textContent = c.updated ? `采样 ${timeText(c.updated)} UTC+8` : '等待磁盘采样';
    const days = !Number.isFinite(c.remainingDays) ? '—' : c.remainingDays === 0 && c.freeBytes > c.reserveBytes
      ? '<0.1 天' : `${price(c.remainingDays,1)} 天`;
    stats('capacity', [['磁盘总量', bytes(c.totalBytes)], ['剩余空间', bytes(c.freeBytes)], ['安全预留', bytes(c.reserveBytes)],
      ['预计日增', bytes(c.dailyBytes)], ['预计可用', days]]);
    const protection = c.pressure?.level && `${c.pressure.label} · ${c.pressure.guidance}`;
    id('warning').hidden = !c.warning && !c.spike && !protection;
    id('warning').textContent = [protection, c.warning, c.spike && !c.warning?.includes('突增') && '近一小时占用突增'].filter(Boolean).join(' · ');
    const delta = value => (value > 0 ? '+' : '') + bytes(value);
    const metrics = [['磁盘整体','diskBytes'], ['行情数据','dataBytes'], ['归档','archiveBytes','muted'], ['主库','dbBytes','muted'],
      ['WAL','walBytes','muted'], ['接收缓冲','spoolBytes','muted'], ['合并节省','savedBytes']];
    const header = element('div');
    header.append(element('span','项目'),element('span','近 24 小时'),element('span','近 7 天'));
    id('growth').replaceChildren(header, ...metrics.map(([name,key,tone]) => {
      const line = element('div',null,tone);
      const format = key === 'savedBytes' ? bytes : delta;
      line.append(element('span',name), element('span',format(c.day?.[key])), element('span',format(c.week?.[key])));
      return line;
    }));
    const budget = c.freeBytes - c.reserveBytes;
    const forecast = (c.projections || []).map(row => {
      const line = element('div');
      const shortage = row.shortfallBytes > 0;
      line.append(element('span',`${row.days} 天`), element('b',`新增 ${bytes(row.bytes)}`),
        element('span', shortage ? `需扩容 ${bytes(row.shortfallBytes)}` : row.shortfallBytes === 0 ? '预计充足' : '—', shortage ? 'neutral' : 'muted'));
      if (Number.isFinite(c.freeBytes) && Number.isFinite(c.reserveBytes) && Number.isFinite(row.bytes)) {
        line.append(meter(row.bytes, Math.max(1,budget), `${row.days} 天预计新增占可用预算`));
      }
      return line;
    });
    if (!forecast.length) forecast.push(element('p','样本不足或未出现净增长，暂不估算。','muted'));
    id('forecast').replaceChildren(...forecast);
    id('intake-day').max = new Date(data.updated).toISOString().slice(0,10);
    chooseDay(chosenDay, true);
  }

  // Follow the newest recorded UTC day until the operator pins a date.
  function chooseDay(value, refreshing = false) {
    chosenDay = value;
    const field = id('intake-day'), days = data.capacity.days || [];
    const day = value ?? days[0]?.day ?? '';
    if (field.value !== day) field.value = day;
    const strip = id('days'), peak = Math.max(1,...days.map(item => item.bytes));
    strip.hidden = !days.length;
    const key = JSON.stringify(days);
    if (strip.dataset.days !== key) {
      const left = strip.scrollLeft;
      const focus = strip.contains(document.activeElement) && document.activeElement.dataset.day;
      strip.replaceChildren(...days.map(item => {
        const button = element('button');
        button.dataset.day = item.day;
        button.title = `${item.day} UTC · ${bytes(item.bytes)} · ${number(item.rows)} 条`;
        button.setAttribute('aria-label',button.title);
        button.append(element('time',item.day.slice(5)), meter(item.bytes,peak,'与最大单日写入量对比'), element('span',bytes(item.bytes)));
        button.onclick = () => chooseDay(item.day);
        return button;
      }));
      if (focus) [...strip.children].find(button => button.dataset.day === focus)?.focus({preventScroll:true});
      strip.scrollLeft = left;
      strip.dataset.days = key;
    }
    for (const button of strip.children) {
      const active = button.dataset.day === day;
      button.setAttribute('aria-pressed',active);
      if (active && !refreshing) button.scrollIntoView({block:'nearest',inline:'nearest'});
    }
    loadIntake(day);
  }

  async function loadIntake(day) {
    intakeRequest?.abort();
    const area = id('intake');
    function empty(text) {
      intake = undefined;
      id('intake-stats').hidden = true;
      area.replaceChildren(element('p',text,'placeholder'));
    }
    if (!day || !id('intake-day').validity.valid) return empty(chosenDay == null ? '暂无归档写入记录' : '请选择有效的写入日');
    if (intake?.day !== day) empty('正在读取写入明细…');
    const controller = intakeRequest = new AbortController();
    try {
      const result = await request(`/api/maintenance?view=intake&day=${encodeURIComponent(day)}`,controller.signal);
      if (controller.signal.aborted) return;
      if (result.day !== day) return empty('写入日期不匹配，请刷新重试。');
      if (result.rows == null) return empty('该写入日暂无统计记录');
      intake = result;
      id('intake-stats').hidden = false;
      stats('intake-stats', [['写入条数',number(result.rows)], ['写入大小',bytes(result.bytes)],
        ['其中跨日补写条数',number(result.lateRows)], ['跨日补写大小',bytes(result.lateBytes)]]);
      breakdown();
    } catch (error) {
      if (!controller.signal.aborted) empty(`读取写入明细失败：${error.message}`);
    }
  }

  function breakdown() {
    const group = id('intake-kind').value, symbols = group === 'symbols';
    const rows = intake[group].map(row => [row.name, `${number(row.rows)} 条`, bytes(row.bytes), share(row.bytes,intake.bytes)]);
    table('intake',[symbols ? '币种' : '市场 : 类型','写入条数', symbols ? '估算大小' : '写入大小','大小占比'],rows,'暂无分组数据');
  }

  function lockScrub() {
    const job = data.scrub;
    id('scrub').disabled = scrubbing || !job || job.requested || ['running','waiting'].includes(job.state);
  }

  async function startScrub() {
    if (id('scrub').disabled) return;
    scrubbing = true;
    lockScrub();
    const message = id('scrub-message');
    message.hidden = false;
    message.className = 'muted';
    message.textContent = '正在提交巡检…';
    try {
      await mutate('/api/maintenance', {method:'POST', body:JSON.stringify({action:'scrub'})});
      message.className = 'up';
      message.textContent = '巡检已提交，进度将在本页自动刷新。';
      if (state.view === 'system') await refresh();
    } catch (error) {
      message.className = 'down';
      message.textContent = `提交失败：${error.message}`;
    } finally {
      scrubbing = false;
      lockScrub();
    }
  }

  function copyField(item, label, value) {
    const text = element('code',value || '—'), button = element('button',label);
    button.disabled = !value;
    button.onclick = async () => {
      try {
        await navigator.clipboard.writeText(value);
        button.textContent = '已复制';
      } catch {
        // The Clipboard API is often unavailable on a plain HTTP LAN deployment.
        window.getSelection()?.selectAllChildren(text);
        button.textContent = '请手动复制';
      }
    };
    item.append(text,button);
  }

  function issue(row) {
    const item = element('div');
    const market = {spot:'现货', futures:'永续'}[row.market] || row.market;
    item.append(element('span',row.path ? `${row.day} UTC · ${market} · ${row.kind}` : `异常 #${row.id} · 路径无效`),
      element('time',`${timeText(row.updated)} UTC+8`,'muted'), element('p',row.reason,'down'));
    copyField(item,'复制路径',row.path);
    if (row.checksum) copyField(item,'复制校验码',row.checksum);
    return item;
  }

  function protection() {
    const {scrub:job, cold} = data;
    id('protection').hidden = !job;
    if (!job) return;
    lockScrub();
    id('scrub-state').replaceChildren(badge(job.requested ? 'pending' : job.state));
    stats('scrub-stats', [['本轮已查分片',number(job.checked)], ['校验通过大小',bytes(job.bytes)],
      ['本轮异常',number(job.failed),job.failed > 0 && 'down'], ['未解决',number(job.open),job.open > 0 && 'down']]);
    const issues = job.issues || [];
    id('scrub-time').textContent = [job.started && `开始 ${timeText(job.started,true)}`,
      job.finished ? `结束 ${timeText(job.finished,true)}` : job.updated && `更新 ${timeText(job.updated,true)}`,
      job.started || job.updated ? 'UTC+8' : '等待首次巡检',
      job.open > 0 && `未解决 ${number(job.open)} 项，展示 ${issues.length} 项`].filter(Boolean).join(' · ');
    const list = id('issues'), key = JSON.stringify(issues);
    if (list.dataset.issues !== key) {
      const top = list.scrollTop;
      list.replaceChildren(...issues.map(issue));
      list.scrollTop = top;
      list.dataset.issues = key;
    }
    const title = element('h3','冷副本 · 最近批次'), note = element('p',null,'note');
    const target = {local:'独立目录', s3:'S3'}[cold?.target];
    if (target) {
      title.append(badge(cold.state));
      note.append(`${target} · 新复制 ${number(cold.copied)} 片 · 复用 ${number(cold.reused)} 片 · 共校验 ${bytes(cold.bytes)} · ${timeText(cold.updated,true)} UTC+8。`,
        cold.state === 'partial' ? '请继续运行同步任务。' : '');
    } else if (cold?.state === 'error') {
      title.append(badge('error'));
      note.append('同步记录异常，请查看冷副本任务日志。');
    } else {
      title.append(element('span','暂无同步记录','muted'));
      note.append('另挂载独立存储后，可在独立任务执行 ',element('code','python3 -B cold_storage.py sync /cold'),'。S3 配置见仓库 docs/cold-storage.md。');
    }
    note.append('冷副本保留主盘原件，不自动迁移或删除数据。');
    id('cold').replaceChildren(title,note);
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
    if (row) stats('snapshot-info', [['所选快照截止 · UTC+8', row.cutoff ? timeText(row.cutoff, true) : '旧快照 · 未知'],
      ['归档行数', number(row.rows)], ['归档总量', bytes(row.bytes)],
      ['复制分片', bytes(row.copiedBytes)], [`复用 ${number(row.reusedParts)} 片`, bytes(row.reusedBytes)]]);
    lock();
  }

  function recovery(record = {}) {
    const ms = record.unprotectedMs;
    const duration = !Number.isFinite(ms) ? '未知' : ms < 60000 ? '不到 1 分钟'
      : ms < 3600000 ? `${Math.floor(ms/60000)} 分钟` : `${Math.floor(ms/3600000)} 小时 ${Math.floor(ms/60000)%60} 分`;
    const checked = stamp => stamp ? timeText(stamp, true) : '暂无记录';
    stats('recovery', [['快照数据截止', record.cutoff ? checked(record.cutoff) : '未知'],
      ['未保护时长', duration, record.guidance || !Number.isFinite(ms) ? 'neutral' : 'up'],
      ['上次创建完成', checked(record.lastSuccess)], ['上次复核通过', checked(record.lastVerified)],
      ['上次演练通过', checked(record.lastDrill)]]);
    const snapshots = [['截止',record.recoverySnapshot],['复核',record.verifiedSnapshot],['演练',record.drillSnapshot]]
      .filter(([, name]) => name).map(([key, name]) => `${key}：${name}`);
    id('recovery-note').textContent = ['UTC+8 · 未保护时长从接收缓冲核对时算起。复核和演练不推进截止时间。',
      ...snapshots].join('　');
    id('recovery-warning').hidden = !record.guidance;
    id('recovery-warning').textContent = record.guidance || '';
  }

  function backup() {
    const {configured, snapshots, jobs, scheduledBusy} = data.backup;
    recovery(data.backup.recovery);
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
    capacity();
    protection();
    backup();
    logs();
  }
  return { render };
})();
