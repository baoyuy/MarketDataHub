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

test('dashboard: empty start, historical quotes, chart controls, navigation and small screens', { timeout: 30000 }, async (context) => {
  const directory = await mkdtemp(join(tmpdir(), 'mdh-dashboard-'));
  const server = spawn('python3', ['-Bu', 'web.py', '--data', directory, '--port', '0'], { stdio: ['ignore', 'pipe', 'inherit'] });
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
