import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { promisify } from 'node:util';
import test from 'node:test';
import { chromium, request } from 'playwright-core';

const execFileAsync = promisify(execFile);
const username = 'DemoUser42', password = ' local-test-only-password ', code = 'a'.repeat(32);

async function seed(directory, symbol, value) {
  const folder = join(directory, 'klines', symbol);
  await mkdir(folder, { recursive: true });
  const now = Date.UTC(2025, 0, 2);
  const snapshot = {
    time: { serverTime: now },
    [`${symbol}_24h`]: { lastPrice: value, priceChangePercent: -2 },
    depth: { bids: [[value - 1, 2]], asks: [[value + 1, 3]] }
  };
  for (const [frame, minutes] of Object.entries({ '5m': 5, '15m': 15, '1h': 60, '4h': 240, '1d': 1440 })) {
    const width = minutes * 60000;
    snapshot[`${symbol}_${frame}`] = Array.from({ length: 120 }, (_, index) => {
      const end = now - (119 - index) * width;
      return [end - width, value, value + 3, value - 1, value + index % 3, 100 + index, end - 1];
    });
  }
  await writeFile(join(folder, '20250102T000000Z.json'), JSON.stringify(snapshot));
}

async function service(context, { initial = false } = {}) {
  const root = await mkdtemp(join(tmpdir(), 'mdh-dashboard-'));
  const directory = join(root, 'data');
  const env = { ...process.env, MDH_REVISION: '', MDH_ADMIN_DIR: join(root, 'admin'), MDH_ADMIN_USER: username, MDH_ADMIN_HOST: '' };
  let server;
  context.after(async () => {
    if (server && server.exitCode == null) {
      const exited = once(server, 'exit');
      server.kill();
      await exited;
    }
    await rm(root, { recursive: true, force: true });
  });
  await mkdir(directory);
  const setup = execFileAsync('python3', ['-B', 'admin.py', initial ? 'init' : 'set-password'], { env });
  setup.child.stdin.end(initial ? code : password);
  await setup;
  server = spawn('python3', ['-Bu', 'web.py', '--data', directory, '--host', '127.0.0.1', '--port', '0'], {
    stdio: ['ignore', 'pipe', 'inherit'], env
  });
  const lines = createInterface({ input: server.stdout });
  const [startup] = await Promise.race([once(lines, 'line'), once(server, 'exit').then(() => { throw new Error('Web server failed to start'); })]);
  const url = startup.match(/http:\/\/127\.0\.0\.1:\d+/)[0];
  const api = await request.newContext({ baseURL: url, extraHTTPHeaders: { Origin: url } });
  context.after(() => api.dispose());
  if (!initial) {
    assert.equal((await api.post('/login', { data: { username, password } })).status(), 200);
    assert.equal((await api.get('/api/session')).status(), 204);
  }
  return { api, url, directory };
}

async function dashboard(context, options) {
  const { api, url, directory } = await service(context, options);
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  context.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, storageState: await api.storageState() });
  page.setDefaultTimeout(4500);
  return { page, url, directory };
}

test('dashboard: empty start, historical quotes, chart controls, navigation and small screens', { timeout: 30000 }, async (context) => {
  const { page, url, directory } = await dashboard(context);
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('console', (message) => { if (message.type() === 'error') errors.push(message.text()); });
  await page.goto(url);
  await page.getByText('等待首批行情').waitFor();
  await seed(directory, 'BTCUSDT', 10000);
  await seed(directory, 'ETHUSDT', 1500);
  await page.locator('#refresh').click();
  await page.locator('#chart canvas').first().waitFor();
  assert.equal(await page.locator('#mode').textContent(), '历史快照');
  assert.equal(await page.locator('#candle-status').getAttribute('data-state'), 'history');
  assert.ok(await page.locator('#countdown').isHidden());
  assert.equal(await page.locator('.performance button').count(), 5);
  assert.equal(await page.locator('.level').count(), 2);
  await page.getByRole('button', { name: '只看买盘' }).click();
  assert.equal(await page.locator('.level').count(), 1);
  await page.getByRole('button', { name: '切换移动平均线' }).click();
  assert.ok(await page.locator('#ma-values').isHidden());
  await page.getByRole('button', { name: '面积图' }).click();
  await page.getByRole('button', { name: '展开图表' }).click();
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#expand').getAttribute('aria-pressed'), 'false');
  await page.locator('[data-frame="1h"]').click();
  await page.locator('#ohlc time').getByText('01-02 07:00').waitFor();
  await page.locator('#choose').click();
  await page.locator('#query').fill('eth');
  await page.locator('#matches button').click();
  await page.locator('#pair').getByText('ETH/USDT').waitFor();
  await page.locator('#chart-note').waitFor({ state: 'hidden' });
  assert.equal(await page.locator('#price').textContent(), '1,500.00');
  await page.locator('#theme').click();
  assert.ok(await page.locator('html.light').count());
  await page.locator('nav a[href="#forecasts"]').click();
  await page.locator('#scores-note').waitFor();
  assert.match(await page.locator('#scores').innerText(), /暂无样本/);
  await page.locator('nav a[href="#system"]').click();
  await page.locator('#coverage tr').first().waitFor();
  assert.equal(await page.locator('#coverage tr').count(), 2);
  await page.locator('nav a[href="#market"]').click();
  await page.locator('#chart canvas').first().waitFor();
  for (const width of [1024, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 830 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${width}px overflow`);
    const toolbar = await page.locator('.toolbar').boundingBox();
    const expand = await page.locator('#expand').boundingBox();
    assert.ok(expand.x + expand.width <= toolbar.x + toolbar.width + 1, `${width}px controls clipped`);
  }
  assert.deepEqual(errors, []);
});

test('live candles: tick size, wick-only revisions, rollover, expiry and stream switching', { timeout: 20000 }, async (context) => {
  const { page, url, directory } = await dashboard(context);
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await seed(directory, 'BTCUSDT', 100);
  const start = Date.UTC(2026, 11, 14);
  const width = 15 * 60000;
  const bar = (openMs, span = width) => ({ openMs, closeMs: openMs + span - 1, open: 100, high: 102, low: 97, close: 100, volume: 50 });
  const candles = Array.from({ length: 120 }, (_, i) => bar(start - (120 - i) * width));
  const live = { ...bar(start), updated: start + 1000, close: 101.4 };
  const initial = { symbol: 'BTCUSDT', frame: '15m', source: 'database', candles, live, tickSize: '0.10', serverTime: live.updated };
  await page.route('**/api/symbols/BTCUSDT/candles?*', (route) => {
    const frame = new URL(route.request().url()).searchParams.get('frame');
    const weekly = { ...initial, frame, candles: [], live: { ...live, closeMs: start + 7 * 86400000 - 1 } };
    return route.fulfill({ json: frame === '1w' ? weekly : initial });
  });
  await page.addInitScript(() => {
    window.streams = [];
    window.EventSource = class {
      constructor(url) { this.url = url; window.streams.push(this); }
      close() { this.closed = true; }
    };
  });
  const emit = (data, index = 0) => page.evaluate(([message, i]) => {
    window.streams[i].onmessage({ data: JSON.stringify(message) });
  }, [{ ...initial, candles: candles.slice(-2), ...data }, index]);
  const text = (id) => page.locator(`#${id}`).textContent();
  await page.goto(url);
  await page.locator('#candle-status[data-state="live"]').waitFor();
  assert.equal(await page.locator('[data-frame]').count(), 11);
  assert.equal(await text('price'), '101.4');
  assert.match(await text('ma-values'), /MA7 100\.2/);
  assert.match(await text('countdown'), /^00:14:\d\d$/);
  assert.equal(await page.evaluate(() => window.streams[0].url), '/api/symbols/BTCUSDT/candles/stream?frame=15m');
  const revised = { ...live, high: 104.3, low: 96.6, volume: 234.5, updated: start + 2000 };
  await emit({ serverTime: revised.updated, live: revised });
  assert.match(await text('ohlc'), /高104\.3低96\.6收101\.4/);
  assert.match(await text('volume'), /234\.5/);
  const correction = [{ ...candles.at(-2), close: 101.4 }, candles.at(-1)];
  await emit({ serverTime: start + 3000, live: revised, candles: correction });
  assert.match(await text('ma-values'), /MA7 100\.4/);
  const next = { ...bar(start + width), updated: start + width + 10, close: 98.3 };
  const completed = { ...revised, close: 100.7 };
  await emit({ serverTime: next.updated, live: next, candles: [candles.at(-1), completed] });
  await emit({ serverTime: revised.updated, live: revised }); // older response cannot rewind the chart
  assert.equal(await text('price'), '98.3');
  assert.match(await text('ohlc'), /12-14 08:15/);
  await emit({ serverTime: next.updated + 16000, live: next });
  assert.ok(await page.locator('#countdown').isHidden());
  assert.match(await text('ohlc'), /12-14 08:00.*收100\.7/);
  await page.locator('[data-frame="1w"]').click();
  await page.locator('#candle-status[data-state="live"]').waitFor();
  assert.match(await text('countdown'), /6天 23:59:/);
  await emit({ serverTime: next.updated + 18000, live: next });
  assert.equal(await text('price'), '101.4');
  assert.ok(await page.evaluate(() => window.streams[0].closed && window.streams[1].url.endsWith('frame=1w')));
  await page.evaluate(() => window.streams[1].onerror());
  await page.locator('#candle-status[data-state="delayed"]').waitFor();
  await page.waitForFunction(() => window.streams.length === 3, null, { timeout: 6000 });
  await page.locator('nav a[href="#system"]').click();
  await page.waitForFunction(() => window.streams.every((s) => s.closed));
  assert.deepEqual(errors, []);
});

test('archive: disk warnings, merge counters, scoped profiles and usage views', { timeout: 20000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('console', (message) => { if (message.type() === 'error') errors.push(message.text()); });
  const unit = 1024 ** 3;
  const storage = {
    freeBytes: 2 * unit, totalBytes: 100 * unit, dailyBytes: unit / 2, remainingDays: 4, warning: '数据盘空间不足',
    days: [{ day: '2026-12-20', rows: 40000, parts: 3, bytes: unit }],
    symbols: [{ symbol: 'BTCUSDT', rows: 20000, bytes: unit / 2 }],
    kinds: [{ market: 'spot', kind: 'bookTicker', rows: 40000, bytes: unit }],
    profiledRows: 20000, keyedRows: 15000, duplicateRows: 3
  };
  const compaction = {
    state: 'blocked', error: '原分片校验失败', mergedParts: 1498, verifiedRows: 67000,
    savedBytes: 5 * 1024 ** 2, pendingCleanup: 12, lastMergeMs: Date.UTC(2026, 11, 20)
  };
  const archive = { archivedRows: 40000, sizeBytes: unit, parts: 3, pendingRows: 2, storage, compaction };
  await page.route('**/api/overview?coverage=1', (route) => route.fulfill({ json: {
    mode: 'live', generatedAt: Date.now(), symbols: [], services: { collector: { status: 'healthy' }, verifier: { status: 'healthy' } },
    database: { available: true, sizeMiB: 94 }, archive
  } }));
  await page.goto(`${url}/#system`);
  await page.getByText('数据盘空间不足').waitFor();
  await page.getByText(/原分片校验失败/).waitFor();
  const text = (id) => page.locator(`#${id}`).textContent();
  assert.equal(await text('mode'), '服务需检查');
  assert.equal(await text('merge-state'), '受阻');
  assert.equal(await text('merge-parts'), '1,498');
  assert.equal(await text('merge-rows'), '67,000');
  assert.equal(await text('merge-cleanup'), '12');
  assert.equal(await text('merge-saved'), '5.00 MiB');
  assert.match(await text('merge-note'), /12-20 08:00:00 UTC\+8/);
  assert.equal(await text('disk-free'), '2.00 GiB');
  assert.equal(await text('disk-growth'), '512.00 MiB');
  assert.equal(await text('disk-days'), '4 天');
  assert.equal(await text('profile-rate'), '0.02%');
  assert.match(await text('profile-note'), /3 \/ 15,000/);
  assert.deepEqual(await page.locator('#usage-rows td').allTextContents(), ['2026-12-20', '40,000', '3', '1.00 GiB', '100.00%']);
  await page.getByRole('button', { name: '币种', exact: true }).click();
  assert.deepEqual(await page.locator('#usage-rows td').allTextContents(), ['BTCUSDT', '20,000', '512.00 MiB', '50.00%']);
  assert.match(await text('usage-note'), /分摊/);
  await page.getByRole('button', { name: '类型', exact: true }).click();
  assert.match(await text('usage-rows'), /现货 · bookTicker/);
  for (const width of [1024, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 830 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${width}px storage overflow`);
    assert.ok(await page.locator('#storage .panel-heading').first().evaluate((node) => node.scrollWidth <= node.clientWidth));
  }
  Object.assign(compaction, { state: 'working', error: null, pendingCleanup: 0 });
  Object.assign(storage, { warning: null, keyedRows: 0, duplicateRows: 0, dailyBytes: null, remainingDays: null, kinds: [] });
  await page.locator('#refresh').click();
  await page.getByText('合并中').waitFor();
  assert.equal(await text('mode'), '服务正常');
  assert.equal(await text('profile-rate'), '—');
  assert.equal(await text('disk-days'), '—');
  assert.ok(await page.locator('#storage-alert').isHidden());
  assert.ok(await page.locator('#usage-table').isHidden());
  assert.equal(await page.locator('[data-usage="kinds"]').getAttribute('aria-pressed'), 'true');
  await page.getByRole('button', { name: '日期', exact: true }).click();
  assert.ok(await page.locator('#usage-table').isVisible());
  // The old collector may serve a catalog without storage counters during upgrade.
  delete archive.compaction;
  delete archive.storage;
  archive.parts = 1234;
  await page.locator('#refresh').click();
  await page.locator('#archive-parts').getByText('1,234').waitFor();
  assert.ok(await page.locator('#compaction').isHidden());
  assert.ok(await page.locator('#storage').isHidden());
  assert.equal(await text('archive-size'), '1.00 GiB');
  assert.deepEqual(errors, []);
});

test('versions: local and offline checks do not claim current or offer privileged actions', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const data = await (await page.request.get(`${url}/api/version`)).json();
  assert.equal(data.current.version, '本地构建');
  const latest = { version: 'sha-aaaaaaa', revision: 'a'.repeat(40) };
  const queries = [];
  await page.route('**/api/version?*', (route) => {
    const check = new URL(route.request().url()).searchParams.get('check');
    queries.push(check);
    return route.fulfill({ json: check === 'force'
      ? { ...data, status: 'unknown', warning: '暂时无法确认 GitHub 镜像发布状态' }
      : { ...data, status: 'local', latest } });
  });
  await page.setViewportSize({ width: 320, height: 540 });
  await page.goto(url);
  const badge = page.locator('#version-toggle');
  await badge.getByText('本地构建').waitFor();
  assert.deepEqual(queries, []);
  await badge.press('Enter');
  await page.getByText('已发布 sha-aaaaaaa').waitFor();
  await page.getByText('Docker 手动更新').click();
  await page.getByText('MDH_IMAGE=ghcr.io/baoyuy/marketdatahub:sha-aaaaaaa').waitFor();
  const rect = await page.locator('#version-panel').boundingBox();
  assert.ok(rect.x >= 0 && rect.x + rect.width <= 320 && rect.y + rect.height <= 540);
  await page.getByRole('button', { name: '检查更新' }).click();
  await page.getByText('暂时无法确认 GitHub 镜像发布状态').waitFor();
  assert.deepEqual(queries, ['1', 'force']);
  assert.ok(await page.locator('#version-ok').isHidden());
  assert.ok(await page.locator('#version-install').isHidden());
  await page.keyboard.press('Escape');
  assert.equal(await badge.getAttribute('aria-expanded'), 'false');
  assert.ok(await badge.evaluate((node) => node === document.activeElement));
});

test('admin: activate a custom account, log out and sign back in on mobile', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context, { initial: true });
  await page.setViewportSize({ width: 320, height: 640 });
  const submissions = [];
  page.on('request', (request) => {
    if (request.url() === `${url}/login` && request.method() === 'POST') {
      submissions.push({ origin: request.headers().origin, data: request.postDataJSON() });
    }
  });
  await page.route('**/api/version?*', (route) => route.continue({ url: `${url}/api/version` }));
  async function enterUsername() {
    const account = page.getByLabel('账号');
    await page.locator('#username:focus').waitFor();
    assert.ok(await account.isEditable());
    assert.equal(await account.inputValue(), '');
    assert.ok(await account.evaluate((field) => field.validity.valueMissing));
    assert.equal(await account.getAttribute('autocomplete'), 'username');
    await account.fill(username);
  }
  await page.goto(url);
  assert.equal(page.url(), `${url}/login`);
  await enterUsername();
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.getByLabel('首次登录码').fill(code);
  await page.getByLabel('设置登录密码').fill(password);
  await page.getByLabel('确认密码').fill('different');
  await page.getByRole('button', { name: '设置密码并登录' }).click();
  await page.getByText('两次输入的密码不一致。').waitFor();
  assert.equal(submissions.length, 0);
  await page.getByLabel('确认密码').fill(password);
  await page.getByLabel('确认密码').press('Enter');
  await page.waitForURL(`${url}/`);
  assert.equal((await page.request.get(`${url}/api/session`)).status(), 204);
  await page.locator('#version-toggle').click();
  const [logout] = await Promise.all([
    page.waitForResponse(`${url}/logout`),
    page.getByRole('button', { name: '退出登录' }).click()
  ]);
  assert.equal(logout.request().method(), 'POST');
  assert.equal(logout.request().headers().origin, url);
  assert.equal(logout.status(), 200);
  await page.waitForURL(`${url}/login`);
  assert.equal((await page.request.get(`${url}/api/session`)).status(), 401);
  await enterUsername();
  assert.equal(await page.locator('#password').getAttribute('autocomplete'), 'current-password');
  await page.locator('#password').fill(password);
  await page.locator('#password').press('Enter');
  await page.waitForURL(`${url}/`);
  assert.equal((await page.request.get(`${url}/api/session`)).status(), 204);
  assert.deepEqual(submissions, [
    { origin: url, data: { username, password: code, newPassword: password } },
    { origin: url, data: { username, password } }
  ]);
  assert.ok(!await page.evaluate((values) => values.some((value) =>
    JSON.stringify([localStorage, sessionStorage]).includes(value)), [username, password, code]));
});

test('versions: direct or partially configured servers cannot offer updates or rollbacks', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const current = { version: 'v1.0.0', revision: 'a'.repeat(40) };
  const latest = { version: 'v1.0.1', revision: 'b'.repeat(40) };
  const data = { current, enabled: true, history: [current], latest, status: 'available' };
  await page.route('**/api/version*', (route) => route.fulfill({ json: data }));
  const logout = page.getByRole('button', { name: '退出登录' });
  for (const flags of [{}, { oneClick: true }, { admin: true, oneClick: false }, { admin: true, oneClick: 'true' }]) {
    Object.assign(data, flags);
    await page.goto(url);
    await page.locator('#version-toggle').click();
    await page.getByText('发现新版本 v1.0.1').waitFor();
    assert.ok(await page.locator('#version-install').isHidden());
    assert.ok(await page.locator('#version-history').isHidden());
    assert.equal(await page.locator('#version-list button').count(), 0);
    assert.equal(await logout.isVisible(), flags.admin === true);
    if (!flags.admin) await page.locator('#version-result').getByText(/管理员入口/).waitFor();
  }
});

test('versions: logout stays available without the updater and reports errors before retry', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context);
  await page.route('**/api/version*', (route) => route.fulfill({ status: 503 }));
  await page.route('**/api/session', (route) => route.fulfill({ status: 204 }));
  await page.route('**/login', (route) => route.fulfill({ body: 'login' }));
  let attempts = 0;
  await page.route('**/logout', (route) => {
    const request = route.request();
    assert.equal(request.method(), 'POST');
    assert.equal(request.headers().origin, url);
    assert.equal(request.headers()['content-type'], 'application/json');
    assert.deepEqual(request.postDataJSON(), {});
    attempts++;
    return route.fulfill({ status: attempts === 1 ? 503 : 200, json: {} });
  });
  await page.goto(url);
  await page.locator('#version-toggle').click();
  await page.getByRole('button', { name: '退出登录' }).click();
  assert.equal(attempts, 1);
  await page.getByRole('button', { name: '退出失败，请重试' }).click();
  await page.waitForURL(`${url}/login`);
  assert.equal(attempts, 2);
});

test('versions: expired admin sessions return to login on focus, check, update or logout', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const current = { version: 'v1.0.0', revision: 'a'.repeat(40) };
  const latest = { version: 'v1.0.1', revision: 'b'.repeat(40) };
  const data = { current, latest, status: 'available', enabled: true, admin: true, oneClick: true };
  let expired = false;
  await page.route('**/login', (route) => route.fulfill({ body: 'login' }));
  await page.route('**/api/version*', (route) => route.fulfill(expired ? { status: 401 } : { json: data }));
  await page.route('**/api/session', (route) => route.fulfill({ status: expired ? 401 : 204 }));
  await page.route('**/logout', (route) => route.fulfill({ status: 401 }));
  for (const action of ['focus', '检查更新', '立即更新', '退出登录']) {
    expired = false;
    await page.goto(url);
    await page.locator('#version-toggle').click();
    await page.getByRole('button', { name: '立即更新' }).waitFor();
    expired = true;
    if (action === 'focus') await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    else await page.getByRole('button', { name: action }).click();
    await page.waitForURL(`${url}/login`);
  }
});

test('versions: one-click update, safe retry, reconnect and confirm rollback without a password', { timeout: 25000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const old = { version: 'v1.0.0', revision: 'a'.repeat(40) };
  const latest = { version: 'sha-bbbbbbb', revision: 'b'.repeat(40), url: 'https://github.com/baoyuy/MarketDataHub/actions/runs/1' };
  const data = { current: old, enabled: true, admin: true, oneClick: true, history: [], latest, status: 'available', operation: null };
  const posts = [];
  let reconnect = false;
  await page.route('**/api/version*', (route) => {
    const request = route.request();
    if (request.method() === 'POST') {
      assert.equal(request.headers().origin, url);
      assert.equal(request.headers()['x-mdh-token'], undefined);
      posts.push([request.postDataJSON(), request.headers()['x-mdh-action']]);
      if (posts.length === 1) return route.fulfill({ status: 503, json: { error: '更新器暂不可用。' } });
      const id = request.postDataJSON().action;
      data.operation = { id, state: 'running', message: '正在切换镜像' };
      reconnect = id === 'update';
      return route.fulfill({ status: 202, json: { operation: data.operation } });
    }
    if (reconnect) {
      reconnect = false;
      return route.abort();
    }
    if (data.operation?.state === 'running') {
      if (data.operation.id === 'update') {
        Object.assign(data, { current: latest, history: [old], status: 'current' });
        Object.assign(data.operation, { state: 'success', message: '已完成更新' });
      } else Object.assign(data.operation, { state: 'restored', message: '回退失败，已自动恢复' });
    }
    return route.fulfill({ json: data });
  });
  await page.goto(url);
  const badge = page.locator('#version-toggle'), install = page.getByRole('button', { name: '立即更新' });
  await badge.locator('.dot').waitFor();
  await page.setViewportSize({ width: 320, height: 640 });
  await badge.click();
  await page.getByText('发现新版本 sha-bbbbbbb').waitFor();
  assert.equal(await page.getByRole('link', { name: '查看发布' }).getAttribute('href'), latest.url);
  assert.equal(await page.locator('#version-panel input').count(), 0);
  const rect = await install.boundingBox();
  assert.ok(rect.x >= 0 && rect.x + rect.width <= 320 && rect.y + rect.height <= 640);
  assert.deepEqual(posts, []);
  await install.click();
  await page.getByText(/更新器暂不可用/).waitFor();
  assert.equal(posts.length, 1);
  // Two synchronous events must not dispatch two requests, including while polling.
  await install.evaluate((button) => { button.click(); button.click(); });
  await page.getByText('正在切换镜像').waitFor();
  assert.equal(posts.length, 2);
  assert.ok(await page.locator('#version-check').isDisabled());
  await badge.click();
  await badge.click();
  assert.ok(await install.isHidden());
  await page.getByText(/等待服务恢复连接/).waitFor();
  await badge.getByText(latest.version).waitFor({ timeout: 10000 });
  await badge.click();
  await page.getByText('已是最新版本').waitFor();
  assert.ok(await page.locator('#version-ok').isVisible());
  await page.getByText('版本回退').click();
  const rollback = page.getByRole('button', { name: '回退到 v1.0.0', exact: true });
  await rollback.click();
  await page.getByText('取消').click();
  assert.equal(posts.length, 2);
  await rollback.click();
  await page.getByText('确认回退').click();
  await page.getByText('回退失败，已自动恢复').waitFor();
  assert.deepEqual(posts, [
    [{ action: 'update', revision: latest.revision }, 'update'],
    [{ action: 'update', revision: latest.revision }, 'update'],
    [{ action: 'rollback', revision: old.revision }, 'rollback']
  ]);
});

test('versions: mixed deployment with old HTML never prompts for credentials or retries a dropped POST', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const old = { version: 'v1.0.0', revision: 'a'.repeat(40) };
  const latest = { version: 'sha-bbbbbbb', revision: 'b'.repeat(40) };
  const data = { current: old, enabled: true, admin: true, oneClick: true, history: [old], latest, status: 'available', operation: null };
  await page.route(`${url}/`, async (route) => {
    const response = await route.fetch();
    const body = (await response.text()).replace('<strong id="version-target">',
      '<label class="field"><input id="version-token" type="password" required></label><strong id="version-target">');
    return route.fulfill({ response, body });
  });
  let attempts = 0;
  await page.route('**/api/version*', (route) => {
    if (route.request().method() === 'POST') {
      attempts += 1;
      data.operation = { id: 'active', state: 'running', message: '正在拉取镜像' };
      return route.abort();
    }
    return route.fulfill({ json: data });
  });
  await page.goto(url);
  await page.locator('#version-toggle').click();
  await page.getByText('版本回退').click();
  await page.getByText('回退到 v1.0.0', { exact: true }).click();
  assert.equal(await page.locator('#version-panel input').count(), 0);
  await page.getByText('取消').click();
  await page.getByText('立即更新').click();
  await page.getByText('正在拉取镜像').waitFor();
  assert.equal(attempts, 1);
  assert.ok(await page.locator('#version-install').isHidden());
});

test('watchlist API: permanent add, validation and removal', { timeout: 15000 }, async (context) => {
  const { api, directory } = await service(context);
  const seedCode = `
import sys
from pathlib import Path
import storage
db = storage.database(Path(sys.argv[1])/'market.sqlite3', initialize=True)
storage.put(db, '', 'perpetuals', 1800000000000, ['BTCUSDT', 'ADAUSDT'])
db.commit()
db.close()
`;
  await execFileAsync('python3', ['-B', '-c', seedCode, directory]);
  let response = await api.post('/api/watchlist', { data: { symbol: 'ADAUSDT' } });
  assert.equal(response.status(), 201);
  let payload = await response.json();
  assert.ok(payload.symbols.some((item) => item.symbol === 'ADAUSDT'));
  response = await api.post('/api/watchlist', { data: { symbol: 'FAKEUSDT' } });
  assert.equal(response.status(), 400);
  response = await api.delete('/api/watchlist/ADAUSDT');
  assert.equal(response.status(), 200);
  payload = await response.json();
  assert.ok(!payload.symbols.some((item) => item.symbol === 'ADAUSDT'));
});
