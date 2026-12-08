#!/usr/bin/env bash
# Install vendored skills from skills-lock.json (fresh-install path).
#
# .agents/skills/ is deliberately untracked (per-machine, never committed).
# On a fresh checkout or reinstall it does not exist; this script recreates
# it from the lock: shallow-clone each locked source repo, copy the skill
# dir into place, then run verify-skills.sh to prove hashes match.
#
# NOTE: this deliberately does NOT use `npx skills experimental_install`.
# That tool computes directory digests and refuses our lock ("swarm has
# changed since skills-lock.json was written") even though
# verify-skills.sh --check-upstream proves hashes match pinned commits.
# Our lock pins raw SKILL.md SHA-256 (written by `muse skills`);
# the npx tool uses incompatible lock semantics and would rewrite it.
#
# swarm is intentionally NOT in this lock: it is a project skill now
# (tracked at .agents/skills/swarm/SKILL.md with the quickjs-missing
# fallback), reviewed via PRs — provisioning must never
# overwrite the tracked copy with upstream (#1176).
#
# Sources: public GitHub repos plus arii/skills (PRIVATE, owner Ari, standard
# layout skills/<name>/SKILL.md). Fetches use plain HTTPS git, so private
# access comes from the caller's git credentials (the sandbox gateway helper
# or a developer's credential helper); this script adds no auth of its own.
# Without access to a private source provisioning fails.
#
# Tracked project skills (e.g. swarm, and locked ones such as td-tools and
# independent-tests) are skipped: their
# .agents/skills/<name> is git-tracked and is never overwritten (#1176).
# Their lock pins record the upstream copy and are checked by
# verify-skills.sh --check-upstream.
#
# Bumping a pin: update both ref and computedHash from the new source commit
# before provisioning. CI (--check-upstream) skips arii/skills because
# its default token cannot read it; run it locally with access.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCK="$ROOT/skills-lock.json"
SKILLS_DIR="$ROOT/.agents/skills"

fail() {
  echo "provision-skills: $1" >&2
  exit 1
}

[[ $# -eq 0 ]] || fail "unexpected argument: $1"
command -v git >/dev/null || fail "git not found"
command -v python3 >/dev/null || fail "python3 not found"
[[ -f "$LOCK" ]] || fail "skill lock not found: $LOCK"

mkdir -p "$SKILLS_DIR"
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

# "name|source|skillPath|computedHash|ref" per lock entry.
lock_entries() {
  python3 - "$LOCK" <<'EOF'
import json, sys
with open(sys.argv[1]) as f:
    lock = json.load(f)
for name, e in lock["skills"].items():
    print(f"{name}|{e['source']}|{e['skillPath']}|{e['computedHash']}|{e.get('ref', '')}")
EOF
}

sha256_file() { sha256sum "$1" | cut -d' ' -f1; }

entries="$(lock_entries)" || fail "cannot read skill lock: $LOCK"
[[ -n "$entries" ]] || fail "skill lock contains no entries: $LOCK"
installed=0 skipped=0
while IFS='|' read -r name source skill_path want ref; do
  [[ "$ref" =~ ^[0-9a-f]{40}$ ]] || fail "$name requires a full commit SHA in ref"
  dest="$SKILLS_DIR/$name/SKILL.md"
  if git -C "$ROOT" ls-files --error-unmatch -- ".agents/skills/$name/SKILL.md" >/dev/null 2>&1; then
    echo "provision-skills: $name is a git-tracked project skill, not overwriting" >&2
    skipped=$((skipped + 1))
    continue
  fi
  if [[ -f "$dest" ]] && [[ "$(sha256_file "$dest")" == "$want" ]]; then
    skipped=$((skipped + 1))
    continue
  fi
  skill_dir="$(dirname "$skill_path")"
  clone_dir="$WORK_DIR/$source/$ref"
  if [[ ! -d "$clone_dir" ]]; then
    git init -q "$clone_dir"
    GIT_TERMINAL_PROMPT=0 git -C "$clone_dir" fetch -q --depth 1 "https://github.com/$source.git" "$ref" ||
      fail "fetch $ref failed for $source"
    git -C "$clone_dir" checkout -q "$ref" || fail "checkout $ref failed for $source"
  fi
  [[ -f "$clone_dir/$skill_path" ]] || fail "$source@$ref has no $skill_path"
  [[ "$(sha256_file "$clone_dir/$skill_path")" == "$want" ]] || fail "$source@$ref:$skill_path does not match the lock"
  rm -rf "${SKILLS_DIR:?}/${name:?}"
  mkdir -p "$SKILLS_DIR/$name"
  cp -r "$clone_dir/$skill_dir/." "$SKILLS_DIR/$name/"
  installed=$((installed + 1))
done <<<"$entries"

bash "$ROOT/scripts/verify-skills.sh" || fail "post-install verification failed"
bash "$ROOT/scripts/setup-agent-skills.sh" || fail "agent-level skill setup failed"
echo "provision-skills: $installed installed, $skipped already satisfied"
