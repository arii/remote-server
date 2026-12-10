#!/usr/bin/env bash
# Link public skills and the optional local overlay into CLI agent engines.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "$ROOT" == */.worktrees/* ]]; then
  ROOT="$(dirname "$(git -C "$ROOT" rev-parse --path-format=absolute --git-common-dir)")"
fi
SOURCE_DIR="$ROOT/.agents/skills"
BOOMTICK_SOURCE="${BOOMTICK_CHECKOUT:-/srv/repos/boomtick}/.agents/skills"
OVERLAY_SOURCE="${AGENT_SKILLS_OVERLAY:-/srv/repos/skills/skills}"

if [[ ! -d "$SOURCE_DIR" ]]; then
  echo "setup-agent-skills: skill source directory not found: $SOURCE_DIR" >&2
  exit 1
fi
shopt -s nullglob
declare -A skills=()
add_skill() {
  local path="$1" canonical
  canonical="$(realpath -- "$path")"
  if [[ "$canonical" == */.worktrees/* || ! -f "$canonical/SKILL.md" ]]; then
    echo "setup-agent-skills: invalid skill source: $path" >&2
    exit 1
  fi
  skills["${path##*/}"]="$canonical"
}

locked="$(python3 -c 'import json,sys; print("\n".join(json.load(open(sys.argv[1]))["skills"]))' "$ROOT/skills-lock.json")"
tracked="$(git -C "$ROOT" ls-files '.agents/skills/*/SKILL.md')"
while IFS= read -r name; do
  [[ -n "$name" ]] && add_skill "$SOURCE_DIR/$name"
done <<<"$locked"
while IFS= read -r file; do
  [[ -n "$file" ]] && add_skill "$ROOT/${file%/SKILL.md}"
done <<<"$tracked"
if [[ -d "$BOOMTICK_SOURCE" ]]; then
  for name in issue-coder actions-health-check add-boomtick-review; do
    add_skill "$BOOMTICK_SOURCE/$name"
  done
fi
for file in "$OVERLAY_SOURCE"/*/SKILL.md; do
  path="${file%/SKILL.md}"
  if [[ -z "${skills[${path##*/}]:-}" ]]; then
    add_skill "$path"
  fi
done
if [[ "${#skills[@]}" -eq 0 ]]; then
  echo "setup-agent-skills: no skills found in $SOURCE_DIR" >&2
  exit 1
fi

TARGET_HOME="${TARGET_HOME:-$HOME}"
TARGET_DIRS=(
  "$TARGET_HOME/.gemini/config/skills"
  "${PI_CODING_AGENT_DIR:-$TARGET_HOME/.pi/agent}/skills"
  "${XDG_CONFIG_HOME:-$TARGET_HOME/.config}/muse/skills"
  "$TARGET_HOME/.claude/skills"
  "$TARGET_HOME/.copilot/skills"
  "$TARGET_HOME/.agents/skills"
)

linked=0
for target_dir in "${TARGET_DIRS[@]}"; do
  mkdir -p "$target_dir"
  for link in "$target_dir"/*; do
    [[ -L "$link" ]] || continue
    link_source="$(readlink -- "$link")"
    if [[ "$link_source" != /* ]]; then
      link_source="$target_dir/$link_source"
    fi
    link_source="$(realpath -ms -- "$link_source")"
    case "$link_source" in
      */.worktrees/*|/srv/repos/hello/.agents/skills/*) rm -- "$link" ;;
      "$BOOMTICK_SOURCE"/*)
        if [[ ! -f "$link/SKILL.md" ]]; then
          rm -- "$link"
        fi
        ;;
      "$SOURCE_DIR"/*|"$OVERLAY_SOURCE"/*)
        if [[ -z "${skills[${link##*/}]:-}" ]]; then
          rm -- "$link"
        fi
        ;;
    esac
  done
  for skill_name in "${!skills[@]}"; do
    skill_path="${skills[$skill_name]}"
    dest="$target_dir/$skill_name"
    if [[ -d "$dest" && ! -L "$dest" ]] && diff -qr "$skill_path" "$dest" >/dev/null; then
      rm -r -- "$dest"
    fi
    ln -sfnT "$skill_path" "$dest"
    linked=$((linked + 1))
  done
done

echo "setup-agent-skills: $linked agent-level skill links verified from $SOURCE_DIR"
