#!/usr/bin/env bash
# No shadow skill copies (issue #1207; .github/skills added #1214/#1215;
# target verification #2029).
#
# .agents/skills/ is the single source of truth: provisioned from
# skills-lock.json, or tracked project skills reviewed via PR.
# .claude/skills/ and .github/skills/ exist only because some consumers
# read those paths, so every entry under each shim dir must be a
# symlink whose fully resolved target is the canonical skill directory
# .agents/skills/<name> — a real copy drifts, and a link into the wrong
# tree shadows just as surely. A dangling link passes only when its skill
# is registered (locked in skills-lock.json or tracked in git): fresh
# checkouts provision locked skills via scripts/provision-skills.sh.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CANONICAL="$ROOT/.agents/skills"
SHIM_DIRS=("$ROOT/.claude/skills" "$ROOT/.github/skills")
fail=0

# Registered skill names: locked (skills-lock.json) + tracked in git.
registered="$(
  {
    python3 - "$ROOT/skills-lock.json" <<'PY' 2>/dev/null || true
import json, sys
try:
    with open(sys.argv[1]) as handle:
        print("\n".join(sorted(json.load(handle)["skills"])))
except Exception:
    pass
PY
    git -C "$ROOT" ls-files .agents/skills 2>/dev/null | cut -d/ -f3
    find "$CANONICAL" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' 2>/dev/null || true
  } | sort -u
)"

is_registered() {
  [[ -n "$registered" ]] && grep -qx "$1" <<<"$registered"
}

# Resolve a symlink chain (multi-hop shims are valid); fail on cycles.
resolve_link() {
  local path="$1" target hops=0
  while [[ -L "$path" ]]; do
    target="$(readlink "$path")"
    [[ "$target" != /* ]] && target="$(dirname "$path")/$target"
    path="$target"
    hops=$((hops + 1))
    if (( hops > 40 )); then
      return 1
    fi
  done
  realpath -m "$path"
}

for SHIM_DIR in "${SHIM_DIRS[@]}"; do
  [[ -d "$SHIM_DIR" ]] || continue
  while IFS= read -r entry; do
    name="$(basename "$entry")"
    if [[ ! -L "$entry" ]]; then
      echo "shadow skill copy: $entry is a real file/dir, not a symlink" >&2
      fail=1
      continue
    fi
    if ! resolved="$(resolve_link "$entry")"; then
      echo "cyclic skill shim: $entry does not resolve (symlink cycle)" >&2
      fail=1
      continue
    fi
    if [[ "$resolved" != "$CANONICAL/$name" ]]; then
      echo "wrong-target skill shim: $entry resolves to $resolved, expected $CANONICAL/$name" >&2
      fail=1
      continue
    fi
    if [[ ! -d "$resolved" ]] && ! is_registered "$name"; then
      echo "unregistered skill shim: $entry targets unprovisioned $resolved, but '$name' is neither locked nor tracked" >&2
      fail=1
      continue
    fi
  done < <(find "$SHIM_DIR" -mindepth 1 -maxdepth 1)
done

exit "$fail"
