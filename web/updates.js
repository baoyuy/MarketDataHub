'use strict';

(() => {
  const get = (name) => byId(`version-${name}`);
  const toggle = get('toggle'), panel = get('panel'), check = get('check');
  const options = get('options'), form = get('confirm'), token = get('token');
  const releases = get('release').href;
  const secure = location.protocol === 'https:' || ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
  const read = (query = '') => request(`/api/version${query}`, AbortSignal.timeout(15000));
  let selection;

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

  function render({ current, latest, status, warning, enabled, history, operation }) {
    showCurrent(current);
    const available = !warning && status === 'available' && latest?.revision && current.revision !== latest.revision;
    const managed = enabled && current.revision && secure;
    toggle.querySelector('.dot').hidden = !available;
    get('ok').hidden = status !== 'current' || Boolean(warning);
    get('status').textContent = warning || (available ? `发现新版本 ${latest.version}`
      : status === 'current' ? '已是最新版本'
      : status === 'local' && latest ? `已发布 ${latest.version}` : '暂时无法确认最新版本');
    get('release').href = latest?.url?.startsWith('https://github.com/baoyuy/MarketDataHub/') ? latest.url : releases;
    get('install').hidden = !managed || !available;
    get('install').onclick = () => confirmVersion('update', latest);
    get('manual').hidden = Boolean(managed);
    get('help').textContent = !secure ? '在线更新需要 HTTPS 或本机访问。'
      : !current.revision ? '本地构建不支持在线更新。' : '在线更新服务未启用或暂不可用。';
    get('image').textContent = `MDH_IMAGE=ghcr.io/baoyuy/marketdatahub:${latest?.revision ? `sha-${latest.revision.slice(0, 7)}` : '<固定版本>'}`;
    get('history').hidden = false;
    const list = get('list');
    list.replaceChildren();
    if (!managed || !history.length) {
      list.append(element('p', managed ? '暂无可回退的版本。' : '按手动更新步骤操作，将镜像改为此前使用的固定版本。'));
    } else {
      for (const item of history) {
        const button = element('button', `回退到 ${item.version}`);
        button.append(icon('arrow'));
        button.onclick = () => confirmVersion('rollback', item);
        list.append(button);
      }
    }
    result(operation?.message, operation?.state === 'success' ? 'up' : operation?.state === 'failed' ? 'down' : 'neutral');
  }

  // The web container itself may disappear while Compose switches the three services.
  async function follow(operation) {
    options.hidden = true;
    get('install').hidden = get('history').hidden = get('manual').hidden = true;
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
        else return render(data);
      } catch {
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
    get('install').hidden = get('history').hidden = get('manual').hidden = true;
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
      get('status').textContent = '版本检查失败，请稍后重试';
      get('release').href = releases;
      toggle.querySelector('.dot').hidden = true;
    } finally {
      check.disabled = options.hidden = false;
    }
  }

  function confirmVersion(action, target) {
    if (!secure || check.disabled) return;
    selection = { action, revision: target.revision };
    const verb = action === 'update' ? '更新' : '回退';
    get('target').textContent = `${verb}到 ${target.version}`;
    get('submit').textContent = `确认${verb}`;
    result('');
    options.hidden = check.hidden = true;
    form.hidden = false;
    token.focus();
  }

  function cancel() {
    token.value = '';
    selection = null;
    form.hidden = true;
    check.hidden = false;
    options.hidden = check.disabled;
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!selection || !secure || check.disabled) return;
    if (!/^[A-Za-z0-9_-]+$/.test(token.value.trim())) {
      token.value = '';
      token.focus();
      return result('更新口令格式不正确。', 'down');
    }
    check.disabled = true;
    const pending = mutate('/api/version', {
      method: 'POST', body: JSON.stringify(selection), headers: { 'X-MDH-Token': token.value.trim() },
      mode: 'same-origin', referrerPolicy: 'same-origin', redirect: 'error', signal: AbortSignal.timeout(15000)
    });
    cancel();
    result('正在提交请求…');
    try {
      await follow((await pending).operation);
    } catch (error) {
      result(`请求未确认：${error.message} 请刷新查看状态。`, 'down');
    } finally {
      check.disabled = options.hidden = false;
    }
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
