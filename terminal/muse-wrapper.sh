#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
  exec|resume) command="$1"; shift; exec /root/.local/bin/muse "$command" --disable-sandbox "$@" ;;
  config|export|trace|model-profile|skills|voice|plugins|sandbox|schema|serve|attach|acp|session-message|sessions|mcp|auth|login|logout|usage|init)
    exec /root/.local/bin/muse "$@" ;;
  *) exec /root/.local/bin/muse --disable-sandbox "$@" ;;
esac
