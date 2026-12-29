# LLM Provider Scorecard — Ollama (local) vs Nebius (cloud)

Living record of what each model provider has actually done, with evidence
links. Updated when a provider completes, fails, or is probed on real work.
Read this before routing agent work to a provider.

Rule (standing): reviews and approvals flow through the existing framework —
the repo's `AI Review & Impact Analysis` CI check and the lane reviewer
protocol (`audit-gemini-talker` from the optional skill overlay for Gemini).
This file records outcomes; it does not create a parallel review framework.

## #1294 routing check (keyless)

Default router order: Ollama, keyed OpenRouter, keyed Nebius. OpenRouter uses
`OPENROUTER_MODEL=openrouter/free`; `:free` variants are also supported.
`OPENROUTER_ALLOW_PAID=1` permits paid model overrides, priced through the
existing `METERED_RATE_*` settings. Every direct remote selection uses the
existing `NEBIUS_SPEND_CAP_USD` lifetime gate, including free selections. TwT
over its socket uses its own daily budget; see [twt-agents](twt-agents.md).

| Provider | Probe result | Input/output tokens |
|---|---|---|
| Ollama | Keyless availability probe failed at `http://ollama:11434`; no turn executed | Unavailable |
| OpenRouter | Skipped: authentication requires a key; this run prohibits real-key use | Unavailable |
| Nebius | Skipped: paid probes prohibited | Unavailable |

The Ollama check ran `resolve_llm(prefer="ollama")` with a cleared environment
and `OLLAMA_STRICT=1`. Output:

```text
Ollama keyless probe unavailable: RuntimeError Ollama unreachable at http://ollama:11434
OpenRouter probe: skipped; requires a key, real-key use prohibited
Nebius probe: skipped; paid probes prohibited
```

Live token receipts remain pending an available local model or approval to use
an OpenRouter key on a free model. Synthetic unit-test usage is separate from
this probe record. OpenRouter documents [free variants](https://openrouter.ai/docs/guides/routing/model-variants/free)
and the [free-only router](https://openrouter.ai/docs/guides/routing/routers/free-router).

## Current status (2026-11-08)

| Provider | Reachable now | Role tonight | Tonight's spend |
|---|---|---|---|
| Ollama local (`qwen3:8b` + 5 more) | Yes — `/api/tags` lists 6 models, generate works | Advisory review probes | $0 (local) |
| Nebius (GLM, `NEBIUS_*` env set, spend cap set) | Configured, not invoked tonight | None (no suitable task materialized past native capacity) | $0 tonight; ~$0.11 lifetime (proof-2 + round-3) |
| Gemini reviewer framework | Via skill + CI check | Unchanged (not reimplemented) | — |

## Task history (evidence-linked)

Verified = checked live for this scorecard; registry-cited = recorded in
`lanes/registry.md` 2026-11-06/07 entries, not re-checked tonight.

| Date | Provider | Task | Outcome | Evidence |
|---|---|---|---|---|
| 11-08 | Ollama `qwen3:8b` | Review 8-line scope-probe diff (live API probe) | FAIL (false positive on truncated diff) | This session log; rerun with full context before trusting |
| 11-08 | Ollama `qwen3:8b` | Prior review round | PASS (NO-BUGS verdict) | Session `/tmp/ollama-verdict.txt` (ephemeral — see gap 3) |
| 11-08 | Nebius GLM-5.3-Flash | Proof-2: plan-approve-resume e2e | PASS (~$0.0485) | [RS #1174 merged](https://github.com/arii/remote-server/pull/1174) |
| 11-07 | Nebius | Round-3 implement+fixups on BT #1179 (visited-keyed guard, cache clear, 2-phase warm-cache test) | PASS after 3 review iterations (~$0.06) | [BT #1179 comment](https://github.com/arii/boomtick/issues/1179#issuecomment-6708687348), [status note](https://github.com/arii/boomtick/issues/1179#issuecomment-6709578024) |
| 11-07 | Nebius | Spec validation verdicts (#1125/#1127/#1129 READY/NEEDS-WORK) | PASS (registry-cited) | `lanes/registry.md` 2026-11-07 |
| 11-07 | Nebius | Guards batch (#1162/#1163): partial, needed orchestrator rescue | MIXED — strong implementer, weak investigator (registry-cited) | `lanes/registry.md` 2026-11-07 Nebius verdict |
| 11-07 | Nebius | Validator batch (#1181/#1182): zero edits in 100 steps | FAIL (registry-cited) | `lanes/registry.md` 2026-11-07 Nebius verdict |
| 11-07 | Nebius | Review BLOCKs with adjudication (#1135 6 findings, #1142, #1154 approve) | PASS (registry-cited) | `lanes/registry.md` 2026-11-07 |
| Ongoing | Ollama | `keyless-Ollama proof` CI job on every RS PR | PASS (recurring gate) | Any recent RS PR checks, e.g. #1187/#1188 runs |

## Spec-validation record (the question this file answers)

- Issues validated as designed specs by a model: Nebius verdicts on BT
  #1125/#1127/#1129 (registry-cited, 2026-11-07). No local-LLM spec
  validation has been attempted — Ollama has done code review only.
- Tonight: no spec required model validation; all audit findings were
  tree-verified by agents directly.

## Standing rules (from evidence)

1. Nebius gets surgical mechanical briefs with pre-verified facts; never
   open-ended investigation (validator batch: 0 edits/100 steps).
2. Small-model (Ollama) reviews are advisory only and need full diff
   context — a truncated 8-line diff drew a hallucinated BUG verdict
   tonight. Never gate merges on them; the repo's AI-review check gates.
3. Costs stay ledgered per run; spend cap enforced by env.
4. Verdicts and proofs link here; ephemeral `/tmp` proof files are not
   evidence — promote anything worth keeping to a PR comment.

## Gaps

1. No local-LLM spec-validation attempt on record — untried capability.
2. `/tmp/ollama-verdict.txt` already lost (ephemeral); future verdicts go
   to PR comments.
3. Comment-ID links above were spot-checked (2 of 3 resolve); full
   re-verification is per-use, not per-write.

## Agent loop 2026-11-09 ~06:00-06:50Z (cloud-baryon)

First night local agents did lane work end-to-end (briefs inline in session log):
- Ollama `qwen3:8b` validation turn validate-1227-1224: VERDICT-1227 READY (confirmed title-only tooltip, NowView.tsx:1085-1093 + :350-354); VERDICT-1224 label said NEEDS-WORK but the evidence confirmed the issue (no supersede logic, attention.py:460-493) — brief verdict semantics were ambiguous, adjudicated to READY-for-implementation. Lesson: define READY/NEEDS-WORK crisply in validation briefs.
- Ollama `qwen3:8b` spec-format check on #1224/#1225/#1226: all VALID (Problem/Goal/Approach/Alternatives/Scope/DoD present).
- Nebius GLM-5.3-Flash coder implemented #1227 (PR #1229, +7 lines, 81/81 tests + tsc verified outside agent): correct edit first pass, then burned 100-step recursion limit in verify loop — filed #1230 with trace.
- Ollama `qwen3:8b` review of #1229: BLOCK with 2 findings → adjudicated (1 refuted with evidence, 1 accepted non-blocking) with reasoning on the PR; merged on green.
- Nebius GLM-5.3-Flash coder fixed #1230 (PR #1231): attempts 1-2 jammed on the very bugs being fixed (no node_modules + install rejected; absolute-path flailing); attempt 3 with exact file:lines + provisioned modules converged with in-agent verification (30/30). Precise briefs + provisioned env unblock the harness.
- Ollama `qwen3:8b` review of #1231: APPROVE, no findings; merged on green.
- Ollama auditor attempt on #1228 (5-claim brief): failed brief-following (returned clarification question). Lesson: keep Ollama briefs to 1-2 claims with exact paths; retry pending.
- Provider proof: Nebius key live (19-token completion), `NEBIUS_SPEND_CAP_USD=2.00` set on agent commands (container default unset — RS #1192 stays with env owner). Ollama reachable at `ollama:11434`, 6 models.
- Costs tonight: $2 cap set, actual spend pennies (short turns). Ledger rows in deep-agent traces (coder_*, deep_chat_* 2026-11-09).

## hrm spec-validation loop 2026-11-09 ~18:30-19:30Z (cloud-baryon)

- hrm RAG + project_config verified current (real hits, no reindex needed).
- Ollama qwen3:8b spec-9844 turn: 394s, 5705 tokens (5154 in/551 out), $0. Drafted Goal + 6-item DoD + 4-step acceptance for Strava upload; respected scope (upload-only, manual trigger, privacy doc). Appended to arii/hrm#9844 as spec sections. Verdict: drafts are postable after a native scope check.
- Ollama qwen3:8b spec-9817 turn: fast, correct structure, but hallucinated app domain ('HR management for employee records' — HRM is a Real-Time Heart Rate Monitor) and proposed fixing an already-fixed bullet (boilerplate meta present since Feb, app/layout.tsx:28-32). Caught in native tree verification; posted corrected comment instead of its body. Verdict: NEVER auto-post Ollama drafts — mandatory native fact-check first.
- Native validations: #9843 SPEC-READY (gap confirmed TimerDisplay.tsx:419-423 vs shared VolumeSlider.tsx:45-54); #9799 SPEC-READY (constraints + root causes complete). Validation comments posted with file:line evidence.
- Next steps from tool performance: (1) keep Ollama on drafting-only with native verify-before-post; (2) hrm session owns #9844 implementation per new DoD and #9817 bullet-1 closure confirm; (3) #9817 bullet-2 (theme-aware flash fix) is implementable as a surgical task when scheduled.

## Gemini follow-through loop 2026-11-09 ~08:00-17:00Z (cloud-baryon)

- Gemini Flash-Lite round (repo attached): Top-3 were worktree dep provisioning, Ollama claim caps, scoping node for open briefs — all verified in-tree, filed as #1235. Token cuts (context filtering, sliding-window truncation, prompt minimization) recorded unverified.
- Implemented all three code-side items via Nebius coder in fix/1235-agent-loop (PR #1236, merged): link_worktree_node_modules + DEEP_AGENT_MODSTORE hook, needs_plan verb trigger, 9 focused tests (16/16 with #1230 suite, hermetic, gates clean). Skill brief-design rules added natively to td-tools.
- Ollama reviews: #1236 BLOCK adjudicated (3 refuted with evidence — symlink writes stay in-worktree, lexists no-follow, \bwhat\b doesn't match 'whatever' — 1 accepted-by-design) then merged on green; #1238 BLOCK adjudicated (cap non-blocking on owner direction, model string confirmed) then merged on green.
- New standing rules banked: hermetic worktree runs MUST put the worktree first on PYTHONPATH (else they silently import the base checkout); single-file ruff runs are not the contract — run the repo gate command.
- Direct (non-agent) fix: #1192 compose defaults (PR #1238, merged).
- Costs: $2 cap honored all day; per-turn spend remains pennies.

## Live --review-pr path 2026-11-10 ~02:00Z (cloud-baryon)

- #1280 merged: `deep_chat --review-pr <n>` (fixed task + native ReviewVerdict schema + ledgering). Unit + dispatch proven, full gates green.
- First live Ollama run of the mode (PR #1270) hit the 20-min cap with no model response — matches the Gemini pitfall note (qwen3:8b can lock up under format-constrained decoding). The /tmp A/B (93s, valid schema) remains the positive datum; live-path reliability needs more samples, preferably smaller diffs first.
- #1268 closed by the merge.

## First binary Ollama verdicts 2026-11-10 ~01:30Z (cloud-baryon)

- review-1274 turn called `pr_read(number=1274, diff=true)` — the new #1274 tool path — and returned 3 binary APPROVE lines + overall APPROVE, zero BLOCKs. Direct before/after: 5 prior review turns without diff access timed out with zero verdicts; the first turn WITH diff access produced verdicts. Harness gap closed by the feature it reviews.
- #1274 had already merged on green + AI-review; the Ollama verdicts stand as corroborating post-merge signal, no follow-up needed.
- review-1282 (same brief shape, diff tool used correctly) timed out with zero verdicts — tool access is necessary but not sufficient; verdict rate 2/7 turns. Next lever is smaller diffs + fewer claims per brief, not more tooling.

## First usable Ollama review 2026-11-10 ~01:00Z (cloud-baryon)

- review-1270 turn completed with a substantive (if non-binary) review: independently confirmed the terminal-missing-OLLAMA_URL root cause and the alias fix, no blocking findings. First of 6 dispatches to return analysis instead of timing out. Correlate: brief scope was single-file compose + guard test (smallest diff reviewed yet) — keep review briefs to one concern.
- #1270 merged on green + AI-review + this read.

## Structured-output A/B 2026-11-09 ~23:00Z (cloud-baryon, Ollama qwen3:8b)

- Same review task + same 2KB diff, two modes (`/tmp/ab_structured.py`, scratch).
- Prompt-hinted JSON: 655 in / 522 out tokens, 131s, output trailed a `.` after the JSON — `json.loads` FAILED, repair needed.
- Native `build_structured_chat_model(ReviewVerdict)`: 93s, valid schema object first try, zero repair. (Ollama usage_metadata empty on this path, so the input-token delta is by construction ~60 hint tokens, not measured.)
- Verdict: native enforcement wins on the format axis (n=1, noisy timing). Judgment quality identical-ish (both BLOCKed the same test). #1247 helper stays unwired in prod — wiring tracked in #1268.
- Prior art noted: #1244 (other lane, open) banks a prompt-hint + fallback-parser schema and explicitly deferred native enforcement; reconcile if it merges.

## Agent validation loop 2026-11-09 ~21:00-22:30Z (cloud-baryon)

- Issue #1245 (Now-view audit) validation via deep_chat agents: Ollama qwen3:8b FAILED the read path (tried to resolve the issue as a PR, no issue-reading tool, gave up); Nebius GLM-5.3-Flash ran but honest-UNVERIFIED 4/5 (read_repo_file head-only 3000 chars, grep_repo no path scope + .pnpm-store flood). 1/5 independently CONFIRMED (bare `<p>{item.detail}</p>`). No fabricated verdicts — fail-closed behavior correct.
- Costs: validate3 $0.0105 (68,869 toks — head re-reads burn input), validate4 $0.0036 (22,291 toks, grep-only). $2 cap untouched.
- Harness fix from the failures: #1251 MERGED (offset reads + .pnpm-store/.pnpm grep excludes, wrappers + regression tests). Remaining gap: agents still lack PR-diff access (Ollama PR-review turns for #1247/#1248/#1251 all timed out at 25 min with zero verdicts — flailing on git-diff-via-checkout and regex-in-literal-grep).
- Standing: agent validations are advisory only; merges ride native verification + AI-review CI + lane protocol.

## Hourly loop audit 2026-11-09 ~00:40Z (cloud-baryon)

Probes, all live from this container: Nebius `GET $NEBIUS_BASE_URL/models`
→ 200 with model list (key live; `NEBIUS_MODEL`/`NEBIUS_SPEND_CAP_USD`
still empty — RS #1192 stays with env owner). Ollama
`remote-ollama-1:11434/api/tags` → 200 (terminal-container route still
#1196, now cross-referenced with merged #1212). `td rag query` → success
with real hits on both repos (`receipt cap session manager` → BT
`local_sessions.py`; `viewer session leak teardown` →
`browser_view.py:201+`). No provider ran lane work this loop — both audit
mega-PRs were implemented/tested by Muse subagents (author≠tester,
red-green evidence in PRs). Gaps 1–2 unchanged.
