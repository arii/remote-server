# Autonomous Multi-Repo Triage Runbook (RETIRED)

**Status: retired Nov 2026 (#102).** The 20-minute triage loop this
runbook specified ran on an agent backend that has since shut down:
session inspection, label dispatch, and the `sync-agents` /
`nudge-agents` paths no longer exist. The protocol below was
removed rather than left to rot; git history preserves the last
full version (`git log -- docs/autonomous-triage-runbook.md`).

What to use instead:

- Issue execution: use the approved CLI runner in the [cross-repo runbook](xrepo-lane-runbook.md).
- Repo state: `GET /api/briefing?repo=` for the needs-attention
  list, PR rows, CI health, and conflicts.
- Merges: `gh pr merge` after the CI rollup is green (no
  auto-merge daemon remains on this stack).
