// fallow-ignore-file unused-file
// Playwright loads this by glob/config, not by import — unreachable in fallow's graph by design.
import { expect, test } from '@playwright/test';

test('serves health from the isolated console backend', async ({ request }) => {
  const result = await request.get('/health');
  expect(result.status()).toBe(200);
  expect(await result.json()).toMatchObject({ ok: true });
});

test('Now names the repos it could not check instead of looking clear', async ({ page }) => {
  await page.clock.install();
  let reads = 0;
  await page.route(/\/api\/inbox\?repo=all$/, (route) => {
    reads += 1;
    return route.fulfill({
      json: {
        repo: 'all',
        updated_at: Date.now() / 1000,
        attention: [],
        merge_ready: { count: 0, top: [] },
        runs: { active: null, recent: [] },
        prs: [],
        issues: [],
        unchecked: Array.from({ length: 22 }, (_, i) => `repo${String(i + 1).padStart(2, '0')}`),
        older: [{ repo: 'repo23', read_at: Date.now() / 1000 - 600 }],
      },
    });
  });
  await page.goto('/');
  await expect(page.getByTestId('now-unchecked')).toContainText("Couldn't check repo01, repo02, repo03, repo04 and 18 more");
  await expect(page.getByTestId('now-older')).toContainText('repo23 (10m ago)');
  await expect(page.getByTestId('now-empty-partial')).toContainText('22 are missing');
  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 844 });
    await expect(page.getByRole('heading', { name: /Do next/ })).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(1);
  }
  await expect(page.getByText('Nothing queued right now')).toHaveCount(0);
  // It asks again soon, though nothing needs the operator.
  const before = reads;
  await page.clock.runFor(16_000);
  await expect.poll(() => reads).toBeGreaterThan(before);
});

test.describe('home', () => {
  test('opens on Now with every repo and the green unreviewed PR ready to merge', async ({ page }) => {
    await page.goto('/');
    await expect(page.getByTestId('nav-now')).toHaveAttribute('aria-pressed', 'true');
    await expect(page.getByTestId('now-pr-remote-server-101')).toContainText('Ready to merge');
    await expect(page.getByTestId('now-to-fix')).toContainText('remote-server');
    await page.getByTestId('now-pr-remote-server-101').getByRole('button', { name: 'Open in Review' }).click();
    await expect(page.getByTestId('triage-drawer').getByTestId('review-view')).toBeVisible();
  });

  for (const { width, height } of [{ width: 390, height: 844 }, { width: 1280, height: 800 }]) {
    test(`Now fits at ${width}px`, async ({ browser }, testInfo) => {
      const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 2, isMobile: width < 700, hasTouch: width < 700 });
      const shot = (name: string, fullPage = true) =>
        page.screenshot({ path: testInfo.outputPath(`${name}-${width}.png`), fullPage });
      await page.goto('/?mock=1');
      await expect(page.getByTestId('now-ready-issues').getByRole('listitem')).toHaveCount(2);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(1);
      // The first thing to do shows without scrolling, on either screen.
      const firstRow = (await page.getByTestId('now-list').getByRole('listitem').first().boundingBox())!;
      expect(firstRow.y).toBeLessThan(height / 3);
      await shot('now-first-screen', false);
      await shot('now');
      await page.getByTestId('now-issue-repos').locator('summary').first().click();
      await shot('now-repo-open');
      await page.getByTestId('now-issue-tech-dancer-31').getByRole('button', { name: 'Fix with agent' }).click();
      await expect(page.locator('#now-prompt')).toHaveValue(/In tech-dancer, fix issue #31/);
      await shot('now-fix-with-agent', false);
      await page.close();
    });
  }

  test('Chat shows the status strip above the composer', async ({ page }) => {
    await page.goto('/');
    await page.getByTestId('nav-chat').click();
    await expect(page.getByTestId('chat-view')).toBeVisible();
    await expect(page.getByTestId('nav-chat')).toHaveAttribute('aria-pressed', 'true');
    await expect(page.getByTestId('status-strip')).toBeVisible();
    // Strip sits above the composer in the chat column.
    const stripY = (await page.getByTestId('status-strip').boundingBox())!.y;
    const composerY = (await page.getByTestId('chat-prompt').boundingBox())!.y;
    expect(stripY).toBeLessThan(composerY);
  });

  test('strip tap opens Review; the top bar reaches Briefing without a drawer switcher', async ({ page }) => {
    const briefing = page.waitForResponse(
      (response) => response.url().endsWith('/api/briefing?repo=remote-server'),
    );
    await page.goto('/');
    await page.getByTestId('nav-chat').click();
    await page.getByTestId('status-strip').click();
    const drawer = page.getByTestId('triage-drawer');
    await expect(drawer).toBeVisible();
    await expect(drawer.getByTestId('review-view')).toBeVisible();
    await expect(drawer.locator('[data-testid^="triage-section-"]')).toHaveCount(0);
    await drawer.getByTestId('triage-close').click();
    await page.getByTestId('nav-briefing').click();
    await expect(page.getByTestId('triage-drawer').getByTestId('briefing-view')).toBeVisible();
    const response = await briefing;
    expect(response.status()).toBe(200);
    const snapshot = await response.json();
    expect(snapshot.fixture).not.toBe(true);
    const numbers = snapshot.prs.map((pr: { number: number }) => pr.number).sort();
    expect(numbers).toContain(103);
    expect(snapshot.overlaps).toEqual(numbers.length < 2 ? [] : numbers.map((number: number) => ({
      number,
      with: numbers.filter((peer: number) => peer !== number),
      files: ['tests/e2e/seed.txt'],
    })));
    expect(snapshot.conf_err).toBe('');
  });

  test('the top bar opens every triage destination directly', async ({ page }) => {
    await page.goto('/');
    await page.getByTestId('nav-chat').click();
    const views = page.getByRole('navigation', { name: 'Views' });
    await expect(views.getByTestId('nav-chat')).toBeVisible();
    await expect(views.getByTestId('nav-now')).toBeVisible();
    for (const section of ['review', 'jobs', 'briefing']) {
      await views.getByTestId(`nav-${section}`).click();
      await expect(page.getByTestId('triage-drawer').getByTestId(`${section}-view`)).toBeVisible();
      await expect(page.getByTestId('now-view')).toHaveCount(0);
      // Chat stays mounted under the modal drawer.
      await expect(page.getByTestId('chat-view')).toHaveCount(1);
      await expect(views.locator('[aria-current="page"]')).toHaveCount(1);
      await expect(views.getByTestId(`nav-${section}`)).toHaveAttribute('aria-current', 'page');
      await page.getByTestId('triage-close').click();
      await expect(page.getByTestId('triage-drawer')).toHaveCount(0);
      await expect(page.getByTestId('chat-view')).toBeVisible();
      await expect(page.getByTestId('now-view')).toHaveCount(0);
      await expect(views.getByTestId('nav-chat')).toHaveAttribute('aria-current', 'page');
    }
  });
});

test('an open tab offers a reload once the server has a new build', async ({ page }) => {
  await page.clock.install();
  await page.goto('/');
  await expect(page.getByTestId('nav-now')).toBeVisible();
  await page.clock.runFor(61_000);
  await expect(page.getByTestId('new-build')).toHaveCount(0);

  await page.route((url) => url.pathname === '/', async (route) => {
    const response = await route.fetch();
    const html = (await response.text()).replace(/index-[\w-]+\.js/, 'index-newbuild.js');
    await route.fulfill({ response, body: html });
  });
  await page.clock.runFor(61_000);
  await expect(page.getByTestId('new-build')).toContainText('A newer version of Buttons is ready');
  await expect(page.getByTestId('new-build').getByRole('button', { name: 'Reload' })).toBeVisible();
});
