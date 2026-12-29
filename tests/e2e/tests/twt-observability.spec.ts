// fallow-ignore-file unused-file
// Playwright loads this by glob/config, not by import — unreachable in fallow's graph by design.
import { expect, test } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import { existsSync, renameSync } from 'node:fs';
import { request as httpRequest } from 'node:http';
import { twtSocket } from '../global-setup.js';

// The suite runs the real TwT gateway on a Unix socket against one stub
// provider (fixtures/twt_gateway.py). These tests run in order and
// share its ledger: four paid completions, then two refusals.

interface GatewayReply {
  status: number;
  headers: Record<string, string | string[] | undefined>;
  body: any;
}

function gateway(method: string, path: string, body?: unknown, headers: Record<string, string> = {}): Promise<GatewayReply> {
  return new Promise((resolve, reject) => {
    const req = httpRequest(
      { socketPath: twtSocket, method, path, headers: { 'Content-Type': 'application/json', ...headers } },
      (res) => {
        let text = '';
        res.on('data', (chunk) => { text += chunk; });
        res.on('end', () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body: JSON.parse(text) }));
      },
    );
    req.on('error', reject);
    req.end(body === undefined ? undefined : JSON.stringify(body));
  });
}

function complete(model: string, headers: Record<string, string> = {}): Promise<GatewayReply> {
  const body = { model, max_tokens: 64, messages: [{ role: 'user', content: 'hi' }] };
  return gateway('POST', '/v1/chat/completions', body, headers);
}

const ROUTES = ['route:coding', 'route:strong', 'route:fast', 'route:default'];
const COST_USD = 0.002;

test.describe.configure({ mode: 'serial' });

test('Now preserves settled spend below eight decimal places', async ({ page }) => {
  await page.route('**/api/system/twt/observability', (route) => route.fulfill({
    json: {
      spend_by_provider: [{ provider: 'nebius', settled_cost_usd: 0.000000001, unsettled_attempts: 1 }],
      routes: { 'route:coding': null, 'route:strong': null, 'route:fast': null, 'route:default': null },
      rejections: [],
    },
  }));
  await page.goto('/');
  await page.getByTestId('now-system').locator('summary').first().click();
  await expect(page.getByTestId('now-twt').getByText('nebius: $0.000000001 · 1 unsettled', { exact: true })).toBeVisible();
});

test('the gateway lists its catalog and Buttons picks the route from it', async ({ request }) => {
  const models = await gateway('GET', '/v1/models');
  expect(models.status).toBe(200);
  expect(models.body.data.map((m: { id: string }) => m.id)).toEqual(['stub/chat']);

  const hint = await (await request.get('/api/chat/route-hint?prefer=cloud')).json();
  expect(hint).toMatchObject({ ok: true, provider: 'twt', model: 'default', dynamic: true });
});

test('each route bills through the gateway and leaves a receipt', async () => {
  const traces: string[] = [];
  for (const route of ROUTES) {
    const trace = randomUUID();
    traces.push(trace);
    const reply = await complete(route, { 'X-Trace-Id': trace });
    expect(reply.status, route).toBe(200);
    expect(reply.headers['x-provider-used']).toBe('stub');
    expect(Number(reply.headers['x-cost-usd'])).toBe(COST_USD);
    expect(reply.headers['x-trace-id']).toBe(trace);
  }
  const { status, body } = await gateway('POST', '/v1/receipts', { trace_ids: traces });
  expect(status).toBe(200);
  expect(body.receipts.map((r: { trace_id: string }) => r.trace_id)).toEqual(traces);
  for (const receipt of body.receipts) {
    expect(receipt).toMatchObject({ provider: 'stub', model: 'chat', http_status: 200, cost_usd: COST_USD, upstream_attempts: 1 });
  }
});

test('the gateway refuses a request over its cost ceiling or the day cap, unbilled', async () => {
  const overCeiling = await complete('route:fast', { 'X-Max-Cost-Usd': '0' });
  expect(overCeiling.status).toBe(503);
  expect(overCeiling.body.error.message).toContain('request cost ceiling');

  const overDayCap = await complete('route:strong');
  expect(overDayCap.status).toBe(402);
  expect(overDayCap.body.error.type).toBe('daily_cap_reached');

  for (const refused of [overCeiling, overDayCap]) {
    expect(refused.headers['x-provider-used']).toBe('none');
    const trace = String(refused.headers['x-trace-id']);
    const { body } = await gateway('POST', '/v1/receipts', { trace_ids: [trace] });
    expect(body.receipts[0]).toMatchObject({ upstream_attempts: 0, http_status: refused.status });
  }
});

test('Now reports the live TwT ledger', async ({ page }) => {
  const response = page.waitForResponse((r) => r.url().endsWith('/api/system/twt/observability'));
  await page.goto('/');
  await page.getByTestId('now-system').locator('summary').first().click();
  const section = page.getByTestId('now-twt');
  const result = await response;
  const report = await result.json();

  expect(result.status()).toBe(200);
  expect(new Date(report.since).toISOString()).toMatch(/T00:00:00\.000Z$/);
  expect(report.spend_by_provider).toEqual([{ provider: 'stub', settled_cost_usd: expect.closeTo(ROUTES.length * COST_USD, 9), unsettled_attempts: 0 }]);
  for (const row of report.spend_by_provider) {
    const item = section.getByRole('listitem').filter({ hasText: `${row.provider}: $` });
    await expect(item).toBeVisible();
    const displayed = (await item.innerText()).match(/: \$(\d+(?:\.\d+)?)(?: ·|$)/)?.[1];
    expect(displayed).toBeDefined();
    expect(Number(displayed)).toBe(row.settled_cost_usd);
  }
  expect(Object.keys(report.routes).sort()).toEqual([...ROUTES].sort());
  for (const route of ROUTES) {
    const outcome = report.routes[route];
    expect(outcome.trace_id).toBeTruthy();
    await expect(section.getByRole('listitem').filter({ hasText: `${route}: HTTP ${outcome.http_status} · ${outcome.model ?? 'no model'} · ${outcome.trace_id}` })).toBeVisible();
  }
  expect(report.rejections.map((r: { http_status: number }) => r.http_status).sort()).toEqual([402, 503]);
  for (const receipt of report.rejections) {
    await expect(section.getByRole('listitem').filter({ hasText: `${receipt.route} · HTTP ${receipt.http_status}: ${receipt.reason} · ${receipt.trace_id}` })).toBeVisible();
  }
});

test('Now says so when the gateway socket is gone', async ({ page, request }) => {
  const away = `${twtSocket}.away`;
  renameSync(twtSocket, away);
  try {
    expect(existsSync(twtSocket)).toBe(false);
    const response = page.waitForResponse((r) => r.url().endsWith('/api/system/twt/observability'));
    await page.goto('/');
    await page.getByTestId('now-system').locator('summary').first().click();
    const section = page.getByTestId('now-twt');
    const result = await response;
    expect(result.status()).toBe(503);
    expect((await result.json()).detail).toContain('TwT observability unavailable:');
    await expect(section.getByRole('alert')).toHaveText('TwT observability unavailable.');
    await expect(section.getByText('Today’s settled spend (UTC)')).toHaveCount(0);
  } finally {
    renameSync(away, twtSocket);
  }
  // Nothing was sent while the socket was away, and the gateway is back.
  expect((await request.get('/api/system/twt/observability')).status()).toBe(200);
});
