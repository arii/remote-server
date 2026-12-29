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
      count: 2,
      top: [{ number: 12, title: 'Keep the draft when a send fails' }],
    },
    runs: runsFromJobs(),
    prs: [
      { repo: 'remote-server', number: 12, title: 'Keep the draft when a send fails', url: 'https://example.invalid/pr/12', isDraft: false, blocked: null },
      { repo: 'boomtick', number: 61, title: 'chore: release 0.4.2', url: 'https://example.invalid/pr/61', isDraft: false, blocked: null },
      { repo: 'tech-dancer', number: 43, title: 'Show the full text of cut-off posts', url: 'https://example.invalid/pr/43', isDraft: true, blocked: 'is a draft' },
      { repo: 'portfolio', number: 9, title: 'Tidy the project page headings', url: 'https://example.invalid/pr/9', isDraft: true, blocked: 'is a draft' },
      { repo: 'boomtick', number: 60, title: 'Read the version from one file', url: 'https://example.invalid/pr/60', isDraft: false, blocked: 'CI is failing' },
    ],
    issues: [
      { repo: 'remote-server', number: 7, title: 'Spending limits in the settings file are ignored', url: 'https://example.invalid/issue/7', hold: false, ready: true },
      { repo: 'tech-dancer', number: 31, title: 'Two footer links open the wrong page', url: 'https://example.invalid/issue/31', hold: false, ready: true },
      { repo: 'remote-server', number: 5, title: 'Publish one quickstart that matches what runs today', url: 'https://example.invalid/issue/5', hold: false, ready: false },
      { repo: 'remote-server', number: 4, title: 'Recreating the terminal fails when its port is in use', url: 'https://example.invalid/issue/4', hold: false, ready: false },
      { repo: 'portfolio', number: 3, title: 'Remove duplicate project descriptions', url: 'https://example.invalid/issue/3', hold: false, ready: false },
      { repo: 'tech-dancer', number: 8, title: 'Someday: new theme', url: 'https://example.invalid/issue/8', hold: true, ready: false },
    ],
    unchecked: [],
    older: [],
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
    older: [],
  };
}
