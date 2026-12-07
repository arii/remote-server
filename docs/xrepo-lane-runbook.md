# Cross-repo issue coding runbook

Use the [canonical BoomTick issue-coder skill](https://github.com/arii/boomtick/blob/main/.agents/skills/issue-coder/SKILL.md) for an explicitly approved issue, spec revision, target repository/base and runner. The old Console lane dispatch and TwT issue queue are retired; a `ready` label does not authorize a run.

## Execution environment (S5)

On the S5 home server, run **all** worktree creation, file edits, `td`, MCP, and `Verify` commands strictly inside the `remote-terminal-1` Docker container (`/srv/remote-server` and `/srv/repos/<name>`), never on the S5 host. Missing tools on the host are never a blocker and nothing gets installed on the host.

## Write a verifiable issue spec

1. State the observed problem, with exact repository file/line references, and the desired behavior. Use the target repository's current spec template.
2. List concrete repository-relative allowed files, marking new files as creates; list out-of-scope files separately. Keep URLs and line citations out of both lists.
3. Give a short implementation plan and measurable acceptance criteria, including the expected failure behavior where relevant. Avoid placeholders and speculative abstractions.
4. Name executable Verify commands and what they prove. Use existing focused functional checks; don't paste unreviewed commands into the runner.
5. Run `td validate-issue --file <spec> --repo-root <checkout> --json` (MCP: `td_validate_issue`). Fix the spec or send it back to the owner on failure; don't retry the same inputs or infer broader scope.

## Verify and hand off

Run the approved Verify in the scoped worktree, then `td verify-scope` and `bash scripts/check-format-diff.sh && npm run lint`. Submit only when authorized; include exact-head functional evidence and the receipt described in the skill. Review and merge remain human decisions.

Console lane history, readiness diagnostics and cancellation remain available. Enqueue, dispatch, retry and repair scheduling return HTTP 410. Existing queue receipts and status records remain available without initiating a new run.
