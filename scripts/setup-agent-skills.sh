#!/usr/bin/env bash
# Link provisioned skills into CLI agent engines:
# - Antigravity CLI (AGY): ~/.gemini/config/skills/
# - Pi: ~/.pi/agent/skills/
# - Muse: ~/.config/muse/skills/
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SOURCE_DIR="${AGENT_SKILLS_SOURCE:-$ROOT/.agents/skills}"

if [[ ! -d "$SOURCE_DIR" ]]; then
  echo "setup-agent-skills: skill source directory not found: $SOURCE_DIR" >&2
  exit 1
fi
SOURCE_DIR="$(cd "$SOURCE_DIR" && pwd -P)"

shopt -s nullglob
skills=()
for skill_path in "$SOURCE_DIR"/*; do
  if [[ ! -d "$skill_path" && ! -L "$skill_path" ]]; then
    continue
  fi
  if [[ ! -f "$skill_path/SKILL.md" ]]; then
    echo "setup-agent-skills: skill file not found: $skill_path/SKILL.md" >&2
    exit 1
  fi
  skills+=("$skill_path")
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
)

linked=0
for target_dir in "${TARGET_DIRS[@]}"; do
  mkdir -p "$target_dir"
  for link in "$target_dir"/*; do
    [[ -L "$link" ]] || continue
    case "$(readlink "$link")" in
      /srv/repos/hello/.agents/skills/*) rm -- "$link" ;;
    esac
  done
  for skill_path in "${skills[@]}"; do
    skill_name="${skill_path##*/}"
    dest="$target_dir/$skill_name"
    if [[ -d "$dest" && ! -L "$dest" ]] && diff -qr "$skill_path" "$dest" >/dev/null; then
      rm -r -- "$dest"
    fi
    ln -sfnT "$skill_path" "$dest"
    linked=$((linked + 1))
  done
done

echo "setup-agent-skills: $linked agent-level skill links verified from $SOURCE_DIR"
