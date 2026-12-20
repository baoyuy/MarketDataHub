'use strict';

(() => {
  const get = (name) => byId(`version-${name}`);
  const toggle = get('toggle'), panel = get('panel'), check = get('check');
  const options = get('options'), form = get('confirm'), install = get('install');
  // The updated script also runs against the original v1.0.0/v1.0.1 markup.
  form.querySelector('.field')?.remove();
  const logout = element('button', '退出登录', 'tag');
  logout.hidden = true;
  check.before(logout);
  const notice = element('p', '请先备份数据。更新会重启服务，采集将短暂中断。', 'muted');
  notice.id = 'version-notice';
  notice.hidden = true;
  install.before(notice);
  install.setAttribute('aria-describedby', notice.id);
  const notes = element('details'), retry = element('p'), preflight = element('dl'), stages = element('ol');
  const diagnostic = element('p', '', 'muted');
  let countdown, expire;
  for (const [name, node] of Object.entries({ notes, retry, diagnostic, preflight, stages })) {
    node.id = `version-${name}`;
    node.hidden = true;
  }
  preflight.setAttribute('aria-label', '更新前检查');
  preflight.setAttribute('aria-live', 'polite');
  stages.setAttribute('aria-label', '最近确认的操作进度');
  get('status').after(diagnostic, retry);
  get('result').after(stages);
  notice.before(notes, preflight);
  const releases = get('release').href;
  const repository = 'https://github.com/baoyuy/MarketDataHub/';
  const secure = location.protocol === 'https:' || ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
  let selection, redirecting = false, checkingSession = false;
  let snapshot, snapshotUntil = 0, generation = 0;

  async function api(path, body) {
    const response = await fetch(path, {
      mode: 'same-origin', cache: 'no-store', referrerPolicy: 'same-origin', redirect: 'error',
      signal: AbortSignal.timeout(15000),
      ...(body && { method: 'POST', body: JSON.stringify(body), headers: {
        'Content-Type': 'application/json', ...(body.action && { 'X-MDH-Action': body.action })
      } })
    });
    if (response.status === 401) {
      redirecting = true;
      location.replace('/login');
      throw new Error('登录已过期');
    }
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.error || `HTTP ${response.status}`);
    }
    return response;
  }

  async function read(query = '') {
    const data = await (await api(`/api/version${query}`)).json();
    logout.hidden = data.admin !== true;
    return data;
  }

  async function checkSession(fallback = false) {
    if ((!fallback && logout.hidden) || checkingSession || redirecting) return;
    checkingSession = true;
    try {
      const response = await api('/api/session');
      if (response.status === 204) logout.hidden = false;
    } catch {
      // Old direct deployments have no session endpoint; transient outages are not logouts.
    } finally {
      checkingSession = false;
    }
  }

  logout.onclick = async () => {
    logout.disabled = true;
    logout.textContent = '正在退出…';
    try {
      const response = await api('/logout', {});
      if (response.status !== 200) throw new Error();
      location.replace('/login');
    } catch {
      logout.textContent = '退出失败，请重试';
      logout.disabled = false;
    }
  };

  function result(message, tone = 'neutral') {
    const node = get('result');
    node.hidden = !message;
    node.className = tone;
    node.textContent = message || '';
  }

  function showCurrent(current) {
    get('name').textContent = get('badge').textContent = current.version;
    toggle.title = `版本与更新 · ${current.version}`;
    toggle.setAttribute('aria-label', toggle.title);
  }

  function timestamp(ms) {
    return Number.isSafeInteger(ms) && ms > 0 && ms < 8640000000000000 - 28800000 ? timeText(ms, true) : null;
  }

  function checks({ services, archive, integrity, generatedAt }) {
    const names = { healthy: '正常', degraded: '降级', stale: '过期', unavailable: '未知' };
    const collector = services?.collector?.status, verifier = services?.verifier?.status;
    const lag = archive?.error || archive?.ageSec > 30 ? '异常' : Number.isFinite(archive?.ageSec) ? '' : '未知';
    const health = `采集${names[collector] || '未知'} · 验证${names[verifier] || '未知'}${lag ? ` · 归档${lag}` : ''}`;
    const storage = archive?.storage, backup = integrity?.backup;
    const free = Number.isFinite(storage?.freeBytes) ? bytes(storage.freeBytes) : '未知';
    const now = generatedAt || Date.now(), last = timestamp(backup?.lastSuccess);
    const cutoff = last && backup.lastSuccess <= now && backup.cutoff <= backup.lastSuccess && timestamp(backup.cutoff);
    // A legacy completion time supplies a lower bound on age, not a recovery point.
    const stale = last && now - (cutoff ? backup.cutoff : backup.lastSuccess) > 48 * 3600000;
    const state = { disabled: backup?.manual ? '手动已校验' : '未启用定时', working: '进行中', error: '定时失败' }[backup?.state];
    const active = backup?.activeJob ? `${backup.activeJob}待完成` : backup?.state === 'working' ? '定时备份进行中' : '';
    const point = cutoff ? `数据截止 ${cutoff.slice(5, 16)} UTC+8` : last ? '截止未知，请重新备份' : '暂无记录';
    const gap = cutoff && !stale && `未保护 ${Math.ceil((now-backup.cutoff)/60000)} 分钟`;
    const saved = [active ? `${active}，请完成后再更新` : state, point, stale ? '超过 48 小时' : gap,
      cutoff && !stale && backup.guidance && '请核查备份任务'].filter(Boolean);
    return [
      ['服务状态', health, lag || collector !== 'healthy' || verifier !== 'healthy'],
      ['数据盘可用', `${free}${storage?.warning ? ' · 预警' : ''}`, !storage || storage.warning || !storage.freeBytes],
      ['行情备份', saved.join(' · '), active || !cutoff || stale || backup?.guidance || !(backup?.state === 'verified' || (backup?.manual && backup.state === 'disabled'))]
    ];
  }

  // Optional, shared across rapid panel opens. Neither latency nor missing fields block the host checks.
  async function inspect(id) {
    if (panel.hidden) return;
    preflight.hidden = false;
    preflight.replaceChildren(element('dt', '更新前检查'), element('dd', '正在读取…'));
    if (!snapshot || snapshotUntil <= Date.now()) {
      snapshotUntil = Date.now() + 30000;
      snapshot = api('/api/overview?coverage=1').then((response) => response.json()).then(checks)
        .catch(() => [['更新前检查', '暂不可用，请手动核对', true]]);
    }
    const rows = await snapshot;
    if (id !== generation) return;
    preflight.replaceChildren(...rows.flatMap(([key, value, issue]) => [
      element('dt', key), element('dd', value, issue ? 'neutral' : '')
    ]));
  }

  function resetDetails() {
    generation++;
    clearInterval(countdown);
    clearTimeout(expire);
    notes.open = false;
    diagnostic.hidden = notes.hidden = retry.hidden = preflight.hidden = stages.hidden = true;
  }

  function render({ current, latest, status, warning, enabled, history = [], operation, admin, oneClick,
                    retryAt, releaseWarning, serverTime, lastSeen, checkedAt, cached, notesCached }) {
    resetDetails();
    showCurrent(current);
    const available = !warning && status === 'available' && latest?.revision && current.revision !== latest.revision;
    const managed = admin === true && oneClick === true && enabled && current.revision && secure;
    const release = latest?.release;
    const tagged = available && /^v\d+\.\d+\.\d+$/.test(release?.version)
      && release.url === `${repository}releases/tag/${release.version}`;
    toggle.querySelector('.dot').hidden = !available;
    get('ok').hidden = status !== 'current' || Boolean(warning);
    get('status').textContent = warning || (available ? `发现新版本 ${tagged ? release.version : latest.version}`
      : status === 'current' ? '已是最新版本'
      : status === 'local' && latest ? `已发布 ${latest.version}` : '暂时无法确认最新版本');
    get('release').href = tagged ? release.url : latest?.url?.startsWith(repository) ? latest.url : releases;
    if (timestamp(checkedAt) || timestamp(lastSeen?.checkedAt)) {
      diagnostic.textContent = timestamp(checkedAt)
        ? `${cached ? '最近核验' : '在线核验'} · ${timestamp(checkedAt)} UTC+8${notesCached ? ' · 说明来自缓存' : ''}`
        : `上次记录 ${lastSeen.version} · ${timestamp(lastSeen.checkedAt)} UTC+8，仅供参考`;
      diagnostic.hidden = false;
    }
    if (tagged) {
      const summary = element('summary', `更新说明 · sha-${latest.revision.slice(0, 7)}`);
      summary.append(icon('chevron'));
      notes.replaceChildren(summary, element('p', release.notes || '此版本暂无更新说明。'));
      notes.hidden = false;
    }
    const nextCheck = timestamp(retryAt);
    if (nextCheck) {
      const until = performance.now() + retryAt - (timestamp(serverTime) ? serverTime : Date.now());
      const tick = () => {
        const left = Math.ceil((until - performance.now()) / 1000);
        retry.textContent = left > 0
          ? `${releaseWarning || ''}可再次检查：${nextCheck} UTC+8（还需 ${Math.floor(left/60)} 分 ${left%60} 秒）`
          : '已到重试时间，可点击「检查更新」。';
        if (left <= 0) clearInterval(countdown);
      };
      countdown = setInterval(tick, 1000);
      tick();
      retry.hidden = false;
    }
    install.hidden = notice.hidden = !managed || !available;
    if (available && timestamp(checkedAt) && timestamp(serverTime)) {
      // The panel can remain open longer than a server-side offer. Expire it
      // without polling or automatically replaying a privileged request.
      expire = setTimeout(() => {
        install.hidden = notice.hidden = notes.hidden = preflight.hidden = true;
        install.onclick = null;
        generation++;
        toggle.querySelector('.dot').hidden = true;
        get('status').textContent = '版本核验已过期，请重新检查。';
      }, Math.max(0, Math.min(600000, checkedAt + 600000 - serverTime)));
    }
    if (managed && available) inspect(generation);
    install.onclick = managed && available ? (event) => {
      if (event.detail <= 1) submit('update', latest.revision);
    } : null;
    get('manual').hidden = Boolean(managed);
    const loginHint = '请通过管理员入口登录后使用在线更新。';
    get('help').textContent = admin !== true ? loginHint : !secure ? '在线更新需要 HTTPS 或本机访问。'
      : !current.revision ? '本地构建不支持在线更新。' : '在线更新服务未启用或暂不可用。';
    get('image').textContent = `MDH_IMAGE=ghcr.io/baoyuy/marketdatahub:${latest?.revision ? `sha-${latest.revision.slice(0, 7)}` : '<固定版本>'}`;
    get('history').hidden = !managed;
    const list = get('list');
    list.replaceChildren();
    if (managed && !history.length) {
      list.append(element('p', '暂无可回退的版本。'));
    } else if (managed) {
      for (const item of history) {
        const button = element('button', `回退到 ${item.version}`);
        button.append(icon('arrow'));
        button.onclick = () => confirmRollback(item);
        list.append(button);
      }
    }
    if (admin !== true && available) result(loginHint);
    else result(operation?.message, operation?.state === 'success' ? 'up' : operation?.state === 'failed' ? 'down' : 'neutral');
  }

  // The original host reports text, not percentages. Unknown messages stand on their own.
  function progress(message) {
    result(message);
    const recovering = /恢复原镜像/.test(message);
    const step = recovering ? 2 : [/核对镜像/, /获取并校验镜像|拉取镜像/, /重建三个服务|切换镜像/]
      .findIndex((pattern) => pattern.test(message));
    stages.hidden = step < 0;
    stages.replaceChildren(...['配置核对', '镜像校验', recovering ? '自动恢复' : '服务切换'].map((label, index) => {
      const node = element('li', label, index < step ? 'done' : '');
      if (index === step) node.setAttribute('aria-current', 'step');
      return node;
    }));
  }

  // The web container itself may disappear while Compose switches the three services.
  async function follow(operation) {
    resetDetails();
    options.hidden = true;
    install.hidden = notice.hidden = get('history').hidden = get('manual').hidden = true;
    toggle.querySelector('.dot').hidden = false;
    get('ok').hidden = true;
    get('status').textContent = '正在切换版本…';
    progress(operation.message);
    const deadline = Date.now() + 20 * 60 * 1000;
    while (Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      try {
        const data = await read();
        if (!data.operation) {
          result('等待更新服务恢复，暂时无法确认操作结果。');
          continue;
        }
        if (data.operation.id !== operation.id) return location.reload();
        if (data.operation.state === 'running') progress(data.operation.message);
        else if (data.operation.state === 'success') return location.reload();
        else return render(await read('?check=1'));
      } catch {
        if (redirecting) return;
        result('正在等待服务恢复连接，请勿重复提交。');
      }
    }
    stages.hidden = true;
    get('status').textContent = '未能确认更新结果';
    result('请检查部署机上的容器状态，再刷新版本。');
  }

  async function load(mode = '') {
    if (check.disabled || selection) return;
    resetDetails();
    check.disabled = true;
    get('ok').hidden = true;
    get('status').textContent = '正在检查更新…';
    install.hidden = notice.hidden = get('history').hidden = get('manual').hidden = true;
    try {
      let data = await read(mode && `?check=${mode}`);
      showCurrent(data.current);
      if (!mode && data.operation?.state !== 'running') {
        if (!data.current.revision && panel.hidden) return;
        data = await read('?check=1');
      }
      if (data.operation?.state === 'running') await follow(data.operation);
      else render(data);
    } catch {
      checkSession(true);
      get('status').textContent = '版本检查失败，请稍后重试';
      get('release').href = releases;
      toggle.querySelector('.dot').hidden = true;
    } finally {
      check.disabled = options.hidden = false;
    }
  }

  function confirmRollback(target) {
    if (!secure || check.disabled) return;
    selection = target.revision;
    get('target').textContent = `回退到 ${target.version}`;
    get('submit').textContent = '确认回退';
    result('');
    options.hidden = check.hidden = true;
    form.hidden = false;
    get('cancel').focus();
  }

  function cancel() {
    selection = null;
    form.hidden = true;
    check.hidden = false;
    options.hidden = check.disabled;
  }

  async function submit(action, revision) {
    if (!revision || !secure || check.disabled || panel.hidden) return;
    resetDetails();
    snapshotUntil = 0;
    check.disabled = true;
    cancel();
    result('正在提交请求…');
    try {
      const response = await api('/api/version', { action, revision });
      const { operation } = await response.json();
      await follow(operation);
    } catch (error) {
      if (redirecting) return;
      // The host may have accepted a POST even if the web container closed the connection.
      const data = await read('?check=1').catch(() => null);
      if (data?.operation?.state === 'running') return await follow(data.operation);
      if (data) render(data);
      else install.hidden = notice.hidden = get('history').hidden = true;
      result(`请求未确认：${error.message} 请刷新查看状态。`, 'down');
    } finally {
      check.disabled = options.hidden = false;
    }
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    submit('rollback', selection);
  });

  function close() {
    clearInterval(countdown);
    panel.hidden = true;
    toggle.setAttribute('aria-expanded', 'false');
    notes.open = get('manual').open = get('history').open = false;
    cancel();
  }

  toggle.onclick = () => {
    if (!panel.hidden) return close();
    panel.hidden = false;
    toggle.setAttribute('aria-expanded', 'true');
    load('1');
  };
  get('cancel').onclick = () => { cancel(); toggle.focus(); };
  check.onclick = () => load('force');
  window.addEventListener('focus', () => checkSession());
  window.addEventListener('pageshow', (event) => { if (event.persisted) checkSession(); });
  setInterval(() => checkSession(), 3 * 60 * 1000);
  document.addEventListener('keydown', (event) => {
    if (!panel.hidden && event.key === 'Escape') { close(); toggle.focus(); }
  });
  for (const name of ['click', 'focusin']) {
    document.addEventListener(name, (event) => {
      if (!panel.hidden && !panel.contains(event.target) && !toggle.contains(event.target)) close();
    });
  }
  load();
})();
