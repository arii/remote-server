#!/usr/bin/env bash
# Provision Hermes Agent durably on the hermes-data volume (issue #2025).
# Idempotent: exits 0 immediately when the pinned install is present, so it
# is safe to run on every terminal container start (see entrypoint in
# docker-compose.yml). First boot after a volume recreate performs the
# install once; later boots are a no-op.
#
# Revision policy: the installer and the installed tree are both pinned to
# one immutable upstream commit (Hermes v2026.9.24), never floating main.
# To bump: update HERMES_REF + INSTALLER_SHA256 together; a lone ref bump
# fails the checksum by design.
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-/root/.hermes}"
# Hermes v2026.9.24 (latest verified upstream tag 2026-12-13).
HERMES_REF="f97608f178d1ffeca59860195ab7da295f7c8e5f"
INSTALLER_URL="https://raw.githubusercontent.com/NousResearch/hermes-agent/${HERMES_REF}/scripts/install.sh"
INSTALLER_SHA256="2017ddf0cc7bc6cfb70d40dc9fba1d916f47dbcccf5fe73bdee2cf93a11262af"
INSTALL_DIR="${HERMES_HOME}/hermes-agent"
# Legacy user-scoped layout (code + venv + data all under HERMES_HOME, command
# link in ~/.local/bin): everything lands on persisted volumes. Without
# --dir a root install uses the FHS layout (/usr/local/lib, /usr/local/bin),
# which is ephemeral and lost on every container recreate.
MARKER="${INSTALL_DIR}/hermes"

fail() { echo "setup-hermes: $1" >&2; exit 1; }

if [[ -f "$MARKER" ]] && command -v hermes >/dev/null && hermes --version >/dev/null 2>&1; then
  echo "setup-hermes: Hermes present and starting, nothing to do."
  exit 0
fi

# A previous live install left a dead wrapper on the local-data volume
# (pointing at a pre-recreate path). Remove it only when its target is gone;
# the installer below recreates a working link.
if [[ -f "${HOME}/.local/bin/hermes" ]] && ! "${HOME}/.local/bin/hermes" --version >/dev/null 2>&1; then
  echo "setup-hermes: removing dead wrapper ${HOME}/.local/bin/hermes."
  rm -f "${HOME}/.local/bin/hermes"
fi

command -v curl >/dev/null || fail "curl not found"
command -v sha256sum >/dev/null || fail "sha256sum not found"
command -v git >/dev/null || fail "git not found"

echo "setup-hermes: installing Hermes ${HERMES_REF} into ${HERMES_HOME}..."
TMPDIR_WORK="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_WORK"' EXIT
curl -fsSL -o "${TMPDIR_WORK}/install.sh" "$INSTALLER_URL" \
  || fail "download failed: ${INSTALLER_URL}"
echo "${INSTALLER_SHA256}  ${TMPDIR_WORK}/install.sh" | sha256sum -c - \
  || fail "installer checksum mismatch (expected ${INSTALLER_SHA256})"

# --skip-setup: non-interactive (this also skips the setup wizard and the
# gateway-service prompt, which needs a terminal). --skip-browser /
# --skip-computer-use: optional drivers stay out of the volume (re-add
# later with `hermes pm install <driver>`); the container already ships
# Playwright Chromium for agent browser work.
bash "${TMPDIR_WORK}/install.sh" \
  --commit "$HERMES_REF" \
  --dir "$INSTALL_DIR" \
  --hermes-home "$HERMES_HOME" \
  --skip-setup \
  --skip-browser \
  --skip-computer-use \
  || fail "Hermes installer failed (see ${HERMES_HOME}/logs/install.log)"

[[ -f "$MARKER" ]] || fail "installer finished but ${MARKER} is missing"
command -v hermes >/dev/null || fail "hermes not on PATH after install"
hermes --version || fail "hermes does not start after install"
echo "setup-hermes: Hermes ready."
