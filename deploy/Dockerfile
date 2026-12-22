# code0 — one image for the Cloud Run service (no args → `python -m code0`, the web app on :8080)
# and the Cloud Run Job `code0-worker` (each execution gets args `worker run <build_id>`).
# Build context = the repo root:  docker build -f deploy/Dockerfile .   (deploy.sh uses Cloud Build)
#
# Chromium (Round 2 R3): the build worker draws plan mocks and before/after screenshots with Playwright
# (src/code0/worker/screens.py) — system libraries as root, the browser itself as the code0 user.
#
# No secrets are baked in: CLAUDE_CODE_OAUTH_TOKEN, the DB URL, the session and Zer0 secrets arrive at
# runtime from Secret Manager (deploy/deploy.sh --set-secrets). Installing the harness plugin needs
# no Claude login (verified: `claude plugin marketplace add` + `install` work with an empty HOME).

# ---- pinned toolchain ----------------------------------------------------------------------------
ARG PYTHON_IMAGE=python:3.12.16-slim-bookworm
ARG NODE_IMAGE=node:22.23.5-bookworm-slim
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.7

FROM ${UV_IMAGE} AS uv
FROM ${NODE_IMAGE} AS node

FROM ${PYTHON_IMAGE}

# Claude Code CLI (2.1.x, the version code0 was built and tested against) and the harness ref.
ARG CLAUDE_CODE_VERSION=2.1.331
ARG HARNESS_REPO=https://github.com/smallTechOrg/zero-shot-harness.git
ARG HARNESS_REF=d48e79d9ebee0acb57781c38dbdaf1394ff654c3

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# git (workspaces, bundles, the harness's commits), ca-certificates (TLS), procps (process groups),
# tini (PID 1: reaps the CLI's and demos' child processes).
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates procps tini libatomic1 \
 && rm -rf /var/lib/apt/lists/*

# Node LTS from the official image (node + npm + npx), then the Claude Code CLI, globally.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && npm install -g --no-fund --no-audit "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && npm cache clean --force \
 && claude --version

# uv (pinned) — also what code0 uses to install and start the demos (CODE0_UV_BIN=uv).
COPY --from=uv /uv /uvx /usr/local/bin/

# Non-root runtime user with a writable HOME: the build session writes ~/.claude (session
# transcripts) and ~/.cache/uv; workspaces live under /data (CODE0_DATA_DIR). Cloud Run's
# filesystem is in-memory, so it counts against the instance's memory limit.
RUN groupadd --gid 10001 code0 \
 && useradd --uid 10001 --gid code0 --create-home --home-dir /home/code0 --shell /bin/bash code0 \
 && mkdir -p /data /app \
 && chown code0:code0 /data

WORKDIR /app

# Dependencies first (layer cache), then the project itself. No dev dependencies in the image.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
RUN /app/.venv/bin/playwright install-deps chromium \
 && rm -rf /var/lib/apt/lists/*
COPY alembic.ini ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable \
 && /app/.venv/bin/python -c "import code0, code0.main, code0.worker, code0.demos.app"

USER code0
ENV HOME=/home/code0 \
    PATH=/app/.venv/bin:$PATH \
    UV_CACHE_DIR=/home/code0/.cache/uv \
    UV_PYTHON_DOWNLOADS=automatic \
    DISABLE_AUTOUPDATER=1

# Chromium for Playwright, into the code0 user's ~/.cache/ms-playwright (HOME is set above).
RUN playwright install chromium \
 && python -c "from playwright.sync_api import sync_playwright"

# Git identity for the harness's commits inside build workspaces (code0's own git calls ignore it).
RUN git config --global user.name "code0" \
 && git config --global user.email "code0@smalltech.in" \
 && git config --global init.defaultBranch main

# Harness plugin, baked in at a pinned commit (marketplace add accepts `<git-url>#<ref>`), installed
# for the code0 user (~/.claude/plugins), then exposed at a stable path for CODE0_HARNESS_DIR
# (passed to every build session as --plugin-dir; spec/agent.md §4.3).
RUN claude plugin marketplace add "${HARNESS_REPO}#${HARNESS_REF}" \
 && claude plugin install zero-shot-harness@zero-shot-harness \
 && python -c "import json, os; d = json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); e = d['plugins']['zero-shot-harness@zero-shot-harness'][0]; print(e['installPath'], e.get('gitCommitSha')); os.symlink(e['installPath'], os.path.expanduser('~/zero-shot-harness'))" \
 && test -f /home/code0/zero-shot-harness/.claude-plugin/plugin.json

# The CLI's global config must say onboarding is done: with only CLAUDE_CODE_OAUTH_TOKEN and a fresh
# HOME, `claude -p` answers "Not logged in · Please run /login" (is_error) although the token is valid.
# Written after the plugin install (which may itself create the file — then the key is merged in),
# as the code0 user, mode 0600. code0 also re-creates it at runtime if missing (code0.claude.onboarding).
RUN python -c "import json, os; p = os.path.expanduser('~/.claude.json'); d = json.load(open(p)) if os.path.exists(p) else {}; d['hasCompletedOnboarding'] = True; open(p, 'w').write(json.dumps(d))" \
 && chmod 600 /home/code0/.claude.json \
 && python -c "import json; assert json.load(open('/home/code0/.claude.json'))['hasCompletedOnboarding'] is True"

# Runtime defaults. Cloud Run sends traffic to the container port deploy.sh sets (--port 8080), and
# code0 binds CODE0_HOST:CODE0_PORT, so both are pinned here. Everything environment-specific
# (CODE0_ENV, runner, storage, URLs, secrets) is set by deploy/deploy.sh, never baked in.
ENV CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    CODE0_HOST=0.0.0.0 \
    CODE0_PORT=8080 \
    CODE0_DATA_DIR=/data \
    CODE0_HARNESS_DIR=/home/code0/zero-shot-harness \
    CODE0_HARNESS_MODE=slash \
    CODE0_CLAUDE_BIN=claude \
    CODE0_UV_BIN=uv

EXPOSE 8080

# No args → the web service; `worker run <build_id>` → the build worker (Cloud Run Job override).
# The migration job overrides the command with `alembic upgrade head` (cwd /app has alembic.ini).
ENTRYPOINT ["/usr/bin/tini", "--", "python", "-m", "code0"]
