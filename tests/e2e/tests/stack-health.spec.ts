// fallow-ignore-file unused-file
// Playwright loads this by glob/config, not by import.
import { expect, test } from '@playwright/test';

for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
  test(`Now reports S5 stack health at ${viewport.width}px`, async ({ page }, info) => {
    const live = Boolean(process.env.E2E_STACK_HEALTH_WORKTREE);
    const outage = process.env.E2E_STACK_HEALTH_OUTAGE === '1';
    await page.setViewportSize(viewport);
    const response = page.waitForResponse((r) => r.url().endsWith('/api/system/stack-health'));
    await page.goto('/');
    await page.getByTestId('now-system').locator('summary').first().click();
    const result = await response;
    const report = await result.json();
    const section = page.getByTestId('now-stack-health');

    expect(result.status()).toBe(live && !outage ? 200 : 503);
    if (!live) {
      expect(report.detail).toBe('S5 terminal did not return a stack health report.');
      await expect(section.getByRole('alert')).toHaveText('S5 stack health is unavailable.');
      await expect(section.getByText('PENDING', { exact: false })).toHaveCount(0);
      return;
    }
    const { PENDING, FAILED } = report.checks.form_responses_1;
    expect(PENDING).toBeGreaterThanOrEqual(0);
    expect(FAILED).toBeGreaterThanOrEqual(0);
    await expect(section.getByText(`Agent Ledger: PENDING ${PENDING} · FAILED ${FAILED}`, { exact: false })).toBeVisible();
    await expect(section.getByText('Docs OAuth: OK', { exact: false })).toBeVisible();
    await expect(section.getByText('MCP Parity: OK', { exact: false })).toBeVisible();
    if (outage) {
      expect(report.checks.twt_models.status).toBe('error');
      expect(report.checks.twt_receipts.status).toBe('error');
      await expect(section.getByRole('alert')).toContainText('twt receipts');
      await expect(section.getByText('TwT: Failed', { exact: false })).toBeVisible();
    } else {
      await expect(section.getByText('TwT: OK', { exact: false })).toBeVisible();
      await expect(section.getByRole('alert')).toHaveCount(0);
    }
    await section.screenshot({ path: info.outputPath('stack-health.png') });
  });
}
