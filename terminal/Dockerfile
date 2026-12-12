# Web terminal image: ttyd (xterm.js over websocket) + zellij (phone-friendly
# multiplexer) + docker CLI (manage this stack from the phone terminal).
#
# Supply chain (#523): every build-time fetch is integrity-checked and the
# build fails LOUDLY on mismatch. Release binaries + node tarball are
# verified against embedded SHA256 (taken from vendor-published checksums);
# npm packages install by immutable version; the boomtick CLI installs by
# release tag; the muse installer is vendored in this directory; the ttyd
# html.h is verified by content hash. To bump a version, update the ARG and
# its hash together — a lone version bump fails the build by design.
# Bump pointers:
#   https://github.com/tsl0922/ttyd/releases (SHA256SUMS asset)
#   https://github.com/zellij-org/zellij/releases (*.sha256sum covers the inner binary)
#   https://nodejs.org/dist/ (SHASUMS256.txt)
#   npm: `npm view <pkg> version` (pin the running version, not latest)
#   boomtick CLI tags: `git ls-remote --tags https://github.com/arii/boomtick.git`
#   muse installer: curl -fsSL https://dev.meta.ai/install.sh, review the diff,
#     then replace terminal/muse-install.sh
#   kiro installer: curl -fsSL https://cli.kiro.dev/install, review the diff,
#     then replace terminal/kiro-install.sh (checksum manifest is verified
#     by the script itself per downloaded package; pin KIRO_CLI_VERSION,
#     the float defaults to latest and would drift the image)
#   archil: https://s3.amazonaws.com/archil-client/pkg/archil_<VERSION>_SHA256SUMS
# TTYD_VERSION / ZELLIJ_VERSION also flow in from .env via compose build
# args; overriding them without updating the hashes below fails loud.

ARG DEBIAN_RELEASE=bookworm-slim
FROM debian:${DEBIAN_RELEASE}

ARG TTYD_VERSION=1.7.7
ARG ZELLIJ_VERSION=0.45.1
ARG NODE_VERSION=24.16.0
ARG PI_VERSION=1.4.0
ARG COPILOT_VERSION=1.0.109
# Kiro CLI stable at time of wiring (manifest https://prod.download.cli.kiro.dev/stable/latest/manifest.json).
ARG KIRO_CLI_VERSION=3.5.0
ARG ARCHIL_VERSION=0.10.9-1796255752
ARG BOOMTICK_CLI_REF=b33036f58fbc35b45227b8f98ced9d108030f09a

ENV DEBIAN_FRONTEND=noninteractive \
    SHELL=/bin/bash \
    HOME=/root \
    TERM=xterm-256color \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    PATH="/opt/terminal/bin:/root/.local/bin:/opt/venvs/td/bin:${PATH}"

# Vendored muse installer (#523): no pipe-to-bash at build time. The script
# self-verifies the launcher it fetches (x-content-sha256 when advertised).
COPY terminal/muse-install.sh /tmp/muse-install.sh
# Vendored Kiro CLI installer (#523): no pipe-to-bash at build time. The
# script verifies each downloaded package against the channel manifest's
# sha256 before installing; VERSION is pinned via KIRO_CLI_VERSION above.
COPY terminal/kiro-install.sh /tmp/kiro-install.sh
COPY terminal/requirements.txt /tmp/terminal/requirements.txt
COPY terminal/check-boomtick-parity.cjs /tmp/terminal/check-boomtick-parity.cjs
COPY backend/agents/requirements.txt /tmp/backend/agents/requirements.txt
# pnpm store cache mount: the vendored boomtick install below
# reuses package content across terminal image rebuilds.
RUN --mount=type=cache,id=pnpm,target=/pnpm/store apt-get update \
 && apt-get install -y --no-install-recommends \
      bash ca-certificates curl git gnupg htop less libfuse2 nano openssh-client procps python3 python3-pip python3-venv ripgrep tmux unzip vim xz-utils \
 && install -m 0755 -d /etc/apt/keyrings \
 && curl -fsSL https://download.docker.com/linux/debian/gpg \
      | gpg --dearmor -o /etc/apt/keyrings/docker.gpg \
 && chmod a+r /etc/apt/keyrings/docker.gpg \
 && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/debian bookworm stable" \
      > /etc/apt/sources.list.d/docker.list \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && chmod a+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends docker-ce-cli docker-compose-plugin docker-buildx-plugin gh \
 && curl -fsSL -o /usr/local/bin/ttyd \
      "https://github.com/tsl0922/ttyd/releases/download/${TTYD_VERSION}/ttyd.x86_64" \
 && echo "8a217c968aba172e0dbf3f34447218dc015bc4d5e59bf51db2f2cd12b7be4f55  /usr/local/bin/ttyd" | sha256sum -c - \
 && chmod +x /usr/local/bin/ttyd \
 && /usr/local/bin/ttyd --version \
 && curl -fsSL -o /tmp/zellij.tar.gz "https://github.com/zellij-org/zellij/releases/download/v${ZELLIJ_VERSION}/zellij-x86_64-unknown-linux-musl.tar.gz" \
 && echo "40bcc2e03f5d5ae8e054e39f676081fe12ab70871506996ba595834c3718eefc  /tmp/zellij.tar.gz" | sha256sum -c - \
 && tar -xz -f /tmp/zellij.tar.gz -C /usr/local/bin zellij \
 && rm -f /tmp/zellij.tar.gz \
 && chmod +x /usr/local/bin/zellij \
 && /usr/local/bin/zellij --version \
 && curl -fsSL -o /tmp/node.tar.xz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
 && echo "d804845d34eddc21dc1092b519d643ef40b1f58ec5dec5c22b1f4bd8fabde6c9  /tmp/node.tar.xz" | sha256sum -c - \
 && tar -xJ -f /tmp/node.tar.xz -C /usr/local --strip-components=1 \
 && rm -f /tmp/node.tar.xz \
 && node --version \
 && npm install -g "@earendil-works/pi-coding-agent@${PI_VERSION}" \
 && pi --version \
 && npm install -g "@github/copilot@${COPILOT_VERSION}" \
 && copilot --version \
 && gh --version \
 && npm install -g "pnpm@10.28.2" \
 && pnpm --version \
 && python3 --version \
 && python3 -m venv /opt/venvs/td \
 && /opt/venvs/td/bin/pip install --no-cache-dir "git+https://github.com/arii/boomtick.git@${BOOMTICK_CLI_REF}#subdirectory=cli" \
 && /opt/venvs/td/bin/pip install --no-cache-dir -r /tmp/terminal/requirements.txt \
 && rm -rf /tmp/backend/agents \
 && /opt/venvs/td/bin/td --help > /dev/null \
 && git init /tmp/boomtick \
 && git -C /tmp/boomtick remote add origin https://github.com/arii/boomtick.git \
 && git -C /tmp/boomtick fetch --depth 1 origin "${BOOMTICK_CLI_REF}" \
 && git -C /tmp/boomtick checkout --detach FETCH_HEAD \
 && (cd /tmp/boomtick && pnpm install --frozen-lockfile --filter @arii/boomtick-mcp... --store-dir /pnpm/store) \
 && (cd /tmp/boomtick/mcp && PATH="/opt/venvs/td/bin:${PATH}" pnpm run build) \
 && test -f /tmp/boomtick/mcp/dist/mcp/server.js \
 && test "$(find /tmp/boomtick/mcp/.mcp/schemas -name '*.json' | wc -l)" -eq 11 \
 && test -s /tmp/boomtick/mcp/.mcp/schemas/diff_ux.json \
 && echo "boomtick ${BOOMTICK_CLI_REF} ships 11 MCP schemas, including diff_ux" \
 # pnpm pack resolves workspace:* deps (npm pack cannot); mcp depends on the
 # unpublished workflows workspace package, so both tarballs must be packed and
 # co-installed for boomtick-mcp's runtime import to resolve.
 && (cd /tmp/boomtick/mcp && pnpm pack --pack-destination /tmp > /dev/null) \
 && (cd /tmp/boomtick/workflows && pnpm pack --pack-destination /tmp > /dev/null) \
 && npm install -g /tmp/*.tgz \
 && rm -rf /tmp/boomtick /tmp/*.tgz \
 && test -x /usr/local/bin/boomtick-mcp \
 && command -v boomtick-mcp > /dev/null \
 && node /tmp/terminal/check-boomtick-parity.cjs \
 && rm -rf /tmp/terminal \
 && MUSE_NO_MODIFY_PATH=1 bash /tmp/muse-install.sh \
 && rm -f /tmp/muse-install.sh \
 && test -x /root/.local/bin/muse \
 && /root/.local/bin/muse --version \
 && KIRO_CLI_NO_MODIFY_PATH=1 bash /tmp/kiro-install.sh --version "${KIRO_CLI_VERSION}" \
 && rm -f /tmp/kiro-install.sh \
 && test -x /root/.local/bin/kiro-cli \
 && /root/.local/bin/kiro-cli --version \
 && curl -fsSL -o /tmp/archil.deb \
      "https://s3.amazonaws.com/archil-client/pkg/archil_${ARCHIL_VERSION}_amd64.deb" \
 && echo "0e9b8b2ce2adf2169a4f63a12f547fbc6d3194f479508dc261c0451e135f5adf  /tmp/archil.deb" | sha256sum -c - \
 && dpkg -i /tmp/archil.deb \
 && rm -f /tmp/archil.deb \
 && archil --version \
 && python3 --version \
 && python3 -m venv /tmp/venv-smoke \
 && /tmp/venv-smoke/bin/python --version \
 && rm -rf /tmp/venv-smoke \
 && /opt/venvs/td/bin/python -m dev_tools.maintenance audit-impact --help > /dev/null \
 && /opt/venvs/td/bin/python -c "import fastapi, pydantic, pytest; print('terminal deps ok')" \
 && mkdir -p /home/ari && ln -sfn /srv/remote-server /home/ari/remote-server \
 && apt-get purge -y gnupg xz-utils \
 && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /root/.local/share/vim /root/.local/cache

# No /usr/local/bin/agy symlink (#523): agy is the Antigravity CLI,
# installed at runtime onto the local-data volume (/root/.local) — a
# build-time symlink would ship dead and no build-time check could
# pass. /root/.local/bin is first on PATH, so agy resolves without it.

# Baked outside /root/.local, which is a volume at runtime.
COPY terminal/install-playwright.sh /usr/local/lib/terminal/install-playwright.sh
RUN bash /usr/local/lib/terminal/install-playwright.sh \
 && rm -rf /var/lib/apt/lists/*

# System gitconfig: safe.directory = * for bind-mounted host checkouts (/srv/remote-server, /srv/repos/*).
COPY terminal/gitconfig /etc/gitconfig

# System vimrc: viminfo (jumps/registers/history) on the local-data volume.
COPY terminal/vimrc.local /etc/vim/vimrc.local
RUN (grep -q "vimrc.local" /etc/vim/vimrc || echo "source /etc/vim/vimrc.local" >> /etc/vim/vimrc) && test -f /etc/vim/vimrc.local

# Custom ttyd index.html with takeover button: extract base index.html from ttyd source and inject takeover widget
COPY terminal/takeover.html /tmp/takeover.html
RUN mkdir -p /etc/ttyd \
 && python3 -c "import urllib.request, gzip, re, hashlib, sys; \
    data = urllib.request.urlopen('https://raw.githubusercontent.com/tsl0922/ttyd/${TTYD_VERSION}/src/html.h').read(); \
    hashlib.sha256(data).hexdigest() == '6f3716ebd951e101df883bb14922f067c023f11561aa088ef487814183727cf3' or sys.exit('html.h sha256 mismatch'); \
    raw = bytes(int(b, 16) for b in re.findall(r'0x([0-9a-fA-F]{2})', data.decode('utf-8'))); \
    html = gzip.decompress(raw).decode('utf-8'); \
    widget = open('/tmp/takeover.html').read(); \
    open('/etc/ttyd/index.html', 'w').write(html.replace('</body>', widget + '</body>'))" \
 && rm -f /tmp/takeover.html

# Task-scoped Pi profile scripts (pi-code, pi-review, pi-triage)
COPY terminal/bin/ /usr/local/bin/
RUN chmod +x /usr/local/bin/pi-*
COPY --chmod=0755 terminal/muse-wrapper.sh /opt/terminal/bin/muse
RUN muse --version

# Muse resume hint on interactive shell start (#377): one line naming the
# latest session. /root/.bashrc is image content (not volume-mounted), so
# this applies on rebuild+recreate. Smoke test runs the no-store path.
RUN touch /root/.bashrc \
 && (grep -q "muse-resume-hint" /root/.bashrc || printf '%s\n' \
      '# Muse resume hint (one line, interactive shells only).' \
      'if [ -n "$PS1" ] && command -v muse-resume-hint >/dev/null 2>&1; then muse-resume-hint; fi' \
      >> /root/.bashrc) \
 && muse-resume-hint > /dev/null

# Muse auto-resume offer on interactive shell start (#408): offers to
# resume the session interrupted by a restart (timeout resumes, N declines
# until next restart, MUSE_NO_AUTORESUME=1 skips). Same rebuild+recreate
# note. Smoke test runs the no-store path plus a bash syntax check.
RUN touch /root/.bashrc \
 && (grep -q "muse-resume-ask" /root/.bashrc || printf '%s\n' \
      '# Muse auto-resume offer (interactive shells only).' \
      'if [ -n "$PS1" ] && command -v muse-resume-ask >/dev/null 2>&1; then muse-resume-ask; fi' \
      >> /root/.bashrc) \
 && muse-resume-offer > /dev/null \
 && bash -n /usr/local/bin/muse-resume-ask

# zellij config (single source of truth: terminal/config.kdl).
# Rebuild after editing: docker compose build terminal && docker compose up -d terminal
COPY terminal/config.kdl /root/.config/zellij/config.kdl

# Pi config (TwT default, see docs/pi-setup.md). A named volume
# (pi-data, see docker-compose.yml) persists sessions; the image content
# below seeds that volume on first use. To pick up config changes later,
# edit inside the volume or recreate it (recreating loses sessions).
COPY terminal/pi-config/models.json /root/.pi/agent/models.json
COPY terminal/pi-config/settings.json /root/.pi/agent/settings.json
COPY terminal/pi-config/twt-route.js /root/.pi/agent/extensions/twt-route.js
RUN TWT_UDS=/run/twt/gateway.sock pi --no-mcp --list-models strong \
    | grep -E '^twt[[:space:]]+route:strong[[:space:]]'
# Agent brief: standing instructions for Pi (see docs/pi-setup.md § Agent brief).
# Same volume-seeding caveat: copy it into an existing pi-data volume.
COPY terminal/pi-config/APPEND_SYSTEM.md /root/.pi/agent/APPEND_SYSTEM.md
COPY terminal/pi-config/AGENTS.md /root/.pi/agent/AGENTS.md

# Cross-repo BoomTick skills auto-discovery for CLI coding agents (agy, kiro-cli)
# regardless of cwd (/srv/remote-server vs /srv/repos/*). Targets resolve through
# the /srv/repos bind mount at runtime (see docker-compose.yml).
RUN mkdir -p /root/.agents/skills \
 && for skill in issue-coder agent-ledger-intake actions-health-check add-boomtick-review; do \
      ln -sfn "/srv/repos/boomtick/.agents/skills/${skill}" "/root/.agents/skills/${skill}"; \
    done

WORKDIR /srv/remote-server
EXPOSE 7681
# CMD comes from docker-compose.yml: ttyd <flags> zellij attach --create main
