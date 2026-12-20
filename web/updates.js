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
  const releases = get('release').href;
  const secure = location.protocol === 'https:' || ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
  let selection, redirecting = false, checkingSession = false;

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

  function render({ current, latest, status, warning, enabled, history = [], operation, admin, oneClick }) {
    showCurrent(current);
    const available = !warning && status === 'available' && latest?.revision && current.revision !== latest.revision;
    const managed = admin === true && oneClick === true && enabled && current.revision && secure;
    toggle.querySelector('.dot').hidden = !available;
    get('ok').hidden = status !== 'current' || Boolean(warning);
    get('status').textContent = warning || (available ? `发现新版本 ${latest.version}`
      : status === 'current' ? '已是最新版本'
      : status === 'local' && latest ? `已发布 ${latest.version}` : '暂时无法确认最新版本');
    get('release').href = latest?.url?.startsWith('https://github.com/baoyuy/MarketDataHub/') ? latest.url : releases;
    install.hidden = notice.hidden = !managed || !available;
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

  // The web container itself may disappear while Compose switches the three services.
  async function follow(operation) {
    options.hidden = true;
    install.hidden = notice.hidden = get('history').hidden = get('manual').hidden = true;
    toggle.querySelector('.dot').hidden = false;
    get('ok').hidden = true;
    get('status').textContent = '正在切换版本…';
    result(operation.message);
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
        if (data.operation.state === 'running') result(data.operation.message);
        else if (data.operation.state === 'success') return location.reload();
        else return render(await read('?check=1'));
      } catch {
        if (redirecting) return;
        result('正在等待服务恢复连接，请勿重复提交。');
      }
    }
    get('status').textContent = '未能确认更新结果';
    result('请检查部署机上的容器状态，再刷新版本。');
  }

  async function load(mode = '') {
    if (check.disabled || selection) return;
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
    panel.hidden = true;
    toggle.setAttribute('aria-expanded', 'false');
    get('manual').open = get('history').open = false;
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
