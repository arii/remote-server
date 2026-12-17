// fallow-ignore-file unused-file
// Playwright loads this by glob/config, not by import — unreachable in fallow's graph by design.
import { expect, test } from '@playwright/test';

// Issue #2044: badge, header and drawer counts share one source.
// Seeded states mirror the frozen dispatch snapshot after the
// backend reader maps queued work to retired history.
const items = [
  { repo: 'tech-dancer', issue: 4835, state: 'retired', added_at: 1795670364, detail: '', title: 'Extract clone families', artifact_url: '' },
  { repo: 'portfolio', issue: 380, state: 'failed', added_at: 1793832428, detail: 'repair worker failed (exit 2)', title: '', artifact_url: '' },
  { repo: 'remote-server', issue: 900, state: 'done', added_at: 1793832428, detail: '', title: '', artifact_url: '' },
];

test('queue badge, header and rows agree; retired rows explain themselves', async ({ page }, testInfo) => {
  await page.route(/\/api\/dispatch\/queue$/, (route) => route.fulfill({ json: { items } }));
  await page.goto('/');
  // Badge hides at zero active, exactly as the header reports.
  await expect(page.getByTestId('nav-badge-queue')).toHaveCount(0);
  await page.getByTestId('nav-queue').click();
  await expect(page.getByTestId('queue-view')).toContainText('0 queued or running · 3 in history');
  const retired = page.getByTestId('queue-tech-dancer-4835');
  await expect(retired).toContainText('retired · dispatch retired, no cancel or retry');
  await expect(retired).toContainText('added');
  await expect(page.getByTestId('queue-portfolio-380')).toContainText('failed · repair worker failed (exit 2)');
  await page.getByTestId('queue-view').screenshot({ path: testInfo.outputPath('queue.png') });
});
