#!/usr/bin/env bash
# Verify vendored skills against skills-lock.json (issue #557).
#
# skills-lock.json pins the sha256 of every third-party skill's installed
# SKILL.md, but `muse skills` (1.4.14) implements no lock check — the binary
# contains no reference to skills-lock/computedHash — so without this script
# the pins have zero consumers. This verifier is the enforcement path.
#
#   verify (default)  every locked skill is installed at
#                     .agents/skills/<name>/SKILL.md with a matching hash;
#                     any extra untracked skill dir fails (git-tracked project
#                     skills such as lane-coder and swarm are reviewed via
#                     PRs instead).
#   --repin           rewrite computedHash values from the installed files
#                     (the bump procedure: reinstall/upgrade, review the diff,
#                     re-pin, commit the lock).
#   --check-upstream  fetch each locked commit and verify its skill hashes
#                     (the CI path: fresh checkouts have no installed skills).
#                     Sources listed in PRIVATE_SOURCES (arii/skills) are
#                     skipped with a SKIPPED line when the fetch is refused
#                     as not found/unauthenticated (CI's default token cannot
#                     read them). Hash mismatches and missing paths on a
#                     fetched private repo, and every failure on any other
#                     source, still fail.
#
# A locked skill whose .agents/skills/<name>/SKILL.md is git-tracked is a
# project skill: the lock pin records the upstream (verified by
# --check-upstream) but local verify and --repin leave the tracked copy
# alone, as provision-skills.sh does (#1176).
#
# Limitation: the lock pins SKILL.md only. Sibling files shipped inside a
# skill dir (references/, scripts/) are not hash-checked.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCK="$ROOT/skills-lock.json"
SKILLS_DIR="$ROOT/.agents/skills"
MODE="verify"
# Private lock sources that unauthenticated CI cannot read (owner: Ari).
PRIVATE_SOURCES=(arii/skills)
WORK_DIR=""
trap '[ -n "$WORK_DIR" ] && rm -rf "$WORK_DIR"' EXIT

usage() {
  cat <<'EOF'
usage: verify-skills.sh [--lock FILE] [--skills-dir DIR] [--repin | --check-upstream]

  (default)       verify installed skills against the lock
  --repin         update lock hashes from installed files (bump procedure)
  --check-upstream  verify the lock matches upstream sources (needs network)
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --lock) LOCK="$2"; shift 2 ;;
    --skills-dir) SKILLS_DIR="$2"; shift 2 ;;
    --repin) MODE="repin"; shift ;;
    --check-upstream) MODE="upstream"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# Print "name|source|skillPath|computedHash|ref" lines from the lock.
lock_entries() {
  python3 - "$LOCK" <<'EOF'
import json, sys
with open(sys.argv[1]) as f:
    lock = json.load(f)
for name, e in lock["skills"].items():
    print(f"{name}|{e['source']}|{e['skillPath']}|{e['computedHash']}|{e.get('ref', '')}")
EOF
}

sha256_file() {
  sha256sum "$1" | cut -d' ' -f1
}

# Zero when the skill is a git-tracked project skill (reviewed via PRs).
is_tracked_skill() {
  git -C "$ROOT" ls-files --error-unmatch -- ".agents/skills/$1/SKILL.md" >/dev/null 2>&1
}

# Zero when the source is a known private lock source.
is_private_source() {
  local s
  for s in "${PRIVATE_SOURCES[@]}"; do
    [[ "$s" == "$1" ]] && return 0
  done
  return 1
}

do_verify() {
  local failures=0 checked=0
  while IFS='|' read -r name _source _path want _ref; do
    checked=$((checked + 1))
    if is_tracked_skill "$name"; then
      local tfile="$SKILLS_DIR/$name/SKILL.md"
      if [[ ! -f "$tfile" ]]; then
        echo "MISSING  $name ($tfile is a tracked project skill)" >&2
        failures=$((failures + 1))
      elif [[ "$(sha256_file "$tfile")" != "$want" ]]; then
        echo "TRACKED-DRIFT $name (tracked copy differs from the locked upstream pin; warning only, not a failure)" >&2
      else
        echo "TRACKED  $name (locked, but project skill reviewed via git; hash not compared locally)" >&2
      fi
      continue
    fi
    local file="$SKILLS_DIR/$name/SKILL.md"
    if [[ ! -f "$file" ]]; then
      echo "MISSING  $name ($file not installed — fresh worktree? run bash scripts/provision-skills.sh first)" >&2
      failures=$((failures + 1))
      continue
    fi
    local got
    got="$(sha256_file "$file")"
    if [[ "$got" != "$want" ]]; then
      echo "MISMATCH $name (installed file does not match lock)" >&2
      failures=$((failures + 1))
    fi
  done <<<"$entries"
  if [[ -d "$SKILLS_DIR" ]]; then
    local locked
    locked="$(cut -d'|' -f1 <<<"$entries")"
    while IFS= read -r dir; do
      local name
      name="$(basename "$dir")"
      if grep -Fqx -- "$name" <<<"$locked"; then
        continue
      fi
      if is_tracked_skill "$name"; then
        echo "TRACKED  $name (project skill, reviewed via git)" >&2
        continue
      fi
      echo "UNKNOWN  $name (not in lock, not tracked — remove or pin it)" >&2
      failures=$((failures + 1))
    done < <(find "$SKILLS_DIR" -mindepth 1 -maxdepth 1 -type d)
  fi
  if [[ "$failures" -gt 0 ]]; then
    echo "verify-skills: $failures problem(s) across $checked locked skill(s)" >&2
    return 1
  fi
  echo "verify-skills: OK ($checked locked skill(s) match)"
}

do_repin() {
  local failures=0 repinned=0
  while IFS='|' read -r name _source _path _want _ref; do
    if is_tracked_skill "$name"; then
      echo "TRACKED  $name (project skill, not re-pinned from the local copy)" >&2
      continue
    fi
    local file="$SKILLS_DIR/$name/SKILL.md"
    if [[ ! -f "$file" ]]; then
      echo "MISSING  $name (cannot pin what is not installed)" >&2
      failures=$((failures + 1))
      continue
    fi
    local got
    got="$(sha256_file "$file")"
    python3 - "$LOCK" "$name" "$got" <<'EOF'
import json, sys
path, name, got = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path) as f:
    lock = json.load(f)
lock["skills"][name]["computedHash"] = got
with open(path, "w") as f:
    json.dump(lock, f, indent=2)
    f.write("\n")
EOF
    echo "PINNED   $name $got" >&2
    repinned=$((repinned + 1))
  done <<<"$entries"
  if [[ "$failures" -gt 0 ]]; then
    echo "verify-skills: re-pin incomplete ($failures missing)" >&2
    return 1
  fi
  echo "verify-skills: re-pinned $repinned skill(s) — review the diff, then commit the lock"
}

do_upstream() {
  local failures=0 checked=0 skipped=0
  WORK_DIR="$(mktemp -d)"
  local n=0
  declare -A cloned=() skipped_sources=()
  while IFS='|' read -r name source path want ref; do
    checked=$((checked + 1))
    if [[ ! "$ref" =~ ^[0-9a-f]{40}$ ]]; then
      echo "UNPINNED $name ($source requires a full commit SHA in ref)" >&2
      failures=$((failures + 1))
      continue
    fi
    local key="$source@$ref"
    if [[ -n "${skipped_sources[$key]:-}" ]]; then
      skipped=$((skipped + 1))
      continue
    fi
    if [[ -z "${cloned[$key]:-}" ]]; then
      n=$((n + 1))
      git init -q "$WORK_DIR/repo-$n"
      local err
      # The ".git" suffix is required by the sandbox git gateway and is
      # accepted by github.com. Prompts are off so CI never hangs on auth.
      if ! err="$(GIT_TERMINAL_PROMPT=0 git -C "$WORK_DIR/repo-$n" fetch -q --depth 1 "https://github.com/$source.git" "$ref" 2>&1)"; then
        if is_private_source "$source" && grep -qiE 'not found|could not read (Username|Password)|Authentication failed|Invalid username' <<<"$err"; then
          echo "SKIPPED  $name ($source is private and not readable with this credential; checked where it is readable)" >&2
          skipped_sources[$key]=1
          skipped=$((skipped + 1))
          continue
        fi
        echo "$err" >&2
        failures=$((failures + 1))
        continue
      fi
      cloned[$key]="$WORK_DIR/repo-$n"
    fi
    local file="$WORK_DIR/SKILL.md"
    if ! git -C "${cloned[$key]}" show "$ref:$path" > "$file"; then
      echo "NO-UPSTREAM-PATH $name ($source@$ref:$path)" >&2
      failures=$((failures + 1))
      continue
    fi
    local got
    got="$(sha256_file "$file")"
    if [[ "$got" != "$want" ]]; then
      echo "UPSTREAM-MISMATCH $name (lock does not match $source@$ref)" >&2
      failures=$((failures + 1))
    fi
  done <<<"$entries"
  if [[ "$failures" -gt 0 ]]; then
    echo "verify-skills: lock matches upstream for $((checked - failures - skipped))/$checked skill(s) ($skipped skipped)" >&2
    return 1
  fi
  if [[ "$skipped" -gt 0 ]]; then
    echo "verify-skills: lock matches upstream for $((checked - skipped)) skill(s); $skipped private skill(s) skipped"
    return 0
  fi
  echo "verify-skills: lock matches upstream for all $checked skill(s)"
}

[[ -f "$LOCK" ]] || { echo "verify-skills: skill lock not found: $LOCK" >&2; exit 1; }
entries="$(lock_entries)" || { echo "verify-skills: cannot read skill lock: $LOCK" >&2; exit 1; }
[[ -n "$entries" ]] || { echo "verify-skills: skill lock contains no entries: $LOCK" >&2; exit 1; }

case "$MODE" in
  verify) do_verify ;;
  repin) do_repin ;;
  upstream) do_upstream ;;
esac
