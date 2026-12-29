// fallow-ignore-file unused-file
// Playwright loads this by glob/config, not by import — unreachable in fallow's graph by design.
import { expect, test } from '@playwright/test';

// Issue #2043: one authoritative spend figure. The runs header must
// not show a small listed-runs sum beside a contradictory lifetime
// budget figure, and an unverifiable-spend block must say so.
const run = {
  id: 'run-1',
  script: 'deep_chat.py',
  model: 'm',
  provider: null,
  thread: 't',
  repo: null,
  started_ts: 0,
  duration_s: 1,
  ok: true,
  tools: [],
  tokens: 0,
  preview: 'hello',
  prompt_first_line: '',
  has_prompt: true,
  cost_usd: 0.1157,
  metered: true,
};

test('budget figures agree and name the unverifiable block', async ({ page }, testInfo) => {
  await page.route(/\/api\/agents\/runs\?/, (route) => route.fulfill({ json: { runs: [run] } }));
  await page.route(/\/api\/agents\/budget$/, (route) =>
    route.fulfill({
      json: {
        cap_usd: 2,
        spent_usd: 29.88,
        remaining_usd: 0,
        blocked: true,
        blocked_reason: 'unverifiable',
        unknown: 3,
      },
    }),
  );
  await page.goto('/');
  await page.getByTestId('nav-chat').click();
  await page.getByTestId('chat-past-runs').locator('summary').click();
  const total = page.getByTestId('chat-runs-metered-total');
  await expect(total).toContainText('Metered spend $29.88 (all runs)');
  await expect(total).not.toContainText('$0.1157');
  const budget = page.getByTestId('chat-runs-budget');
  await expect(budget).toContainText('Metered spend unverifiable');
  await expect(budget).toContainText('3 runs without a rate');
  await expect(budget).not.toContainText('cap hit');
  await page.getByTestId('chat-runs').screenshot({ path: testInfo.outputPath('budget.png') });
});
