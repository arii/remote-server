import type { InboxFeed } from '../apiClient';
import { loadAttention, loadAttentionEmpty } from './attention';
import { loadJobs } from '../views/mockViews';

function runsFromJobs(): InboxFeed['runs'] {
  const jobs = loadJobs().jobs;
  const active = jobs.find((j) => !j.done);
  const recent = jobs
    .filter((j) => j.done)
    .slice(0, 5)
    .map((j) => ({
      id: j.id,
      action: j.name ?? j.title ?? j.id,
      exit: j.exit_code ?? null,
    }));
  return {
    active: active
      ? {
          id: active.id,
          action: active.name ?? active.title ?? active.id,
          started: active.created_at ?? active.at ?? null,
        }
      : null,
    recent,
  };
}

export function loadInbox(): InboxFeed {
  const attention = loadAttention();
  return {
    repo: 'all',
    updated_at: attention.updated_at,
    attention: attention.items,
    merge_ready: {
      count: 1,
      top: [{ number: 12, title: 'Fix it' }],
    },
    runs: runsFromJobs(),
    prs: [
      { repo: 'remote-server', number: 12, title: 'Fix it', url: 'https://example.invalid/pr/12', isDraft: false, blocked: null },
      { repo: 'tech-dancer', number: 43, title: 'WIP: agent memory', url: 'https://example.invalid/pr/43', isDraft: true, blocked: 'is a draft' },
    ],
    issues: [
      { repo: 'remote-server', number: 7, title: 'Retry skips a dirty tree', url: 'https://example.invalid/issue/7', hold: false },
      { repo: 'tech-dancer', number: 8, title: 'Someday: new theme', url: 'https://example.invalid/issue/8', hold: true },
    ],
    unchecked: [],
  };
}

export function loadInboxEmpty(): InboxFeed {
  const attention = loadAttentionEmpty();
  return {
    repo: 'all',
    updated_at: attention.updated_at,
    attention: attention.items,
    merge_ready: { count: 0, top: [] },
    runs: { active: null, recent: [] },
    prs: [],
    issues: [],
    unchecked: [],
  };
}
