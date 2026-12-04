# UX Audit Agent Runbook (dispatched, impeccable method, zero Gemini)

One-tap whole-site UX audits from the buttons console: pick a site,
the agent crawls pages (sitemap-seeded + link-following within
scope), applies the impeccable rubric (Nielsen heuristics +
a11y/perf/theming/responsive/integrity), files ONE comprehensive
findings issue to the site's repo; findings convert to
agent-assigned tasks one tap per group; fixes flow through the
existing Review/merge pane.

Audit-only: audits perform HTTP GETs and file an issue. They never
modify the audited sites.

## Sites

| Console site     | Start URL              | Findings repo      |
|------------------|------------------------|--------------------|
| arii.github.io   | https://arii.github.io/ | arii/portfolio     |
| boomtick.blog    | https://boomtick.blog/  | arii/tech-dancer   |

The registry lives in `backend/agents/ux_audit.py` (`SITES`); the jobs
router and the console read it through that module. Findings file
to the site *sources*: `arii.github.io` is build output deployed
from `arii/portfolio`, and `boomtick.blog` is served from
`arii/tech-dancer` (#886).

## The flow (console)

1. Jobs view → UX audit → pick a site, set the page cap, Run UX
   audit. Live output streams; the tail ends in
   `AUDIT_DONE <repo>#<num> <url>`.
2. Inspect the latest groups in Jobs. Use the [cross-repo runbook](xrepo-lane-runbook.md) for approved fixes, then re-run the audit.

## The flow (CLI)

From the repo root (`python3` with the repo root as `PYTHONPATH`; `--file`
needs `gh` authed for the site repos):

```sh
# Registry + dry crawl (no filing).
PYTHONPATH=. python3 backend/agents/ux_audit.py sites
PYTHONPATH=. python3 backend/agents/ux_audit.py audit arii.github.io --max-pages 10 \
  --state-dir /tmp/ux-audit --out /tmp/ux-audit/report.json

# Full one-tap equivalent: audit + file ONE issue.
PYTHONPATH=. python3 backend/agents/ux_audit.py audit boomtick.blog --file \
  --state-dir /tmp/ux-audit

# Finding groups from the latest report.
PYTHONPATH=. python3 backend/agents/ux_audit.py groups boomtick.blog \
  --state-dir /tmp/ux-audit

# Model-refined rerun (venv + Ollama/Nebius; deterministic
# findings stay, the model only adds + re-scores n/a heuristics).
PYTHONPATH=. backend/agents/.venv/bin/python backend/agents/ux_audit.py audit arii.github.io \
  --model --file
```

Reports persist to `$BUTTONS_UX_AUDIT_DIR/<site>.json`
(`/var/lib/buttons/ux-audit/` on the console volume); the groups
endpoint serves the latest report per site.

## What the static pass can and cannot see

Deterministic checks run on fetched HTML (no browser): missing
titles/alt/labels/lang/viewport/landmarks, heading structure,
empty accessible names, placeholder links, duplicate ids, inline-
style density, render-blocking resource counts, dead in-scope
links, nav-structure consistency across pages.

Honest caps (each score carries its basis): H1/H8/H9 score n/a
statically (feedback, aesthetics, and recovery need a running
page); theming caps at 2 (tokens need a browser); responsive caps
at 3 (touch targets need layout). The `--model` pass refines with
the local impeccable skill text as its rubric
(`.agents/skills/impeccable/reference/` under the checkout root,
`UX_AUDIT_SKILL_ROOT` override, embedded compact rubric when
absent); it never removes deterministic findings.

Crawl politeness: sequential GETs, 25-page default cap (200 max),
asset + sitemap/feed/manifest extensions excluded (auditing a
sitemap as HTML would file false positives), dead-link probes
capped at the page cap. First runs go from the terminal container
(working DNS).

## Verification

- `python3 -m unittest discover -s tests -p 'test_ux_audit.py'`
  (crawl/checks/scores/groups/issue-render hermetic suite).
- `python3 -m unittest discover -s backend/tests` (engine steps,
  job launch + groups endpoints).
- `pnpm --filter frontend test` + `tsc` (audit section, helpers).
