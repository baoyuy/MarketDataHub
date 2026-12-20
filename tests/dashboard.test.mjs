import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { promisify } from 'node:util';
import test from 'node:test';
import { chromium } from 'playwright-core';

const execFileAsync = promisify(execFile);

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

async function dashboard(context) {
  const directory = await mkdtemp(join(tmpdir(), 'mdh-dashboard-'));
  const server = spawn('python3', ['-Bu', 'web.py', '--data', directory, '--port', '0'], {
    stdio: ['ignore', 'pipe', 'inherit'], env: { ...process.env, MDH_REVISION: '' }
  });
  let browser;
  context.after(async () => {
    await browser?.close();
    if (server.exitCode == null) {
      const exited = once(server, 'exit');
      server.kill();
      await exited;
    }
    await rm(directory, { recursive: true, force: true });
  });
  const lines = createInterface({ input: server.stdout });
  const [startup] = await Promise.race([once(lines, 'line'), once(server, 'exit').then(() => { throw new Error('Web server failed to start'); })]);
  const url = startup.match(/http:\/\/127\.0\.0\.1:\d+/)[0];
  browser = await chromium.launch({ channel: 'chrome', headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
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
  const data = await (await fetch(`${url}/api/version`)).json();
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

test('versions: confirm update, reconnect after restart and authorize rollback', { timeout: 25000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const old = { version: 'v1.0.0', revision: 'a'.repeat(40) };
  const latest = { version: 'sha-bbbbbbb', revision: 'b'.repeat(40), url: 'https://github.com/baoyuy/MarketDataHub/actions/runs/1' };
  const data = { current: old, enabled: true, history: [], latest, status: 'available', operation: null };
  const token = 'x'.repeat(43), posts = [];
  let reconnect = false;
  await page.route('**/api/version*', (route) => {
    const request = route.request();
    if (request.method() === 'POST') {
      assert.equal(request.headers().origin, url);
      posts.push([request.postDataJSON(), request.headers()['x-mdh-token']]);
      if (posts.length === 1) return route.fulfill({ status: 403, json: { error: '更新口令无效。' } });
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
  const badge = page.locator('#version-toggle'), input = page.getByLabel('更新口令');
  await badge.locator('.dot').waitFor();
  await page.setViewportSize({ width: 320, height: 640 });
  await badge.click();
  await page.getByText('发现新版本 sha-bbbbbbb').waitFor();
  assert.equal(await page.getByRole('link', { name: '查看发布' }).getAttribute('href'), latest.url);
  await page.getByText('立即更新').click();
  await input.fill(token);
  const rect = await page.locator('#version-submit').boundingBox();
  assert.ok(rect.x >= 0 && rect.x + rect.width <= 320 && rect.y + rect.height <= 640);
  await page.getByText('取消').click();
  assert.equal(await input.inputValue(), '');
  assert.deepEqual(posts, []);
  for (const attempt of ['wrong', token]) {
    await page.getByText('立即更新').click();
    await input.fill(attempt);
    await page.getByText('确认更新').click();
    if (attempt !== token) await page.getByText(/更新口令无效/).waitFor();
    assert.equal(await input.inputValue(), '');
  }
  await page.getByText('正在切换镜像').waitFor();
  await page.getByText(/等待服务恢复连接/).waitFor();
  await badge.getByText(latest.version).waitFor({ timeout: 10000 });
  await badge.click();
  await page.getByText('已是最新版本').waitFor();
  assert.ok(await page.locator('#version-ok').isVisible());
  await page.getByText('版本回退').click();
  await page.getByText('回退到 v1.0.0', { exact: true }).click();
  await input.fill(token);
  await page.getByText('确认回退').click();
  await page.getByText('回退失败，已自动恢复').waitFor();
  assert.deepEqual(posts, [
    [{ action: 'update', revision: latest.revision }, 'wrong'],
    [{ action: 'update', revision: latest.revision }, token],
    [{ action: 'rollback', revision: old.revision }, token]
  ]);
  assert.ok(!await page.evaluate((secret) => JSON.stringify([localStorage, sessionStorage]).includes(secret), token));
});

test('watchlist API: permanent add, validation and removal', { timeout: 15000 }, async (context) => {
  const directory = await mkdtemp(join(tmpdir(), 'mdh-watchlist-'));
  const seedCode = `
import sys
from pathlib import Path
import storage
db = storage.database(Path(sys.argv[1])/'market.sqlite3', initialize=True)
storage.put(db, '', 'perpetuals', 1800000000000, ['BTCUSDT', 'ADAUSDT'])
db.commit()
db.close()
`;
  await execFileAsync('python3', ['-c', seedCode, directory]);
  const server = spawn('python3', ['-Bu', 'web.py', '--data', directory, '--port', '0'], { stdio: ['ignore', 'pipe', 'inherit'] });
  context.after(async () => {
    if (server.exitCode == null) {
      const exited = once(server, 'exit');
      server.kill();
      await exited;
    }
    await rm(directory, { recursive: true, force: true });
  });
  const lines = createInterface({ input: server.stdout });
  const [startup] = await once(lines, 'line');
  const url = startup.match(/http:\/\/127\.0\.0\.1:\d+/)[0];
  let response = await fetch(`${url}/api/watchlist`, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ symbol: 'ADAUSDT' }) });
  assert.equal(response.status, 201);
  let payload = await response.json();
  assert.ok(payload.symbols.some((item) => item.symbol === 'ADAUSDT'));
  response = await fetch(`${url}/api/watchlist`, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ symbol: 'FAKEUSDT' }) });
  assert.equal(response.status, 400);
  response = await fetch(`${url}/api/watchlist/ADAUSDT`, { method: 'DELETE' });
  assert.equal(response.status, 200);
  payload = await response.json();
  assert.ok(!payload.symbols.some((item) => item.symbol === 'ADAUSDT'));
});
