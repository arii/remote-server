## Problem Statement

Local development and CI workflows diverge regarding lint and format validation in `arii/remote-server`, causing main HEAD to be red. Specifically, redundant local validation and lint wrappers do not align with the single `ruff` and typecheck commands specified in `.github/workflows/ci.yml`.

## Goal

Align local linting, formatting, and validation commands with the single `ruff` and typecheck commands defined in `.github/workflows/ci.yml`, and remove any redundant local validation or lint wrappers.

## Scope & File Boundaries

### Allowed Files (Create / Modify / Delete)
- `docs/specs/issue-1871.md` (new)
- `.github/workflows/ci.yml`
- `backend/validate_config.py`

### Forbidden Files
- Any file not explicitly listed in Allowed Files.

## Implementation Plan

1. Inspect `.github/workflows/ci.yml` to identify the exact `ruff` and typecheck commands run in CI.
2. Inspect `backend/validate_config.py` and any related local lint/format configuration or helper wrappers to identify redundancy or divergence from CI.
3. Remove redundant local validation/lint wrappers so that local workflows match CI.
4. Run verification commands to ensure `ruff`, config validation, and typecheck pass cleanly.

## Definition of Done

- Redundant local validation and lint wrappers are removed.
- Local lint and format checks use the single `ruff` and typecheck commands from `.github/workflows/ci.yml`.
- Verification commands pass successfully.

## Acceptance Criteria

- [ ] `.github/workflows/ci.yml` is aligned with the codebase requirements for single `ruff` and typecheck commands.
- [ ] Redundant local wrappers are removed.
- [ ] Verification commands pass without error.

## Verification Commands

```bash
python3 -m pytest backend/tests/test_health_boot_smoke.py
```

## Investigation Evidence
## Evidence Summary: Fix arii/remote-server#1871 (Align remote-server CI workflow and local lint/format commands)

### Problem Statement
Local development environments and CI workflows in `arii/remote-server` diverge regarding lint and format validation, causing main HEAD to be red. Specifically, redundant local validation and lint wrappers do not align with the single `ruff` and typecheck commands specified in `.github/workflows/ci.yml`.

### Scope & Target Files
- **Allowed Target Files:** 
  - `.github/workflows/ci.yml`
  - `backend/validate_config.py`
- **Verification Command:** `pytest backend/tests/test_health_boot_smoke.py`

### Key Repository Evidence & Findings
1. **CI Workflow Definition:**
   - `.github/workflows/ci.yml` defines the canonical workflow stages for static gates, compilation, `ruff` linting, and configuration validation (`backend/validate_config.py`).
2. **Component Status & Guidelines:**
   - `STATUS.md:1` notes that the backend component status is gated by compile-check, `ruff`, config validation, and console-e2e.
   - Unit suites were removed from CI per issue `#1827`, leaving single `ruff` and config validation checks as the standard static gates.
3. **Configuration Validation:**
   - `backend/validate_config.py` validates loose repo configs against `config/schema.json` and ensures required environment keys are documented in `.env.example`.

### Definition of Done & Verification Plan
- Redundant local validation/lint wrappers are removed so that local development matches CI.
- Local and CI environments use the single `ruff` and typecheck commands specified in `.github/workflows/ci.yml`.
- Verify the fix using:
  ```bash
  pytest backend/tests/test_health_boot_smoke.py
  ```
