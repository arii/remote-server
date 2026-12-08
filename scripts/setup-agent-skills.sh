#!/usr/bin/env bash
# Provision universal agent-level skills from the private hello repo
# (/srv/repos/hello/.agents/skills) to CLI agent engines:
# - Antigravity CLI (AGY): ~/.gemini/config/skills/
# - Claude / Muse: ~/.claude/skills/
# - Copilot: ~/.copilot/skills/
#
# Prevents duplicate revision control across repos and survives reboots.
set -euo pipefail

SOURCE_DIR="${HELLO_SKILLS_DIR:-/srv/repos/hello/.agents/skills}"

if [[ ! -d "$SOURCE_DIR" ]]; then
  echo "setup-agent-skills: skill source directory not found: $SOURCE_DIR" >&2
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
  for skill_path in "$SOURCE_DIR"/*; do
    if [[ -d "$skill_path" ]]; then
      skill_name="$(basename "$skill_path")"
      ln -sfn "$skill_path" "$target_dir/$skill_name"
      linked=$((linked + 1))
    fi
  done
done

echo "setup-agent-skills: $linked agent-level skill links verified from $SOURCE_DIR"
