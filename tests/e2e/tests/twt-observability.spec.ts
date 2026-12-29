// fallow-ignore-file unused-file
// Playwright loads this by glob/config, not by import — unreachable in fallow's graph by design.
import { expect, test } from '@playwright/test';
import { existsSync } from 'node:fs';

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

test('Now reports the live TwT ledger or an explicit outage', async ({ page }) => {
  const socket = process.env.TWT_UDS;
  test.skip(!socket, 'Set TWT_UDS to the isolated TwT canary socket or an absent socket to test an outage');
  const gatewayAvailable = existsSync(socket!);

  const response = page.waitForResponse((r) => r.url().endsWith('/api/system/twt/observability'));
  await page.goto('/');
  await page.getByTestId('now-system').locator('summary').first().click();
  const section = page.getByTestId('now-twt');
  const result = await response;
  const report = await result.json();

  if (!gatewayAvailable) {
    expect(result.status()).toBe(503);
    expect(report.detail).toContain('TwT observability unavailable:');
    await expect(section.getByRole('alert')).toHaveText('TwT observability unavailable.');
    await expect(section.getByText('Today’s settled spend (UTC)')).toHaveCount(0);
    return;
  }

  expect(result.status()).toBe(200);
  expect(new Date(report.since).toISOString()).toMatch(/T00:00:00\.000Z$/);
  expect(report.spend_by_provider.some((row: { settled_cost_usd: number }) => row.settled_cost_usd > 0)).toBe(true);
  for (const row of report.spend_by_provider) {
    const item = section.getByRole('listitem').filter({ hasText: `${row.provider}: $` });
    await expect(item).toBeVisible();
    const displayed = (await item.innerText()).match(/: \$(\d+(?:\.\d+)?)(?: ·|$)/)?.[1];
    expect(displayed).toBeDefined();
    expect(Number(displayed)).toBe(row.settled_cost_usd);
  }
  const routes = ['route:coding', 'route:strong', 'route:fast', 'route:default'];
  expect(Object.keys(report.routes).sort()).toEqual([...routes].sort());
  for (const route of routes) {
    const outcome = report.routes[route];
    expect(outcome.trace_id).toBeTruthy();
    await expect(section.getByRole('listitem').filter({ hasText: `${route}: HTTP ${outcome.http_status} · ${outcome.model ?? 'no model'} · ${outcome.trace_id}` })).toBeVisible();
  }
  expect(report.rejections.length).toBeGreaterThan(0);
  for (const receipt of report.rejections) {
    await expect(section.getByRole('listitem').filter({ hasText: `${receipt.route} · HTTP ${receipt.http_status}: ${receipt.reason} · ${receipt.trace_id}` })).toBeVisible();
  }
});
