#!/usr/bin/env bash
set -euo pipefail

: "${PLAYWRIGHT_BROWSERS_PATH:=/opt/ms-playwright}"
export PLAYWRIGHT_BROWSERS_PATH

# Exact pnpm lockfile versions for BoomTick, Remote Server/Tech Dancer, Portfolio, and HRM.
versions=(1.60.0 1.61.1 1.62.1 1.65.1)
cd /
apt-get update
npm exec --yes --package="playwright@${versions[-1]}" -- playwright install-deps chromium
for version in "${versions[@]}"; do
    npm exec --yes --package="playwright@$version" -- playwright install --only-shell chromium
done
