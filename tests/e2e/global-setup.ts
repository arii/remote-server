// fallow-ignore-file unused-file
// The Playwright webServer command invokes this file before starting the backend.
import { existsSync, mkdirSync, copyFileSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
export const e2eRoot = here;
export const repoRoot = join(here, '..', '..');
export const stateDir = join(here, '.state');
export const backendPort = 8931;
export const backendUrl = `http://127.0.0.1:${backendPort}`;
// The real TwT gateway (fixtures/twt_gateway.py): Buttons reaches it
// on the socket, the runner waits on the loopback port.
export const twtPort = 8932;
export const twtSocket = join(stateDir, 'twt', 'gateway.sock');
// Four stub completions at $0.002 fit this day cap. A fifth does not.
export const twtDayCapUsd = '0.009';

function seedState(): void {
  const dist = join(repoRoot, 'frontend', 'dist', 'index.html');
  if (!existsSync(dist)) {
    throw new Error(
      'frontend/dist is missing — build the SPA first so the backend serves it like prod:\n' +
        '  pnpm --filter frontend build   (from the repo root, or just run tests/e2e/run.sh)',
    );
  }
  mkdirSync(join(stateDir, 'repos'), { recursive: true });
  copyFileSync(join(here, 'fixtures', 'state', 'seed.json'), join(stateDir, 'gh-state.json'));
  writeFileSync(join(stateDir, 'jobs_schedules.json'), '{}\n');
  writeFileSync(join(stateDir, 'e2e.env'), '# E2E harness compose env (stub docker ignores it).\n');
}

if (import.meta.main) seedState();
