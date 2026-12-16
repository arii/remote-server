#!/usr/bin/env bash
# Canonical shell lint for local `npm run lint` and the CI "lint shell
# scripts" job: parse every tracked shell script on its own with bash -n,
# then run ShellCheck (-S warning) over the same set. Any syntax error,
# finding, or a missing ShellCheck exits nonzero; there is no green no-op.
set -uo pipefail

repo_root="$(git rev-parse --show-toplevel)" || exit 1
cd "$repo_root" || exit 1

mapfile -t scripts < <(git ls-files '*.sh')
if [[ ${#scripts[@]} -eq 0 ]]; then
  printf 'lint-shell: no tracked shell scripts found\n' >&2
  exit 1
fi

status=0
for script in "${scripts[@]}"; do
  if ! bash -n "$script"; then
    printf 'lint-shell: syntax error: %s\n' "$script" >&2
    status=1
  fi
done

if ! command -v shellcheck >/dev/null 2>&1; then
  printf 'lint-shell: shellcheck not found; install it to run shell lint\n' >&2
  exit 1
fi
shellcheck -S warning "${scripts[@]}" || status=1

if [[ $status -eq 0 ]]; then
  printf 'lint-shell: %d scripts clean\n' "${#scripts[@]}"
fi
exit "$status"
