import { defineConfig } from '@playwright/test';
import { join } from 'node:path';
import { backendUrl, backendPort, e2eRoot, repoRoot, stateDir, twtDayCapUsd, twtPort, twtSocket } from './global-setup.js';

// Console E2E smoke suite (issue #854): one worker, serial specs.
// The stub gh backend is stateful (approve/merge mutate it), so
// parallel workers would race each other's PR rows. Four fast
// specs in one worker stay quicker than a parallel suite with
// per-worker backends — and match the smoke-suite budget.
const webEnv: Record<string, string> = {
  ...process.env as Record<string, string>,
  PATH: `${join(e2eRoot, 'fixtures', 'bin')}:${process.env.PATH ?? ''}`,
  // Stub + harness state.
  E2E_STATE_FILE: join(stateDir, 'gh-state.json'),
  E2E_GH_LOG: join(stateDir, 'gh.log'),
  E2E_DOCKER_LOG: join(stateDir, 'docker.log'),
  // Entry-point path for the backend child (no in-code sys.path hacks):
  PYTHONPATH: `${repoRoot}${process.env.PYTHONPATH ? `:${process.env.PYTHONPATH}` : ''}`,
  // Point every backend store/path seam at the checkout + tmp state.
  BUTTONS_STACK: repoRoot,
  BACKEND_STACK_DIR: repoRoot,
  BUTTONS_REPOS_DIR: join(stateDir, 'repos'),
  BUTTONS_COMPOSE_FILE: join(repoRoot, 'docker-compose.yml'),
  BUTTONS_ENV_FILE: join(stateDir, 'e2e.env'),
  BUTTONS_LEDGER_PATH: join(stateDir, 'ledger.jsonl'),
  BUTTONS_SNOOZE_PATH: join(stateDir, 'attention_snooze.json'),
  BUTTONS_DEFERRED_PATH: join(stateDir, 'deferred.json'),
  BUTTONS_JOBS_RUNS_PATH: join(stateDir, 'jobs_runs.json'),
  BUTTONS_JOBS_SCHEDULE_PATH: join(stateDir, 'jobs_schedules.json'),
  BUTTONS_DIGEST_SCHEDULE_PATH: join(stateDir, 'digest_schedule.json'),
  BUTTONS_NOTIFIER_STATE_PATH: join(stateDir, 'notifier_state.json'),
  BUTTONS_CONTAINER_RESTARTS_PATH: join(stateDir, 'container_restarts.json'),
  AGENT_CONTROL_STATE_FILE: join(stateDir, 'agent_control_state.json'),
  DEEP_AGENT_STATE_DIR: join(stateDir, 'runs'),
  // The real gateway over its Unix socket, as on S5 (#2016).
  TWT_UDS: twtSocket,
  TWT_BASE_URL: 'http://twt/v1',
  NTFY_TOPIC: '',
  NOTIFICATION_WEBHOOK_URL: '',
};

export default defineConfig({
  testDir: './tests',
  fullyParallel: false,
  workers: 1,
  // No retries, anywhere: a flake must redden the run, not hide
  // behind a second attempt (DoD: 3 consecutive green runs).
  retries: 0,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: process.env.CI ? [['github'], ['html', { open: 'never' }]] : 'list',
  use: { baseURL: backendUrl, trace: 'retain-on-failure' },
  webServer: [
    {
      // Startup workers can read fixtures before Playwright's globalSetup runs.
      command: `node tests/e2e/global-setup.ts && exec python3 -m uvicorn backend.server:app --host 127.0.0.1 --port ${backendPort}`,
      cwd: repoRoot,
      env: webEnv,
      url: `${backendUrl}/health`,
      timeout: 120_000,
      reuseExistingServer: false,
    },
    {
      command: `exec python3 tests/e2e/fixtures/twt_gateway.py --uds ${twtSocket} --db ${join(stateDir, 'twt.sqlite3')} --port ${twtPort}`,
      cwd: repoRoot,
      env: { ...(process.env as Record<string, string>), TWT_DAILY_BUDGET_USD: twtDayCapUsd },
      url: `http://127.0.0.1:${twtPort}/v1/models`,
      timeout: 60_000,
      reuseExistingServer: false,
    },
  ],
  projects: [{ name: 'chromium', use: { browserName: 'chromium' } }],
});
