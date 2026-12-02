# buttons — S5 control console (FastAPI backend + Vite SPA, single image).
# Built on the S5 at deploy time (docker compose up -d --build buttons);
# no GHCR push. Runs as root: it needs the Docker socket (root-equivalent,
# same trust level as the terminal container). Never publish its port —
# ingress is via oauth2-proxy -> caddy only.

# Toolchain pins shared by both stages (declared before the first FROM
# so each stage can re-declare them; single source, no drift).
ARG PNPM_VERSION=10.28.2

# ---- SPA build (pnpm workspace: single root lockfile) ----
FROM node:24-alpine AS spa
ARG PNPM_VERSION
WORKDIR /build
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY frontend/package.json ./frontend/
# pnpm store cache mount: package content persists across image
# rebuilds on the same builder instead of redownloading.
RUN --mount=type=cache,id=pnpm,target=/pnpm/store \
    npm install -g "pnpm@${PNPM_VERSION}" \
 && pnpm install --frozen-lockfile --store-dir /pnpm/store
COPY frontend/ ./frontend/
RUN VITE_BASE=/buttons/ pnpm --filter frontend build
# Repair syntax gate (issue #488): the worker validates .ts/.tsx via
# the repo's own pinned TypeScript. Stage the compiler lib for the
# runtime image (-L: pnpm installs are symlinked).
RUN mkdir -p /tscheck && cp -rL /build/frontend/node_modules/typescript/lib /tscheck/lib

# ---- Python dependencies ----
FROM python:3.11-slim AS python-base
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

FROM python-base AS python-deps
ARG BOOMTICK_CLI_REF=3f7dfe961e258901f561c217c6bbcb0899dbb365
RUN --mount=type=cache,target=/root/.cache/pip \
    python3 -m venv /opt/venvs/td \
 && /opt/venvs/td/bin/pip install \
    "git+https://github.com/arii/boomtick.git@${BOOMTICK_CLI_REF}#subdirectory=cli" \
 && /opt/venvs/td/bin/python -c "import chromadb, sentence_transformers" \
 && /opt/venvs/td/bin/td --help > /dev/null
WORKDIR /deps
COPY backend/requirements.txt ./backend-requirements.txt
COPY deep-agent/requirements.txt ./deep-agent-requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip \
    /opt/venvs/td/bin/pip install -r backend-requirements.txt -r deep-agent-requirements.txt

# ---- Runtime ----
FROM python-base
ARG DOCKER_VERSION=27.4.1
ARG COMPOSE_VERSION=v2.32.4
ARG NODE_VERSION=24.16.0
ARG PNPM_VERSION
RUN mkdir -p /usr/share/keyrings \
 && python3 -c "import urllib.request; urllib.request.urlretrieve('https://cli.github.com/packages/githubcli-archive-keyring.gpg', '/usr/share/keyrings/githubcli-archive-keyring.gpg')" \
 && chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends gh curl openssh-client xz-utils \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /home/ari \
 && ln -sfn /root/.ssh /home/ari/.ssh \
 && ln -sfn /usr/local/bin/python3.11 /usr/bin/python3.11 \
 && ln -sfn /usr/local/bin/python3 /usr/bin/python3 \
 && ln -sfn /usr/local/bin/python /usr/bin/python \
 && ln -sfn /home/ari/repos /srv/repos \
 && git config --system --add safe.directory '*' \
 && git config --system credential.https://github.com.helper '!gh auth git-credential' \
 && git config --system credential.https://gist.github.com.helper '!gh auth git-credential' \
 && echo "mounted checkouts trusted (single-user box)" \
 && mkdir -p /var/lib/buttons/deep-agent \
 && echo "deep-agent state dir ready (persisted volume)" \
 && curl -fsSL "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_VERSION}.tgz" \
  | tar -xz -C /usr/local/bin --strip-components=1 docker/docker \
 && mkdir -p /usr/local/libexec/docker/cli-plugins \
 && curl -fsSL "https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-x86_64" \
  -o /usr/local/libexec/docker/cli-plugins/docker-compose \
 && chmod +x /usr/local/libexec/docker/cli-plugins/docker-compose \
 && HOME=/nonexistent docker compose version > /dev/null \
 && echo "compose plugin resolves HOME-independently"
# impact-pass toolchain (#881): node 24 + pnpm. Debian's nodejs (18)
# is too old for @axe-core/playwright (>= 22.12), so node comes from
# the pinned upstream tarball (replaces the apt nodejs the #488 gate
# used — the gate's smoke below proves the new binary); pnpm because
# td shells `pnpm exec tsx`.
RUN curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
  | tar -xJ -C /usr/local --strip-components=1 \
 && node --version && npm --version \
 && npm install -g "pnpm@${PNPM_VERSION}" \
 && pnpm --version \
 && echo "node/pnpm live for td ux"
ENV PATH="/opt/venvs/td/bin:${PATH}"
# Playwright browser home (#1118): the bake runs as root while the
# buttons runtime sets HOME=/home/ari, so the default ~/.cache lookup
# resolves differently at bake vs run time ("no chromium under the
# browsers path" live while build smoke passes). One explicit path
# for both: the bake below lands here and every runtime lookup
# follows it via impact_pass._browser_dirs().
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
# Module search path (no in-code sys.path hacks anywhere): script-file entry
# (impact_pass.py --check runs as /app/backend/..., so the script dir — not
# the repo root — lands on sys.path). /app serves the backend and the shared
# modules in backend/shared; /app/deep-agent serves the flat sibling imports
# between the deep-agent scripts. The backend itself boots with /app alone.
ENV PYTHONPATH=/app:/app/deep-agent
WORKDIR /app
# Root ux deps only (tsx/playwright/axe for td ux): the SPA's own
# deps stay in the build stage. Filter value must match the root
# package.json name (CI guards the drift).
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY frontend/package.json ./frontend/
RUN --mount=type=cache,id=pnpm,target=/pnpm/store \
    pnpm install --frozen-lockfile --filter remote-server --store-dir /pnpm/store \
 && /app/node_modules/.bin/tsx --version \
 && echo "root ux deps live"
# Playwright downloads browsers on demand; bake chromium (+ system
# libs) so scheduled fires never hit the network for it.
RUN apt-get update \
 && pnpm exec playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/* \
 && echo "playwright chromium baked"
COPY --link --from=python-deps /opt/venvs/td /opt/venvs/td
COPY backend/ ./backend/
COPY deep-agent/ ./deep-agent/
COPY scripts/buttons-entrypoint.sh /usr/local/bin/buttons-entrypoint.sh
RUN chmod +x /usr/local/bin/buttons-entrypoint.sh
# impact-pass capture contract (#880): ux scripts + config td ux shells to.
COPY scripts/ux-discover-routes.ts scripts/ux-audit-runner.ts scripts/ux-lighthouse-runner.ts scripts/ux-config.ts ./scripts/
COPY scripts/config/ux-audit.config.json ./scripts/config/ux-audit.config.json
COPY --from=spa /build/frontend/dist ./frontend/dist/
COPY --from=spa /tscheck/lib /opt/tscheck/lib
ENV TS_LIB_DIR=/opt/tscheck/lib
# Build-time smoke: CLI intact after our pins, server + agent imports resolve.
RUN git config --system --get-all safe.directory | grep -qF '*' \
 && /opt/venvs/td/bin/td --help > /dev/null \
 && /opt/venvs/td/bin/python -c "import fastapi, uvicorn, httpx, langchain; print('deps ok')" \
 && /opt/venvs/td/bin/python -c "import backend.server; print('server imports ok')" \
 && /opt/venvs/td/bin/python /app/backend/briefing_summary.py 2>&1 | grep -q "usage:" \
 && echo "briefing script imports ok"
# Toolchain smoke (#881): the impact-pass preflight must pass in the
# image itself, so a regressed runtime dep fails the build instead of
# a 3am scheduled fire.
RUN /opt/venvs/td/bin/python /app/backend/impact_pass.py --check
# Syntax-gate smoke (issue #488): bad .ts must be INVALID (brackets
# alone would pass it, so INVALID proves the real toolchain ran).
RUN printf 'const x: = 3;\n' > /tmp/gate-bad.ts \
 && printf 'const x: number = 3;\n' > /tmp/gate-good.ts \
 && /opt/venvs/td/bin/python /app/backend/ast_validator.py /tmp/gate-bad.ts 2>&1 | grep -q "^INVALID:" \
 && /opt/venvs/td/bin/python /app/backend/ast_validator.py /tmp/gate-good.ts | grep -q "^VALID:" \
 && rm /tmp/gate-bad.ts /tmp/gate-good.ts \
 && echo "ts syntax gate live"
# Agent runtime = same venv (chat spawn inherits the langchain stack).
# Repo state (git status, compose file, .env) resolves to the mounted
# live checkout, not the baked code.
ENV DEEP_AGENT_VENV=/opt/venvs/td/bin/python \
    BUTTONS_STACK=/home/ari/remote-server \
    DEEP_AGENT_STATE_DIR=/var/lib/buttons/deep-agent
EXPOSE 8000
# Fresh RAG index at startup (#562): the image carries no chroma_db
# (dockerignored); the entrypoint builds it in the background when
# missing/empty (#699) while the server already serves. CMD becomes
# the entrypoint's args.
ENTRYPOINT ["/usr/local/bin/buttons-entrypoint.sh"]
CMD ["/opt/venvs/td/bin/python", "-m", "uvicorn", "backend.server:app", "--host", "0.0.0.0", "--port", "8000"]
