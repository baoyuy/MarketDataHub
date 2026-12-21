'use strict';

window.AlertDesk = (() => {
  const channels = { telegram: 'Telegram', wecom: '企业微信', feishu: '飞书' };
  const delivery = { web:'站内', off:'通道未启用', queued:'排队中', sending:'发送中', sent:'已发送',
    failed:'发送失败', partial:'部分送达', expired:'已过期' };
  const market = { spot:'现货', futures:'永续', system:'系统' };
  let data, editing, sending = false, tab = 'events', timer, requestId = 0, read = 0;
  const id = key => byId(`alert-${key}`);
  const symbolText = symbol => symbol === '*' ? '全部关注' : symbol;
  const kind = key => data.kinds.find(item => item.kind === key);
  const amount = n => valueOf(n) == null ? '—' : n.toLocaleString('en-US', {maximumFractionDigits: 8});

  function notice(event, now, view) {
    const node = byId('market-notice');
    const link = document.querySelector('nav a[href="#alerts"]');
    if (event && view === 'alerts') {
      read = event.t;
      try { sessionStorage.setItem('mdh-alert-read', String(read)); } catch {}
    }
    if (!read) { try { read = Number(sessionStorage.getItem('mdh-alert-read')) || 0; } catch {} }
    const unseen = event && event.t > read && event.t <= now && view !== 'alerts';
    link.classList.toggle('issue', Boolean(unseen));
    node.hidden = !unseen || now-event.t > 120000;
    if (!node.hidden) {
      const title = event.symbol === '*' ? '系统' : event.symbol;
      node.replaceChildren(icon('bell'), element('strong', title), element('span', event.detail),
        element('time', `实时提醒 · ${timeText(event.t)}`), icon('arrow'));
    }
  }

  function init() {
    byId('alerts').innerHTML = `
      <div class="desk-controls"><h1>异动提醒</h1><span class="tag" id="alert-heartbeat"></span></div>
      <p role="status" id="alert-message" hidden></p>
      <div class="alert-columns">
        <form id="alert-form" class="panel">
          <div class="panel-heading"><h2 id="alert-title">新建规则</h2><button type="button" id="alert-reset">重置</button></div>
          <fieldset id="alert-fields">
            <label>监控对象<select id="alert-symbol"></select></label>
            <label>触发条件<select id="alert-kind"></select></label>
            <label><span id="alert-label">阈值</span><input type="number" step="any" required inputmode="decimal" id="alert-threshold"></label>
            <label>冷却时间 · 分钟<input type="number" min="1" max="1440" required inputmode="numeric" id="alert-cooldown" value="30"></label>
            <p class="muted" id="alert-hint"></p>
            <label class="alert-check"><input type="checkbox" id="alert-enabled" checked>启用规则</label>
            <label class="alert-check"><input type="checkbox" id="alert-notify">同步外部通道</label>
            <button class="primary-button" id="alert-save" type="submit">保存规则</button>
          </fieldset>
        </form>
        <article class="panel alert-rules">
          <div class="panel-heading"><h2>监控规则</h2><span class="tag" id="alert-count"></span></div>
          <div class="table-wrap" id="alert-rules"></div>
          <div id="alert-channels"></div>
          <details><summary>通知设置</summary><p>站内提醒始终可用。勾选同步后，新触发的提醒还会发送给已启用的全部外部通道。请由部署者单独配置采集器，网页不保存密钥。</p>
          <a class="link" href="https://github.com/baoyuy/MarketDataHub/blob/main/docs/notifications.md" target="_blank" rel="noopener noreferrer">查看通道配置方法 →</a></details>
        </article>
      </div>
      <section class="panel alert-tape">
        <div class="panel-heading"><div class="mon-tabs" id="alert-tabs">
          <button data-tab="events" aria-pressed="true">触发记录</button><button data-tab="trades" aria-pressed="false">大单监控</button>
        </div><select id="alert-filter" aria-label="筛选币种"></select></div>
        <div class="table-wrap" id="alert-feed"></div><p class="note" id="alert-note"></p>
      </section>`;
    id('kind').onchange = () => configure(true);
    id('filter').onchange = drawFeed;
    id('reset').onclick = () => edit();
    id('tabs').onclick = event => {
      const key = event.target.closest('button')?.dataset.tab;
      if (!key) return;
      tab = key;
      for (const button of id('tabs').children) button.setAttribute('aria-pressed', button.dataset.tab === tab);
      id('feed').scrollTop = 0;
      drawFeed();
    };
    id('form').onsubmit = event => {
      event.preventDefault();
      change({action:'save', id:editing, symbol:id('symbol').value, kind:id('kind').value,
        threshold:id('threshold').valueAsNumber, cooldown:id('cooldown').disabled ? 30 : id('cooldown').valueAsNumber,
        enabled:id('enabled').checked, notify:id('notify').checked});
    };
  }

  function configure(defaultValue) {
    const spec = kind(id('kind').value);
    if (!spec) return;
    const health = spec.kind === 'health';
    if (health) id('symbol').value = '*';
    id('symbol').disabled = health;
    id('cooldown').disabled = id('cooldown').parentElement.hidden = health;
    id('threshold').step = health ? '1' : 'any';
    id('threshold').min = spec.min;
    if (defaultValue) id('threshold').value = spec.default;
    id('label').textContent = `阈值 · ${spec.unit}`;
    id('hint').textContent = spec.hint;
  }

  function edit(rule) {
    editing = rule?.id;
    id('title').textContent = rule ? `编辑规则 #${rule.id}` : '新建规则';
    id('symbol').value = rule?.symbol || '*';
    id('kind').value = rule?.kind || data.kinds[0].kind;
    id('enabled').checked = rule?.enabled ?? true;
    id('notify').checked = rule?.notify ?? false;
    id('cooldown').value = rule?.cooldown || 30;
    configure(!rule);
    if (rule) {
      id('threshold').value = rule.threshold;
      id('threshold').focus();
    }
  }

  function message(text, bad = false) {
    id('message').hidden = !text;
    id('message').textContent = text;
    id('message').className = bad ? 'down' : 'up';
  }

  async function change(payload) {
    if (sending || !data?.ready) return;
    sending = true;
    id('fields').disabled = true;
    clearTimeout(timer);
    ++requestId;
    try {
      await mutate('/api/alerts', { method:'POST', body:JSON.stringify(payload) });
      if (payload.action === 'save' || editing === payload.id) edit();
      message('规则已更新');
    } catch (error) {
      message(error.message, true);
    } finally {
      sending = false;
      id('fields').disabled = !data.ready;
      if (state.view === 'alerts') refresh();
    }
  }

  function table(root, headers, rows, empty) {
    const top = root.scrollTop, left = root.scrollLeft;
    if (!rows.length) return root.replaceChildren(element('p', empty, 'placeholder'));
    const grid = element('table');
    for (const [block, tag, entries] of [['thead','th',[headers]], ['tbody','td',rows]]) {
      const section = element(block);
      for (const fields of entries) {
        const tr = element('tr');
        for (const value of fields) {
          const cell = element(tag);
          cell.append(value ?? '—');
          tr.append(cell);
        }
        section.append(tr);
      }
      grid.append(section);
    }
    root.replaceChildren(grid);
    root.scrollTop = top;
    root.scrollLeft = left;
  }

  function ruleRow(rule) {
    const actions = element('div', null, 'alert-actions');
    const spec = kind(rule.kind);
    const active = rule.symbol === '*' || data.watch.includes(rule.symbol);
    const toggle = rule.enabled ? '暂停' : '启用';
    for (const label of ['编辑', toggle, '删除']) {
      const button = element('button', label);
      button.type = 'button';
      button.disabled = !active && label !== '删除' && !(rule.enabled && label === toggle);
      button.onclick = () => {
        if (sending) return;
        if (label === '编辑') edit(rule);
        else if (label === toggle) change({action:'toggle', id:rule.id, enabled:!rule.enabled});
        else if (window.confirm(`删除 ${symbolText(rule.symbol)} 的${spec.label}规则？历史触发记录将保留。`)) {
          change({action:'delete', id:rule.id});
        }
      };
      actions.append(button);
    }
    const label = element('strong', spec.label);
    label.append(element('small', `${symbolText(rule.symbol)} · #${rule.id}`));
    const status = !active ? '已移除关注' : rule.enabled ? '已启用' : '已暂停';
    return [label, `${amount(rule.threshold)} ${spec.unit}`, rule.kind === 'health' ? '状态变化' : `${rule.cooldown} 分钟`,
      rule.notify ? '站内 + 外部' : '站内', element('span', status, active && rule.enabled ? 'up' : 'muted'), actions];
  }

  function drawFeed() {
    const selected = id('filter').value;
    const rows = data[tab].filter(item => !selected || item.symbol === selected);
    if (tab === 'trades') {
      table(id('feed'), ['成交时间 · UTC+8','交易对','市场','主动方','成交价格','数量','金额 · USDT'],
        rows.map(row => [timeText(row.t), row.symbol, market[row.market],
          element('span', row.side === 'buy' ? '主动买入' : '主动卖出', row.side === 'buy' ? 'up' : 'down'),
          price(row.price), amount(row.qty), element('strong',price(row.value, 2))]), '暂无符合条件的大单');
      id('note').textContent = `最新 100 笔 · 仅索引升级后实时收到、金额 ≥ ${amount(data.minimum)} USDT 的单笔聚合成交。主动方按成交标记区分，并非单个账户的完整订单。`;
      return;
    }
    table(id('feed'), ['触发时间 · UTC+8','交易对','触发内容','参考价','15m','1h','4h','通知'], rows.map(row => {
      const desc = element('span', row.detail, 'alert-description');
      desc.append(element('small', `规则 #${row.ruleId} · ${kind(row.kind).label} · 阈值 ${amount(row.threshold)} ${kind(row.kind).unit}`));
      return [timeText(row.t), row.market === 'system' ? '系统' : `${row.symbol} · ${market[row.market]}`, desc, price(row.price),
        ...['15m','1h','4h'].map(key => element('span', percent(row.returns[key]), side(row.returns[key]))),
        element('span', delivery[row.delivery], ['partial','failed','expired'].includes(row.delivery) ? 'down' : 'muted')];
    }), '暂无触发记录');
    id('note').textContent = '最新 100 条 · 以检测时的参考价为基准，到期后取首个整分钟边界的收盘涨跌幅；未到期、无参考价或缺收盘时留空。此处不代表交易盈亏。';
  }

  function options(input, items) {
    if (input.dataset.items === JSON.stringify(items)) return;
    const previous = input.value;
    input.dataset.items = JSON.stringify(items);
    input.replaceChildren(...items.map(([key, text]) => new Option(text, key)));
    if (items.some(([key]) => key === previous)) input.value = previous;
  }

  function render(payload) {
    const first = !data;
    const previous = data;
    data = payload;
    const stale = !data.updated || data.now-data.updated > 60000;
    id('heartbeat').textContent = !data.ready ? '等待采集器初始化' : !data.updated ? '等待提醒服务心跳'
      : `${stale ? '心跳已过期' : '监测中'} · ${timeText(data.updated)} UTC+8`;
    id('heartbeat').classList.toggle('down', stale);
    id('fields').disabled = !data.ready || sending;
    // If this symbol was removed mid-edit, never silently broaden a rule to all pairs.
    const selected = id('symbol').value;
    const extra = selected && selected !== '*' && !data.watch.includes(selected) ? [[selected,`${selected} · 已移除`]] : [];
    options(id('symbol'), [['*','全部关注'], ...data.watch.map(key => [key,key]), ...extra]);
    options(id('kind'), data.kinds.map(spec => [spec.kind, spec.label]));
    if (first) edit();
    const symbols = [...new Set([...data.events,...data.trades].map(row => row.symbol))].sort();
    options(id('filter'), [['','全部币种'], ...symbols.map(key => [key,key === '*' ? '系统' : key])]);
    if (first || JSON.stringify([data.rules, data.watch]) !== JSON.stringify([previous.rules, previous.watch])) {
      id('count').textContent = `启用 ${data.rules.filter(rule => rule.enabled).length} · 共 ${data.rules.length} / ${data.limit}`;
      table(id('rules'), ['条件 / 范围','阈值','冷却','通知','状态','操作'], data.rules.map(ruleRow), '还没有规则。保存第一条规则后，采集器将在后台监测。');
    }
    id('channels').replaceChildren(element('span','站内 · 已开启','up'), ...Object.entries(channels).map(([key,label]) => {
      const state = data.channels[key];
      const text = !data.updated || stale ? '未知' : {ready:'已配置', invalid:'配置异常', off:'未配置'}[state];
      return element('span', `${label} · ${text}`, stale ? '' : state === 'ready' ? 'up' : state === 'invalid' ? 'down' : '');
    }));
    drawFeed();
    notice(data.events[0], data.now, 'alerts');
  }

  function close() {
    ++requestId;
    clearTimeout(timer);
  }

  async function open(signal) {
    close();
    if (sending || signal.aborted || document.hidden) return;
    if (!id('form')) init();
    const current = requestId;
    try {
      const payload = await request('/api/alerts', signal);
      if (!signal.aborted && current === requestId) render(payload);
    } catch (error) {
      if (current === requestId && !signal.aborted) {
        console.warn('提醒未更新', error.message);
        id('heartbeat').textContent = '刷新失败 · 数据可能过期';
        id('fields').disabled = true;
      }
    } finally {
      if (current === requestId && !signal.aborted) timer = setTimeout(() => open(signal), 5000);
    }
  }
  return { open, close, notice };
})();
