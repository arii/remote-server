# Problem Statement (part 1 of 3)
Local lint/format validation and CI validation diverge, causing main HEAD to fail or disagree on formatting rules in `backend/validate_config.py` and `.github/workflows/ci.yml`. Redundant local validation or formatting wrappers cause inconsistency between local checks and the single `ruff` and typecheck commands executed in `.github/workflows/ci.yml`.

## Acceptance
- Redundant local validation/lint wrappers are removed.

### Allowed Files
- `docs/specs/issue-1871.md`
- `.github/workflows/ci.yml`
- `backend/validate_config.py`
- `validation/lint`
