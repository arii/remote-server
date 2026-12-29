// fallow-ignore-file unused-file
// Playwright loads this by glob/config, not by import — unreachable in fallow's graph by design.
import { expect, test } from '@playwright/test';

// Issue #2042: Send must be gated on the per-backend preflight, and a
// failed turn must surface an error, keep the draft, and leave no
// empty assistant bubble.
const hintOk = {
  ok: true,
  provider: 'twt',
  model: 'test-model',
  metered: false,
  rate_in_per_1m: null,
  rate_out_per_1m: null,
  error: '',
};

test('Send is disabled with a plain reason when the backend preflight fails', async ({ page }) => {
  await page.route(/\/api\/chat\/route-hint\?/, (route) =>
    route.fulfill({
      json: { ...hintOk, ok: false, error: 'Ollama unreachable at http://localhost:11434' },
    }),
  );
  await page.goto('/');
  await page.getByTestId('nav-chat').click();
  await page.getByTestId('chat-backend-local').click();
  await page.getByTestId('chat-prompt').fill('hello local');
  await expect(page.getByTestId('chat-send')).toBeDisabled();
  await expect(page.getByTestId('chat-send-reason')).toContainText('Send unavailable');
  await expect(page.getByTestId('chat-send-reason')).toContainText('Ollama unreachable');
});

test('a failed turn shows an error, restores the draft, and leaves no empty bubble', async ({ page }) => {
  await page.route(/\/api\/chat\/route-hint\?/, (route) => route.fulfill({ json: hintOk }));
  await page.route(/\/api\/chat\/stream$/, (route) =>
    route.fulfill({ status: 404, json: { detail: 'agent runtime not installed' } }),
  );
  await page.goto('/');
  await page.getByTestId('nav-chat').click();
  await page.getByTestId('chat-prompt').fill('draft that must survive');
  await page.getByTestId('chat-send').click();
  await expect(page.getByTestId('chat-error')).toBeVisible();
  await expect(page.getByTestId('chat-prompt')).toHaveValue('draft that must survive');
  const bubbles = page.locator('[data-testid^="chat-msg-assistant-"]');
  await expect(bubbles).toHaveCount(0);
});

// Issue #2020: before the TwT gateway picks a model, the hint must not
// name a model or call the turn metered.
test('the pre-send hint quotes no model or cost for a gateway-picked route', async ({ page }) => {
  await page.route(/\/api\/chat\/route-hint\?/, (route) =>
    route.fulfill({ json: { ...hintOk, model: 'default', dynamic: true } }),
  );
  await page.goto('/');
  await page.getByTestId('nav-chat').click();
  const hint = page.getByTestId('chat-route-hint');
  await expect(hint).toHaveText('Next reply via TwT · model picked at send');
  await expect(hint).not.toContainText('metered');
  await expect(hint).not.toContainText('twt:default');
});
