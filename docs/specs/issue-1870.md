## Problem Statement

The `scripts/queue_runner.py` script implements custom local check wrappers and hardcoded issue holds in `skip_reason()` that diverge from CI commands and contribute to zero end-to-end issue completions (Issue arii/remote-server#1870).

## Goal

Remove custom local check wrappers and hardcoded issue holds in `skip_reason()` within `scripts/queue_runner.py`, and reuse standard CI commands as required by the pipeline and queue execution flow.

## Scope & File Boundaries

### Allowed Files (Create / Modify / Delete)
- `docs/specs/issue-1870.md` (new)
- scripts/queue_runner.py

### Forbidden Files
- backend/lane_dispatch.py
- Any other repository file not explicitly listed in Allowed Files.

## Implementation Plan

1. Inspect `scripts/queue_runner.py` to locate `skip_reason()` and any custom local check wrappers or hardcoded issue holds.
2. Remove the custom local check wrappers and hardcoded checks from `skip_reason()` in `scripts/queue_runner.py`.
3. Integrate standard CI commands directly into the queue execution checks where local approximations were previously used.
4. Verify the changes using the permitted integration and test commands.

## Definition of Done

- Custom local check wrappers and hardcoded issue holds in `skip_reason()` are removed from `scripts/queue_runner.py`.
- CI commands are reused for queue verification/checks.
- Integration tests and verification commands pass successfully.

## Acceptance Criteria

- [ ] Custom local check wrappers in `scripts/queue_runner.py` are removed.
- [ ] Hardcoded issue holds in `skip_reason()` within `scripts/queue_runner.py` are removed.
- [ ] CI commands are correctly reused in place of local approximations.
- [ ] Verification test suites pass without regressions.

## Verification Commands

```bash
python3 -m pytest backend/tests/test_lane_dispatch.py
git status
git diff
```

## Investigation Evidence
Based on the pre-seeded repository context, issue background, and gathered tool results, here is the evidence summary for **Fix arii/remote-server#1870: Remove local check approximations in queue_runner in favor of CI commands**.

## Evidence Summary

1. **Problem Statement & Scope (`scripts/queue_runner.py`)**:
   - Queue runner local checks and approximations diverge from CI, leading to zero end-to-end issue completions.
   - Target file: `scripts/queue_runner.py`.
   - Verification command specified in the agent ledger: `pytest backend/tests/test_lane_dispatch.py`.

2. **Implementation Details (`skip_reason()` in `scripts/queue_runner.py`)**:
   - `scripts/queue_runner.py:458-470` implements `skip_reason(issue)` which checks for merged/fixed statuses, `requires_human` flags, operator `"hold"` labels, and explicit `skip_reason` fields:
     ```python
     def skip_reason(issue):
         if issue.get("merged") is True or issue.get("fixed") is True:
             return "already merged or fixed"
         if issue.get("requires_human") is True:
             return "requires a human decision"
         labels = {
             label.get("name") if isinstance(label, dict) else label
             for label in issue.get("labels", [])
         }
         if "hold" in labels:
             return "operator hold label"
         return issue.get("skip_reason")
     ```
   - These local approximations and hardcoded issue holds in `skip_reason()` prevent direct reuse of standard CI commands for queue validation.

3. **Verification and Testing**:
   - Permitted test suite: `pytest backend/tests/test_lane_dispatch.py` (Verify scope).
