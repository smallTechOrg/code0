# code0

smallTech's build agent (Zer0 product line). A teammate signs in, types an idea, answers a short
Q&A, and walks away; code0 drives the `claude` CLI headless (the tenant owner's Claude Pro login,
guided by the zero-shot-harness doctrine) to build a working MVP, then serves it at
`/apps/<build_id>/`. Spec: [`spec/`](spec/roadmap.md).

**Status:** scaffold (slice S0) — the service boots, the whole Phase-1 schema is migrated, the core
modules exist and the CLI spike passes. Feature slices (sign-in, intake, builds, demos, UI) land in
Phase 1.

## Prerequisites

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- PostgreSQL (local socket in `/tmp`, user `sai` by default — see `CODE0_DATABASE_URL`)
- The `claude` CLI, logged in with the owner's Claude Pro account (`claude` then `/login`).
  code0 never uses an API key: `ANTHROPIC_API_KEY` is stripped from every CLI call, and so is every
  `CODE0_*` variable (code0's own settings and secrets never reach the build session).

## Setup

```sh
uv sync
createdb code0; createdb code0_test        # once
uv run alembic upgrade head
uv run alembic current                       # → 0001_initial (head)
cp .env.example .env                         # optional; every variable has a local default
```

## Run

```sh
CODE0_DEV_LOGIN=1 uv run python -m code0
```

Open http://127.0.0.1:8001/ → **Dev sign-in** (pick a role; `editor` can start builds) → type an idea →
answer the question cards → watch the build timeline → open the demo at `/apps/<build_id>/`.
Health check: http://127.0.0.1:8001/healthz → `{"ok": true, "db": "ok", "claude_bin": true}`.

**Dev sign-in is a local-only stub** for Zer0 sign-in: it works only with `CODE0_ENV=local` (the default)
and `CODE0_DEV_LOGIN=1`; code0 refuses to start with it in any other environment. Real Zer0 OIDC sign-in
is enabled by setting `CODE0_ZER0_ISSUER` + `CODE0_ZER0_CLIENT_SECRET` (client id `code0`).
Builds use the logged-in `claude` CLI (your Claude Pro login); no API key is used.

## Test

```sh
uv run pytest -q                              # unit + integration: fake CLI, real Postgres (code0_test)
CODE0_REAL_CLAUDE=1 uv run pytest -q          # + small real-CLI tests (uses Pro quota)
uv run python scripts/spike_cli.py            # scaffold CLI spike: four "SPIKE … PASS" lines (~90 s)
```

Tests never read `.env`; they need the `code0_test` database (its name must end in `_test` — the
suite drops and recreates its `public` schema).

## Deploy (Phase 2, Google Cloud)

One image runs the Cloud Run service and the per-build Cloud Run Job. Runbook, human-only steps
(Claude token, Zer0 client registration), costs, rollback and teardown:
[`deploy/README.md`](deploy/README.md).

```sh
deploy/deploy.sh            # dry run (default): prints every gcloud command, runs none
deploy/deploy.sh --apply    # really deploy (idempotent)
uv run pytest tests/unit/deploy -q
```

## Layout

`src/code0/` — `main.py` (app factory), `config.py`, `logging.py`, `errors.py`, `events.py`
(highlight log), `questions.py` (question cards), `db/` (models + Alembic), `storage/`, `claude/`
(the only code that spawns the CLI), `askbridge/` (MCP `ask_user` server, spike mode only so far),
`auth/sessions.py`, `intake/schema.py`, `prompts/intake.md`.

Added in Phase 1 (in the scaffold they are stub routers or not present yet): the sign-in routes in
`auth/`, the rest of `intake/`, `builds/`, `worker/`, `demos/`, `web/` and the other `prompts/`.
See `spec/architecture.md` → Layout.
