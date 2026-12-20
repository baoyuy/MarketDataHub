'use strict';

window.Monitor = (() => {
  const rankings = {
    volume: ['成交额榜', 'volume', -1], gainers: ['涨幅榜', 'change', -1], losers: ['跌幅榜', 'change', 1],
    m5: ['5m 异动', 'm5', -1], h1: ['1h 异动', 'h1', -1]
  };
  const columns = { symbol: '合约', last: '最新价', change: '24h 涨跌', m5: '5m 涨跌', h1: '1h 涨跌', volume: '24h 成交额 · USDT' };
  const filters = { all: '全部', problem: '需检查', window: '可测覆盖', event: '事件记录' };
  const states = { ok: '正常', gap: '有缺口', late: '延迟', missing: '无记录', event: '按事件',
    down: '连接中断', waiting: '等待新推送', fallback: 'REST 兜底' };
  const repairs = { none: '原始快照不可补', close: '仅收盘可复核', trade: '按序号尝试补缺',
    candle: '收盘可复核', limited: '限上游可查范围' };
  const pageSize = 40;
  let radarData, sources, rank = 'volume', sort = 'volume', direction = -1, page = 0, filter = 'all';
  let following = null;

  function action(text, attr, key) {
    const button = element('button', text);
    button.type = 'button';
    button.dataset[attr] = key;
    return button;
  }

  function initRadar() {
    // Only fixed layout goes into this template. Market and announcement data
    // are rendered as text nodes, including external titles and symbols.
    byId('radar').innerHTML = `
      <div class="mon-panels">
        <article class="panel mon-overview">
          <div class="panel-heading"><h1>市场宽度 <span class="count" id="radar-total"></span></h1><span class="meta" id="radar-time"></span></div>
          <div class="mon-breadth">
            <div>
              <span class="meta">24h 上涨占比</span>
              <strong id="radar-pct"></strong>
              <div id="radar-split"></div><div id="radar-tally"></div>
              <p class="muted">24h 成交额 <b id="radar-turnover"></b> USDT</p>
            </div>
            <div id="radar-distribution" role="img"></div>
          </div>
        </article>
        <article class="panel mon-news">
          <div class="panel-heading"><h2>币安公告</h2><span class="meta">近期发布 · 北京时间</span></div>
          <div id="radar-news"></div>
        </article>
      </div>
      <article class="panel mon-list">
        <div class="mon-toolbar">
          <div class="mon-tabs" role="group" aria-label="市场排行" id="radar-ranks"></div>
          <label class="field"><input type="search" id="radar-search" maxlength="36" placeholder="搜索合约" aria-label="搜索市场合约" autocomplete="off"></label>
        </div>
        <p class="note" id="radar-message" role="status" hidden></p>
        <div class="table-wrap"><table aria-label="USDT 永续合约排行">
          <thead><tr id="radar-columns"><th>近 1h</th><th>操作</th></tr></thead>
          <tbody id="radar-rows"></tbody>
        </table></div>
        <p id="radar-empty" class="placeholder" hidden></p>
        <div class="mon-pagination">
          <p class="muted" id="radar-caption"></p>
          <div><button id="radar-prev" aria-label="上一页">上一页</button><span id="radar-page"></span><button id="radar-next" aria-label="下一页">下一页</button></div>
        </div>
      </article>`;
    byId('radar-search').before(icon('search'));
    for (const [key, [title, field, order]] of Object.entries(rankings)) {
      const button = action(title, 'rank', key);
      button.onclick = () => {
        rank = key; sort = field; direction = order; page = 0; drawRows();
      };
      byId('radar-ranks').append(button);
    }
    const first = byId('radar-columns').firstElementChild;
    for (const [key, title] of Object.entries(columns)) {
      const th = element('th');
      const button = action(title, 'sort', key);
      button.onclick = () => {
        direction = sort === key ? -direction : key === 'symbol' ? 1 : -1;
        sort = key; page = 0; drawRows();
      };
      th.append(button);
      first.before(th);
    }
    byId('radar-search').oninput = () => { page = 0; drawRows(); };
    byId('radar-prev').onclick = () => { page--; drawRows(); };
    byId('radar-next').onclick = () => { page++; drawRows(); };
  }

  function breadth(rows) {
    const count = rows.length;
    const gainers = rows.filter((r) => r.change > 0).length;
    const losers = rows.filter((r) => r.change < 0).length;
    const even = count - gainers - losers;
    byId('radar-total').textContent = `${count} 个永续合约`;
    byId('radar-pct').textContent = count ? (100 * gainers / count).toFixed(1) + '%' : '—';
    byId('radar-turnover').textContent = count ? compact(rows.reduce((total, r) => total + r.volume, 0)) : '—';
    byId('radar-split').replaceChildren(track([['up', gainers], ['muted', even], ['down', losers]]));
    byId('radar-tally').replaceChildren(element('span', `上涨 ${gainers}`, 'up'), element('span', `平盘 ${even}`),
      element('span', `下跌 ${losers}`, 'down'));

    const bins = [0, 0, 0, 0, 0, 0, 0];
    for (const {change} of rows) {
      const step = Math.abs(change) >= 5 ? 3 : Math.abs(change) >= 2 ? 2 : 1;
      bins[3 + Math.sign(change) * step]++;
    }
    const labels = ['≤−5%', '−5~−2', '−2~0', '平盘', '0~2', '2~5', '≥5%'];
    const peak = Math.max(1, ...bins);
    const distribution = byId('radar-distribution');
    distribution.setAttribute('aria-label', '24 小时涨跌分布（%） ' + labels.map((label, i) => `${label}: ${bins[i]}`).join('，'));
    distribution.replaceChildren(...bins.map((size, i) => {
      const cell = element('div', null, side(i - 3) || 'muted');
      const tube = element('div');
      const fill = element('span');
      fill.style.height = `${100 * size / peak}%`;
      fill.style.opacity = .38 + .2 * Math.abs(i - 3);
      tube.append(fill);
      cell.append(element('b', size), tube, element('span', labels[i]));
      return cell;
    }));
  }

  // Preserve the 13 sample slots. A missing 5m bucket must break the path,
  // not compress elapsed time or invent a movement through the missing data.
  function trend(values) {
    const points = values.filter(Number.isFinite);
    if (!values.some((v, i) => Number.isFinite(v) && Number.isFinite(values[i - 1]))) return element('span', '—', 'muted');
    const min = Math.min(...points), max = Math.max(...points);
    const space = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(space, 'svg');
    svg.setAttribute('viewBox', '0 0 98 28');
    svg.setAttribute('class', 'mon-trend ' + side(points.at(-1) - points[0]));
    svg.setAttribute('aria-label', `近一小时 ${points.length} 个有效样本`);
    const path = document.createElementNS(space, 'path');
    path.setAttribute('d', values.map((v, i) => {
      if (!Number.isFinite(v)) return '';
      const y = max === min ? 14 : 26 - 24 * (v - min) / (max - min);
      return `${Number.isFinite(values[i - 1]) ? 'L' : 'M'}${1 + i * 96 / (values.length - 1)},${y.toFixed(2)}`;
    }).join(' '));
    svg.append(path);
    return svg;
  }

  async function follow(symbol) {
    if (following) return;
    following = symbol;
    const note = byId('radar-message');
    note.hidden = true;
    drawRows();
    try {
      const result = await mutate('/api/watchlist', { method: 'POST', body: JSON.stringify({symbol}) });
      state.watchlist = result.symbols;
      note.className = 'note up';
      note.textContent = `已永久关注 ${symbol}，首批行情到达后即可打开图表。`;
    } catch (error) {
      note.className = 'note down';
      note.textContent = `关注失败：${error.message}`;
    } finally {
      following = null;
      note.hidden = false;
      drawRows();
    }
  }

  function contractRow(row, watched, available) {
    const {symbol, last, volume, change, h1, m5} = row;
    const tr = element('tr');
    const name = element('td');
    name.append(asset(symbol));
    name.title = `采样于 ${timeText(row.updated, true)}`;
    const graph = element('td');
    graph.append(trend(row.trend));
    const turnover = element('td', compact(volume));
    turnover.title = `${price(volume, 2)} USDT`;
    const tools = element('td');
    if (row.watchable === false) {
      tools.append(element('span', '仅行情', 'muted'));
    } else if (available) {
      const open = action('看图', 'openMarket', symbol);
      open.setAttribute('aria-label', `查看 ${symbol} 图表`);
      open.onclick = () => { setSymbol(symbol); location.hash = '#market'; };
      tools.append(open);
    } else if (watched) tools.append(element('span', '待采集', 'muted'));
    if (!watched && row.watchable !== false) {
      const add = action(following === symbol ? '保存中' : '＋ 关注', 'follow', symbol);
      add.setAttribute('aria-label', `永久关注 ${symbol}`);
      add.disabled = Boolean(following);
      add.onclick = () => follow(symbol);
      tools.append(add);
    }
    const quote = element('td', last.toLocaleString('en-US', { maximumSignificantDigits: 10 }));
    const changes = [change, m5, h1].map((v) => element('td', percent(v, v != null && Math.abs(v) < .01 && v !== 0 ? 4 : 2), side(v)));
    tr.append(name, quote, ...changes, turnover, graph, tools);
    [quote, ...changes, turnover].forEach((cell, index) => {
      cell.dataset.label = ['最新价', '24h 涨跌', '5m 涨跌', '1h 涨跌', '成交额 · USDT'][index];
    });
    return tr;
  }

  function drawRows() {
    const query = byId('radar-search').value.trim().toUpperCase().replace('/', '');
    const movers = rank === 'm5' || rank === 'h1';
    const rows = radarData.rows.filter((item) => item.symbol.includes(query)
      && (rank !== 'gainers' || item.change > 0) && (rank !== 'losers' || item.change < 0)
      && (!movers || Number.isFinite(item[rank])));
    const absolute = movers && rank === sort;
    rows.sort((a, b) => {
      if (sort === 'symbol') return direction * a.symbol.localeCompare(b.symbol);
      if (a[sort] == null || b[sort] == null) return Number(a[sort] == null) - Number(b[sort] == null);
      const delta = absolute ? Math.abs(a[sort]) - Math.abs(b[sort]) : a[sort] - b[sort];
      return direction * delta || a.symbol.localeCompare(b.symbol);
    });
    for (const button of byId('radar-ranks').children) button.setAttribute('aria-pressed', String(button.dataset.rank === rank));
    for (const button of byId('radar-columns').querySelectorAll('button')) {
      const active = sort === button.dataset.sort;
      button.parentElement.setAttribute('aria-sort', !active ? 'none' : direction === 1 ? 'ascending' : 'descending');
      button.textContent = columns[button.dataset.sort] + (!active ? '' : direction === 1 ? ' ↑' : ' ↓');
    }
    const pages = Math.ceil(rows.length / pageSize);
    page = Math.max(0, Math.min(pages - 1, page));
    byId('radar-page').textContent = `${pages ? page + 1 : 0} / ${pages}`;
    byId('radar-prev').disabled = page === 0;
    byId('radar-next').disabled = page + 1 >= pages;
    byId('radar-caption').textContent = `${rows.length} 个合约 · 每 5 分钟采样${movers ? ' · 仅含可对齐样本' : ''}${absolute ? ' · 按涨跌幅绝对值排序' : ''}`;
    byId('radar-empty').hidden = rows.length > 0;
    byId('radar-empty').textContent = !radarData.rows.length ? '暂无全市场采样，请检查采集服务。'
      : movers && !query ? '尚无可对齐的历史样本' : '当前榜单暂无匹配合约';
    const watch = new Set((state.watchlist || []).map((s) => s.symbol));
    const available = new Set(state.symbols.map((s) => s.symbol));
    const shown = rows.slice(page * pageSize, (page + 1) * pageSize);
    byId('radar-rows').replaceChildren(...shown.map((item) => contractRow(item, watch.has(item.symbol), available.has(item.symbol))));
  }

  function radar(data) {
    if (!radarData) initRadar();
    radarData = data;
    breadth(data.rows);
    const stamp = byId('radar-time');
    stamp.textContent = data.updated ? `${data.delayed ? '延迟 · ' : ''}${timeText(data.updated)}` : '等待采样';
    stamp.classList.toggle('neutral', data.delayed);
    const news = data.announcements.map((item) => {
      const row = element('div');
      const date = Number(item.t);
      row.append(element('time', date > 0 && date <= data.now + 5000 ? timeText(date).slice(0, 11) : '—'), element('span', item.title));
      return row;
    });
    if (!news.length) news.push(element('p', '暂无近期公告', 'placeholder'));
    byId('radar-news').replaceChildren(...news);
    drawRows();
  }

  function initQuality() {
    byId('quality').innerHTML = `
      <article class="panel">
        <div class="panel-heading"><h2>数据源监测</h2><select id="quality-symbol" aria-label="监测合约"></select></div>
        <div id="quality-filters" class="mon-tabs" role="group" aria-label="数据源筛选"></div>
        <div class="table-wrap"><table aria-label="数据源状态"><thead><tr><th>数据源</th><th>状态</th><th>最近事件 · UTC+8</th><th>REST 兜底</th><th>Parquet 落盘</th><th>窗口覆盖 / 修补范围</th></tr></thead>
        <tbody id="quality-rows"></tbody></table></div>
        <p id="quality-empty" class="placeholder" hidden></p>
        <p class="note">时间均为 UTC+8。WS 按最近有效推送判断，距今不是网络延迟；成交和强平没有事件不代表断连。REST 兜底不补原始推送。落盘为升级后最近一次归档登记，下方为已写入的最大事件时刻，不保证此前无缺口。— 表示无证据或不适用。</p>
      </article>`;
    byId('quality-symbol').onchange = drawFeeds;
    for (const key of Object.keys(filters)) {
      const button = action('', 'quality', key);
      button.onclick = () => { filter = key; drawFeeds(); };
      byId('quality-filters').append(button);
    }
  }

  function age(seconds) {
    if (seconds == null) return '—';
    if (seconds < -5) return `超前 ${-seconds} 秒`;
    if (seconds < 60) return `${Math.max(0, seconds)} 秒`;
    if (seconds < 3600) return `${(seconds / 60).toFixed(1)} 分钟`;
    if (seconds < 86400) return `${(seconds / 3600).toFixed(1)} 小时`;
    return `${(seconds / 86400).toFixed(1)} 天`;
  }

  function drawFeeds() {
    const feeds = sources.find((row) => row.symbol === byId('quality-symbol').value)?.feeds || [];
    const groups = {
      all: feeds, problem: feeds.filter((feed) => !['ok', 'event'].includes(feed.state)),
      window: feeds.filter((feed) => feed.expected > 0), event: feeds.filter((feed) => feed.irregular || feed.state === 'event')
    };
    for (const button of byId('quality-filters').children) {
      const key = button.dataset.quality;
      button.setAttribute('aria-pressed', String(filter === key));
      button.textContent = `${filters[key]} ${groups[key].length}`;
    }
    byId('quality-empty').hidden = Boolean(groups[filter].length);
    byId('quality-empty').textContent = filter === 'problem' ? '当前没有异常状态' : '暂无对应记录';
    byId('quality-rows').replaceChildren(...groups[filter].map((feed) => {
      const tr = element('tr');
      const stateCell = element('td');
      stateCell.append(element('span', states[feed.state], `mon-state mon-${feed.state}`));
      const fine = (text) => element('small', text, 'muted');
      if (feed.downSince) stateCell.append(fine(`中断自 ${timeText(feed.downSince)}`));
      else if (feed.state === 'fallback') stateCell.append(fine(`WS ${states[feed.wsState] || '未确认'}`));
      else if (feed.restoredAt && feed.wsState === 'waiting') stateCell.append(fine(`重连 ${timeText(feed.restoredAt)}`));
      const live = element('td', `${feed.channel ? 'WS ' : ''}${timeText(feed.time, true)}`);
      live.append(fine([feed.time && `距今 ${age(feed.age)}`, feed.wsReceived && `接收 ${timeText(feed.wsReceived).slice(-8)}`]
        .filter(Boolean).join(' · ')));
      const rest = element('td', timeText(feed.restTime, true));
      if (feed.restReceived) rest.append(fine(`接收 ${timeText(feed.restReceived)}`));
      const disk = element('td', timeText(feed.archiveAt, true));
      if (feed.archiveThrough) disk.append(fine(`事件至 ${timeText(feed.archiveThrough, true)}`));
      const count = element('td');
      if (feed.expected > 0) {
        const bar = element('progress');
        bar.max = feed.expected;
        bar.value = feed.have;
        bar.setAttribute('aria-label', `${feed.name} 窗口覆盖`);
        count.append(bar, `${feed.have} / ${feed.expected}`);
        count.className = feed.have === feed.expected ? 'up' : 'neutral';
      } else if (!feed.repair) count.textContent = '—';
      if (repairs[feed.repair]) count.append(fine(repairs[feed.repair]));
      tr.append(element('td', feed.name), stateCell, live, rest, disk, count);
      return tr;
    }));
  }

  function quality(rows) {
    byId('quality').hidden = !rows.length;
    if (!rows.length) return;
    if (!sources) initQuality();
    const picker = byId('quality-symbol');
    const selected = picker.value || state.symbol;
    if (!sources || rows.length !== sources.length || rows.some((item, i) => sources[i].symbol !== item.symbol)) {
      picker.replaceChildren(...rows.map(({symbol}) => new Option(symbol, symbol)));
      if (rows.some((r) => r.symbol === selected)) picker.value = selected;
    }
    sources = rows;
    drawFeeds();
  }

  return { radar, quality };
})();
