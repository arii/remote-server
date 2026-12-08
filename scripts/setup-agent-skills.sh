#!/usr/bin/env bash
# Link provisioned skills into CLI agent engines:
# - Antigravity CLI (AGY): ~/.gemini/config/skills/
# - Claude / Muse: ~/.claude/skills/
# - Copilot: ~/.copilot/skills/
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

TARGET_DIRS=(
  "$HOME/.gemini/config/skills"
  "$HOME/.claude/skills"
  "$HOME/.copilot/skills"
)

linked=0
for target_dir in "${TARGET_DIRS[@]}"; do
  mkdir -p "$target_dir"
  for skill_path in "${skills[@]}"; do
    skill_name="${skill_path##*/}"
    ln -sfnT "$skill_path" "$target_dir/$skill_name"
    linked=$((linked + 1))
  done
done

echo "setup-agent-skills: $linked agent-level skill links verified from $SOURCE_DIR"
