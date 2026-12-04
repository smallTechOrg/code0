# Architecture — code0

## System Overview

code0 is one Python web service plus one worker entrypoint, sharing one package (`src/code0/`) and one
Postgres database.

- **Service** (`uv run python -m code0`): serves the UI (static pages), the JSON + SSE API, the internal
  ask-bridge API, Zer0 sign-in, and the public demos at `/apps/<build_id>/`. It runs the intake rounds
  (short `claude -p` calls) and three background loops: the **dispatcher** (one build at a time per tenant,
  worker watchdog), the **intake loop** (advances intake when a card is answered or times out), and the
  **demo reaper** (stops idle demos).
- **Worker** (`python -m code0.worker run <build_id>`, or `python -m code0 worker run <build_id>` — the
  container form): drives one build — the long headless Claude Code
  session with the harness — turns its stream into highlights, checkpoints the repo, handles usage-limit
  pauses, verifies the demo, and records the outcome. Phase 1: a local subprocess started by
  `LocalRunner`. Phase 2: a Cloud Run Job execution started by `CloudRunJobRunner` (same entrypoint).
- **Ask bridge** (`python -m code0.askbridge`): a stdio MCP server launched by the Claude CLI inside the
  worker's session; exposes `ask_user` and relays it to the service's internal API (spec/agent.md §5).
- **Storage**: `LocalBucket` (`data/bucket/`) in Phase 1, `GcsBucket` in Phase 2 — raw stream logs and
  repo bundles.

The service and worker never share memory: they meet only in Postgres (records, events with monotonic
`seq`) and storage. The UI reads events through SSE backed by a 1-second DB poll, so it works the same
whether the worker is a local process or a cloud job.

## Components

| Component | Module | Responsibility |
|---|---|---|
| App factory | `main.py` | `create_app()`: logging, error handlers, request-log middleware, routers, lifespan starting each slice's `start(app)`/`stop(app)` |
| Config | `config.py` | `Settings` (env prefix `CODE0_`, `.env`), validation (dev login only in local), `get_settings()` / `reset_settings()` |
| DB | `db/engine.py`, `db/models.py`, `db/migrations/` | engine + `session_scope()` (reset seam for tests), ORM models for all tables in spec/data.md, Alembic |
| Event log | `events.py` | `append(session, build_id, kind, title, detail) -> Event` (row-locks the build, `last_seq+1`), `since(session, build_id, seq, limit)`; logs `event=highlight` when the appending transaction commits |
| Question cards | `questions.py` | create card, validate answers against options, `answer()`, `assume_defaults()`, `cancel_pending()`; pure validation helpers |
| Storage | `storage/base.py`, `storage/local.py`, `storage/gcs.py` | `Storage` protocol + `validate_key`; `LocalBucket`; `GcsBucket` (see "Storage on GCS"); `get_storage()` selects by `CODE0_STORAGE` |
| Claude CLI layer | `claude/cli.py`, `claude/limits.py`, `claude/credentials.py` | the only place that spawns `claude`: argv builders per call kind, env hygiene, `run_json()` (intake), `run_stream()` (build, line callback, cancel hook, process group), `event=claude_call` logging; limit detection + reset parsing; per-tenant credential seam |
| Auth | `auth/sessions.py` (scaffold), `auth/oidc.py`, `auth/dev_login.py`, `auth/routes.py` (1A) | sessions + `require_role()` dependency + CSRF check; Zer0 OIDC client; dev login |
| Intake | `intake/service.py`, `intake/schema.py`, `intake/loop.py`, `intake/routes.py` | create build, render prompt, run round, validate/repair, create cards, write brief, queue |
| Builds API + queue | `builds/routes.py`, `builds/internal_routes.py`, `builds/queue.py`, `builds/runner.py`, `builds/runner_cloudrun.py`, `builds/timers.py` | list/detail/SSE/answer/cancel/Claude status; bridge endpoints + worker finished nudge; dispatcher + watchdog; `BuildRunner` + `LocalRunner` + `CloudRunJobRunner`; timers |
| Worker | `worker/__main__.py`, `worker/session.py`, `worker/highlights.py`, `worker/checkpoint.py`, `worker/claude_session.py`, `worker/failures.py`, `worker/workspace.py`, `worker/token.py` | spec/agent.md §4–8 (resume from checkpoint: §4.6) |
| Ask bridge | `askbridge/__main__.py` | MCP stdio server, HTTP mode (real) and spike mode |
| Demos | `demos/manifest.py`, `demos/launcher.py`, `demos/manager.py`, `demos/proxy.py`, `demos/routes.py` | manifest validation; install/start/verify; on-demand registry with LRU + idle reaper; streaming reverse proxy |
| Web | `web/routes.py`, `web/static/` | pages `/login`, `/`, `/b/{id}`; static assets |
| Prompts | `prompts/*.md` | intake, intake_repair, build, resume_after_limit, resume_from_checkpoint, repair_demo (spec/agent.md) |

## Interfaces (fixed — slices code against these)

```python
# storage/base.py
class Storage(Protocol):
    def append_log(self, build_id: str, line: str) -> None: ...        # raw stream line, newline added
    def flush_log(self, build_id: str | None = None) -> None: ...       # make buffered lines durable (local: no-op)
    def read_log(self, build_id: str) -> bytes: ...                    # whole raw log, all chunks in order
    def put_file(self, key: str, src: Path) -> None: ...
    def get_file(self, key: str, dest: Path) -> bool: ...                # False if missing
    def put_bytes(self, key: str, data: bytes) -> None: ...
    def get_bytes(self, key: str) -> bytes | None: ...
    def exists(self, key: str) -> bool: ...

# builds/runner.py
class BuildRunner(Protocol):
    def start(self, build_id: str, env: dict[str, str]) -> str: ...      # returns runner_ref, e.g. "local:12345"
    def is_alive(self, runner_ref: str) -> bool: ...
    def stop(self, runner_ref: str) -> None: ...                        # SIGTERM group, SIGKILL after 5 s
# LocalRunner: Popen(shlex.split(CODE0_WORKER_CMD) + ["run", build_id], start_new_session=True,
#   stdout/stderr → {CODE0_DATA_DIR}/logs/worker-<id>.log). Default CODE0_WORKER_CMD = "<sys.executable> -m code0.worker".
# CloudRunJobRunner (builds/runner_cloudrun.py, CODE0_RUNNER=cloudrun): Jobs API v2 jobs.run, see "Runner on Cloud Run".
#   runner_ref = "cloudrun:projects/<p>/locations/<r>/jobs/<job>/executions/<execution>".

# claude/credentials.py
class ClaudeCredentialProvider(Protocol):
    def env_for(self, tenant: str) -> dict[str, str]: ...                # OwnerLoginProvider in Phase 1

# demos/launcher.py   (S0 writes the stub; 1E implements; 1B calls verify_snapshot)
@dataclass
class VerifyResult: ok: bool; reason: str | None; log_tail: str
def verify_snapshot(build_id: str, storage: Storage) -> VerifyResult: ...   # from repo.bundle: clone to temp, install, start on a free port, GET health_path and "/", stop
@dataclass
class DemoProcess: build_id: str; port: int; popen: subprocess.Popen; dir: Path
def prepare(build_id: str, storage: Storage, dest: Path) -> Manifest: ...    # clone bundle + `uv sync --frozen`
def start(build_id: str, dir: Path, manifest: Manifest, port: int) -> DemoProcess: ...
def wait_healthy(proc: DemoProcess, manifest: Manifest, timeout_s: float = 60) -> bool: ...
def log_tail(proc: DemoProcess, lines: int = 20) -> str: ...
```

Demo launch commands (env scrubbed to `PATH`, `HOME`, `LANG`, `UV_CACHE_DIR` plus `ROOT_PATH`,
`BASE_PATH`, `DATA_DIR=<dir>/data`, `PORT`; no `CODE0_*`, no tokens):
- asgi: `uv run --frozen --with "uvicorn>=0.30" uvicorn <app> --host 127.0.0.1 --port <P> --root-path /apps/<id>`
- wsgi: `uv run --frozen --with "gunicorn>=22" gunicorn <app> --bind 127.0.0.1:<P>` with `SCRIPT_NAME=/apps/<id>`
Path forwarding depends on the kind (`demos.launcher.upstream_path`): **asgi** → the proxy strips
`/apps/<id>` and forwards the rest, because uvicorn `--root-path` itself prepends the root path to
`scope["path"]` (forwarding the full path double-prefixes → 404); **wsgi** → the **full** path, because
gunicorn requires `PATH_INFO` to start with `SCRIPT_NAME` and strips it itself. Either way the MVP sees
`root_path`/`SCRIPT_NAME` = `/apps/<id>` and full request paths under it, so `url_for` and relative URLs
resolve under the base path. The proxy strips hop-by-hop headers, `Authorization`, `X-CSRF-Token` and
every `code0_*` cookie, keeps the original `Host`, sets `X-Forwarded-For`, `X-Forwarded-Prefix`,
`X-Forwarded-Proto`, `X-Forwarded-Host`, and streams both bodies. Responses: `Set-Cookie` is re-scoped
to `Path=/apps/<id>/…` (no `Domain`; `code0_*` names dropped), `Location` pointing at the upstream or
outside the base path is rewritten under it, `Clear-Site-Data` and `Service-Worker-Allowed` are dropped.

> Resolved (slice 1E fixture tests, uvicorn 0.3x / gunicorn 2x): the earlier assumption "forward the full
> path for both" held for gunicorn only; uvicorn double-prefixed, so ASGI demos get the stripped path.

## Data Flow — primary journey

1. Browser → `/auth/dev` (local) or Zer0 OIDC → `code0_session` cookie.
2. `POST /api/builds {idea}` → `builds` row (`intake`) → background task `intake.service.run_round(build, 1)` → `claude/cli.run_json` → `IntakeReply` → `question_cards` row + `intake_round` event.
3. Browser on `/b/<id>` opens `GET /api/builds/<id>/events` (SSE) → renders card → `POST …/questions/<card>/answer`.
4. Intake loop (1 s tick) sees the answered (or deadline-passed → assumed) card, marks it consumed, runs the next round → … → `BriefReply` → `builds.brief`, status `queued`, `brief_ready` event.
5. Dispatcher (2 s tick) finds no build holding the tenant slot → claims the oldest `queued` (`FOR UPDATE SKIP LOCKED`) → `running`, bridge token → `LocalRunner.start`.
6. Worker: workspace + `.code0/mcp.json` → `claude -p` stream → each line → storage log, limit detector, highlight extractor → `events` (+ bundle on commit).
7. `ask_user` → bridge → `POST /internal/builds/<id>/questions` → card + `needs_you` → person answers (step 3) → bridge poll returns answers → tool result.
8. `result` success → manifest check → bundle → `demos.launcher.verify_snapshot` → `demo_status=ready`, `succeeded`, `demo_ready` event.
9. Anyone → `/apps/<id>/` → `demos.manager` prepares + starts the MVP on demand → proxied.

## Stack

| Choice | Rationale |
|---|---|
| Python ≥3.12, uv | **Binding** (intake). One interpreter for service, worker, bridge, and the MVPs it builds. |
| FastAPI + uvicorn | **Binding**. Async where it matters (SSE, reverse proxy, background loops). |
| Postgres 17 (local: `code0` / `code0_test` on `/tmp:5432`; cloud: Cloud SQL `ai-agent-db`, database `code0`) | **Binding**. Never SQLite for code0's own data. The local server is Postgres 14.20, so code and migrations use nothing newer than 14 (no `MERGE`, `NULLS NOT DISTINCT`, SQL/JSON constructors). |
| SQLAlchemy 2.0 ORM (sync) + psycopg 3 (`psycopg[binary]`) + Alembic | **Binding** (SQLAlchemy + Alembic). Sync sessions keep the worker a plain process and models shared; async endpoints call DB through `run_in_threadpool`. > **Assumed:** sync over async SQLAlchemy — fewer moving parts, DB load is tiny. |
| pydantic v2 + pydantic-settings | typed config and the intake/ask_user/manifest schemas with clear validation errors fed back to Claude. |
| `claude` CLI (Node, installed globally; `CODE0_CLAUDE_BIN`) | **Binding**: Pro subscription, no API key; the harness plugin runs inside it. |
| `mcp` Python SDK (stdio server) | ask_user bridge (spec/agent.md §5). |
| httpx | Zer0 discovery/JWKS/token calls; streaming reverse proxy for demos; bridge → service. |
| PyJWT[crypto] | RS256 ID-token verification against Zer0 JWKS (identity contract). |
| itsdangerous | signed, short-lived `code0_login` cookie holding state/nonce/PKCE verifier — no login-state table. |
| Frontend: zero-build vanilla JS (ES modules) + one CSS file, served by FastAPI `StaticFiles` | > **Assumed:** three simple screens, no client routing or component reuse at scale → no build pipeline. EventSource gives auto-reconnect with `Last-Event-ID`. |
| SSE (not WebSocket) for the timeline | one-way, auto-resume by seq built into the browser, passes through Cloud Run. |
| DB polling (1 s) for SSE fan-out (not LISTEN/NOTIFY, not in-memory) | writers live in another process/container; polling by `seq` is trivially gap-free; cost negligible at team scale. |
| Demo = subprocess + reverse proxy (not in-process ASGI mount) | MVP deps isolated in their own venv; a crashing or hanging MVP can't take code0 down; killable; same model in Cloud Run. |
| Playwright (Python, dev dependency) | headless-browser e2e — the primary journey is JS-driven. |
| Dev port 8001 (`CODE0_PORT`) | avoids 8000; internal URL for the bridge defaults to `http://127.0.0.1:<port>`. |
| Phase 2: Cloud Run service + Cloud Run Job (same image), GCS bucket `code0-builds-ai-agent-boilerplate0`, Secret Manager, project `ai-agent-boilerplate0`, `us-central1` | from the brief; the `BuildRunner`/`Storage` interfaces make it a swap. |

## Layout

```
pyproject.toml            # name "code0"; main deps incl. psycopg[binary], alembic, sqlalchemy, mcp; dev group: pytest, pytest-asyncio, playwright
uv.lock
alembic.ini               # script_location = src/code0/db/migrations; URL from CODE0_DATABASE_URL
.env.example
README.md
spec/                     # this spec
scripts/
  spike_cli.py            # scaffold-gate CLI spike (spec/roadmap.md)
deploy/                   # 2D: Dockerfile (one image), deploy.sh (dry-run default), cloudbuild.yaml, README.md (runbook)
.dockerignore  .gcloudignore   # 2D: keep .env, data/, .venv/, .claude/ out of the image and the Cloud Build upload
src/code0/
  __init__.py
  __main__.py             # uvicorn.run("code0.main:app", host=CODE0_HOST, port=CODE0_PORT)
  main.py                 # create_app(), app
  config.py
  logging.py              # REUSED from ontheroad/logging.py (JsonFormatter, RequestLoggingMiddleware minus the request_errors audit)
  errors.py               # AppError(code, message, status, detail) + handlers → error envelope
  events.py               # REUSED design of ontheroad/sessions/store.py append/events_since (seq under lock), ported to Postgres row lock
  questions.py
  db/
    __init__.py
    engine.py
    models.py
    migrations/
      env.py
      script.py.mako
      versions/0001_initial.py
  storage/
    __init__.py           # get_storage()
    base.py
    local.py
    gcs.py                # GcsBucket (Phase 2)
  claude/
    __init__.py
    cli.py
    limits.py
    credentials.py
  auth/
    __init__.py
    sessions.py           # S0
    oidc.py               # 1A
    dev_login.py          # 1A
    routes.py             # 1A (S0 stub)
  intake/                 # 1C
    __init__.py
    schema.py
    service.py
    loop.py
    routes.py             # (S0 stub)
  builds/                 # 1D
    __init__.py
    routes.py             # (S0 stub)
    internal_routes.py
    queue.py
    runner.py
    runner_cloudrun.py    # CloudRunJobRunner (Phase 2, slice 2B)
    timers.py
  worker/                 # 1B
    __init__.py
    __main__.py           # `python -m code0.worker run <build_id>`
    session.py
    highlights.py
    checkpoint.py
    failures.py
    workspace.py
    token.py              # 2B: mint_build_token (cloudrun), notify_finished (dispatch-next nudge)
  askbridge/
    __init__.py
    __main__.py           # S0 spike mode; 1B adds HTTP mode
  demos/                  # 1E
    __init__.py
    manifest.py
    launcher.py           # (S0 stub with the signatures above)
    manager.py
    proxy.py              # REUSED core of ontheroad/preview/proxy.py (hop-by-hop stripping, streaming) without token auth
    routes.py             # (S0 stub)
  web/                    # 1F
    __init__.py
    routes.py             # (S0 stub)
    static/
      login.html  index.html  build.html
      app.css
      app.js              # shared: api() with CSRF + 401 redirect, formatting, timers
      home.js  build.js
  prompts/
    intake.md  intake_repair.md  build.md  resume_after_limit.md  resume_from_checkpoint.md  repair_demo.md
tests/
  conftest.py             # S0: test DB, truncation, app client, session fixtures, fake CLI fixture
  fixtures/
    fake_claude.py        # S0
    fake_issuer.py        # 1A
    stub_worker.py        # 1D
    streams/              # *.jsonl stream fixtures (spike_* from S0; build_* from 1B)
    intake/               # *.json intake replies (spike_round.json from S0; others 1C)
    mvp_fastapi/  mvp_flask/   # 1E: tiny MVP repos with code0.json + uv.lock
  unit/<area>/            # core (S0), auth, intake, builds, worker, demos
  integration/<area>/
  e2e/
    test_ui_fake.py       # 1F
    test_real_build.py    # 1F (real CLI; CODE0_REAL_E2E=1); 2D: CODE0_E2E_BASE_URL → the deployed service
data/                     # gitignored: bucket/, workspaces/, demos/, logs/, tmp/
```

**Reused from the old `ontheroad` package** (ported into `code0`, then the old file deleted):
`logging.py` (JSON formatter + request middleware), the event-log design (monotonic per-parent `seq`
assigned in one locked append; backfill `since_seq` then live — now SSE with `Last-Event-ID`), the
streaming reverse-proxy core from `preview/proxy.py`, the env-driven settings pattern from `config.py`
(now pydantic-settings).

**Deleted** (old On The Road product, removed by the scaffold slice): `src/ontheroad/**` (Hermes ACP
and echo adapters, approvals, usage metering + rollup, PTY terminal websocket, files/diff router, preview
screenshot, session manager, token auth, SQL-file migrations, aiosqlite store, old PWA `static/`),
`frontend/**` (React + xterm.js app), root `package.json` / `package-lock.json`, `docker-compose.yml`,
`Dockerfile` (rewritten in Phase 2 under `deploy/`), `deploy/gcp-vm.md`, the old `tests/**`, and the old
spec capability files listed in `spec/capabilities/index.md`.

## Configuration (`.env.example` documents every variable)

| Variable | Default | Purpose |
|---|---|---|
| `CODE0_ENV` | `local` | `local` \| `production` |
| `CODE0_HOST` / `CODE0_PORT` | `127.0.0.1` / `8001` | bind |
| `CODE0_PUBLIC_URL` | `http://localhost:8001` | redirect URI base, demo links |
| `CODE0_INTERNAL_URL` | `http://127.0.0.1:${CODE0_PORT}` | what the ask bridge and the worker's finished nudge call (cloud job: the service URL) |
| `CODE0_DATABASE_URL` | `postgresql+psycopg://sai@/code0?host=/tmp` | |
| `CODE0_TEST_DATABASE_URL` | `postgresql+psycopg://sai@/code0_test?host=/tmp` | tests only |
| `CODE0_SESSION_SECRET` | required in production (≥ 32 chars) **for the web service only** — the build worker (`python -m code0 worker …`) and the migrate job (`alembic …`) declare their process role in code (`code0.config.set_process_role` / `as_process_role`, never from env) and run without it; local generates an ephemeral per-process secret with a warning | signs `code0_login` cookie |
| `CODE0_ZER0_ISSUER` | unset (Zer0 sign-in off) | e.g. `http://localhost:8090` |
| `CODE0_ZER0_CLIENT_ID` | `code0` | |
| `CODE0_ZER0_CLIENT_SECRET` | — | secret |
| `CODE0_ZER0_TENANT` | `smalltech` | |
| `CODE0_DEV_LOGIN` | `0` | `1` allowed only with `CODE0_ENV=local` |
| `CODE0_CLAUDE_BIN` | `claude` | command string (shlex-split), e.g. a fake CLI in tests |
| `CLAUDE_CODE_OAUTH_TOKEN` | unset locally | owner's `claude setup-token` value (cloud) |
| `CODE0_INTAKE_MODEL` | `sonnet` | |
| `CODE0_BUILD_MODEL` | empty (CLI default) | |
| `CODE0_HARNESS_MODE` / `CODE0_HARNESS_DIR` | `slash` / unset (auto-discovered from `~/.claude/plugins/installed_plugins.json`) | spec/agent.md §4.3, §9 (passed as `--plugin-dir`) |
| `CODE0_INTAKE_MIN_ROUNDS` / `CODE0_INTAKE_MAX_ROUNDS` | `3` / `6` | |
| `CODE0_ANSWER_TIMEOUT_MIN` | `30` | needs-you timeout (float minutes) |
| `CODE0_BUILD_MAX_HOURS` | `6` | active-time cap |
| `CODE0_TZ` | machine zone | reset-time parsing fallback |
| `CODE0_DATA_DIR` | `./data` | bucket, workspaces, demos, logs |
| `CODE0_STORAGE` / `CODE0_GCS_BUCKET` | `local` / unset | `gcs` → `GcsBucket(CODE0_GCS_BUCKET)` (bucket required; ADC credentials) |
| `CODE0_RUNNER` | `local` | `local` \| `cloudrun` → `CloudRunJobRunner` |
| `CODE0_GCP_PROJECT` / `CODE0_GCP_REGION` / `CODE0_JOB_NAME` | unset / `us-central1` / `code0-worker` | the Cloud Run Job each build executes; project required with `cloudrun` (refuses to start otherwise) |
| `CODE0_JOB_TIMEOUT_S` | `86400` | per-execution task timeout override (600–604800 s); covers the 6 h active cap plus usage-limit pauses |
| `CODE0_WORKER_CMD` | `<python> -m code0.worker` | tests point it at `tests/fixtures/stub_worker.py` |
| `CODE0_UV_BIN` | `uv` | used to install/start demos |
| `CODE0_DEMO_MAX_RUNNING` / `CODE0_DEMO_IDLE_MIN` | `3` / `15` | |
| `CODE0_LOG_LEVEL` | `INFO` | |
| `CODE0_REAL_CLAUDE` / `CODE0_REAL_E2E` | `0` / `0` | enable real-CLI tests |

### Storage on GCS (`storage/gcs.py`, slice 2A)

- **Selection:** `CODE0_STORAGE=gcs` + `CODE0_GCS_BUCKET=<name>` (missing bucket → `StorageError` at
  `get_storage()`). The `google.cloud.storage.Client()` is created lazily with Application Default
  Credentials (Cloud Run service account; `gcloud auth application-default login` locally) — no key files.
  The SA needs object create/get/list/delete on the bucket (`roles/storage.objectAdmin`); the client's
  background bucket-metadata lookup (`storage.buckets.get`) is optional and degrades silently on 403.
- **Keys:** identical layout and validation (`validate_key`) to `LocalBucket`.
- **Writes:** single uploads are atomic on GCS. `repo.bundle`/`state.json` have one writer (the build's
  worker) and are overwritten unconditionally; stream chunks are create-only (`if_generation_match=0`).
- **Append on immutable objects:** lines buffer in memory per build and flush as numbered chunks
  `builds/<id>/stream/<n>.jsonl` when the buffer reaches 256 KiB, when its oldest line is 5 s old (on the
  next append or via a background flusher thread), and on `flush_log()` (the worker calls it when the
  session ends). A new process lists the prefix once and continues after the highest chunk; a 412 on a
  chunk means another writer owns that number, so we move on instead of overwriting. `read_log`
  concatenates chunks in numeric order. Chosen over `compose` (rewrite per append, 32-source cap).
  A hard kill can lose at most ~5 s of raw log lines (never events, bundles, or state).
  Uploads never run while holding the buffer lock (appenders never wait on the network; an append that
  finds an upload in flight just buffers). After a failed flush the buffer backs off (1 s, 2 s, … ≤ 60 s):
  appends keep buffering without retrying the upload on every line; `flush_log()` still tries at once.
  The buffer is bounded at 8 MiB per build: beyond it the oldest lines are dropped and counted
  (`stream_log_lines_dropped` log line). (slice 2C hardening)
- **Retries/timeouts:** every call passes google-api-core's `DEFAULT_RETRY` (exponential backoff on
  408/429/5xx/connection errors — also for the unconditional overwrites, which are idempotent) and a
  per-request timeout (60 s; 600 s for bundle up/download). Failures surface as `StorageError` (an
  `OSError`), so the worker's existing handling applies (3 checkpoint tries → `storage_error`; a failed
  log flush is logged and the build continues, the lines stay buffered for the next flush).
- **Tests:** the Storage contract suite (`tests/unit/storage/test_storage_contract.py`) runs against
  both backends; GCS runs the real client against `tests/fixtures/fake_gcs.py`, an in-process HTTP fake
  of the JSON API (multipart + resumable upload, media download, list paging, delete, 412/404, fault
  injection).

### Runner on Cloud Run (`builds/runner_cloudrun.py`, slice 2B)

- **Entrypoint contract (2D Dockerfile):** one image, `ENTRYPOINT ["python", "-m", "code0"]` (the project
  venv on `PATH`, e.g. `uv sync --frozen --no-dev` then `ENV PATH=/app/.venv/bin:$PATH`; no `CMD`). No args →
  the web service (Cloud Run service). `worker run <build_id>` → the build worker (same as
  `python -m code0.worker run <build_id>`); anything else → usage on stderr, exit 2. The job is created
  with no args of its own; every execution gets them from the override.
- **start:** `JobsClient.run_job(RunJobRequest(name=projects/<CODE0_GCP_PROJECT>/locations/<CODE0_GCP_REGION>/jobs/<CODE0_JOB_NAME>,
  overrides={container_overrides: [{args: ["worker", "run", <id>], env: [CODE0_BUILD_TOKEN_SOURCE=mint, …]}],
  task_count: 1, timeout: CODE0_JOB_TIMEOUT_S}))`; the operation is not awaited; its metadata's execution
  name becomes `runner_ref`. Retried only on `ServiceUnavailable` (`run` is not idempotent); other errors →
  `RunnerError` → build `failed internal`. The job should be deployed with `maxRetries=0` (a retried task
  would be a second worker; resume is 2C's explicit new execution — the dispatcher re-queues the
  interrupted build and its next dispatch is a fresh `jobs.run`, spec/agent.md §4.6).
- **Token passing:** the raw bridge token is **not** sent in the overrides — they are stored on the
  Execution resource, readable by anyone with `run.executions.get` (project viewers) and shown in the
  console. The worker mints its own token at start (`worker/token.py`: 32 random bytes; SHA-256 written to
  `builds.bridge_token_hash` only while the build holds the slot **and** `builds.runner_ref` is unset or
  names this execution — Cloud Run sets `CLOUD_RUN_EXECUTION` (the short execution name) in the container,
  matched against the `…/executions/<name>` suffix; locally `local:<pid>`). A refused mint exits the
  worker with status 1 without touching the build, so a stray duplicate execution can't take a build
  over; the dispatcher writes the new execution's `runner_ref` right after `jobs.run` returns (only over
  an unset value), before the container is up. > **Assumed:** the worker already holds
  the DB credentials, so self-minting widens nothing and needs no extra infra; rejected alternatives: env
  override (exposed), a Secret Manager secret per build (extra infra + IAM per build).
- **is_alive:** `ExecutionsClient.get_execution`: alive while `completion_time` is unset (pending/running);
  completed/failed/cancelled or `NotFound` → dead; transient failure after retries → alive (unknown; the
  heartbeat watchdog still fails a dead build after 3 min); `PermissionDenied`/`Unauthenticated` (a
  missing `run.executions.get` grant) → also unknown, but logged `cloudrun_liveness_denied` at ERROR once
  per execution so the misconfiguration is visible, never masked. Cached 10 s (finished: 5 min) in an LRU
  bounded at 256 executions.
  **stop:** `cancel_execution` (not awaited); not-found/already-finished ignored, other errors logged.
  Recovery at service start and the watchdog use exactly these calls with cloudrun refs.
- **Dispatch next without a live service:** on a terminal outcome the worker `POST`s
  `{CODE0_INTERNAL_URL}/internal/builds/<id>/finished` with its bearer token (spec/api.md); the request
  wakes a scaled-to-zero service, whose startup `recover()` plus the endpoint's `dispatch_next()` start the
  next queued build. Failure is logged only; the 2 s tick (while any instance is up) is the fallback.
  The endpoint answers `{"started": <count>}` — never build ids (they may belong to other tenants).
- **Resume after interruption (slice 2C):** a dead execution (`is_alive` False) or a stale heartbeat
  (> 3 min; the execution is cancelled first) on a build that has a checkpoint in storage and
  `resume_attempts` < 2 → the build goes back to `queued` and the next dispatch starts a new execution,
  whose worker restores `repo.bundle` + `claude-session.tar.gz` into a fresh workspace at the same path
  (`{CODE0_DATA_DIR}/workspaces/<id>/`, so the encoded `~/.claude/projects/<cwd>` dir matches) and runs
  `claude --resume <session_id>` (spec/agent.md §4.6). Otherwise `failed interrupted`.
- **Credentials/timeouts:** ADC only; clients created lazily (no network on import/construction); 30 s
  per request; `get`/`cancel` retry 429/500/503/504 with exponential backoff up to 60 s.

## Conventions

- **Naming:** modules `snake_case`; ORM classes singular `CamelCase` (`Build`, `QuestionCard`), tables plural `snake_case`; build ids `b_xxxxxxxxxx`; event kinds and statuses lower `snake_case` strings (spec/data.md), defined once as `StrEnum`s in `db/models.py`.
- **Error envelope** at every API boundary: `{"error": {"code": "<snake_case>", "message": "<plain English>", "detail": {}}}`. Codes: `unauthenticated` 401, `forbidden` 403, `csrf` 403, `not_found` 404, `method_not_allowed` 405, `conflict` 409, `validation` 422, `demo_starting` 503, `internal` 500 (never a stack trace). HTML routes render a plain error page instead.
- **Logging:** one JSON object per line to stdout: `ts`, `level`, `event`, plus fields. Required events: `request` (method, path, status, latency_ms), `claude_call` (spec/agent.md §10), `highlight`, `limit`, `dispatch` (build_id, action), `demo` (build_id, action, port, ms), `auth` (sub, tenant, decision). Never log tokens, cookies, prompts, or raw stream lines.
- **Settings/singletons** expose reset seams: `reset_settings()`, `db.engine.reset_engine()`, `storage.reset_storage()`.
- **Time:** `datetime.now(UTC)` only via `code0.db.models.utcnow()` (monkeypatchable).
- **Subprocesses:** always argv lists, never `shell=True`; every long-lived child in its own process group.
- **Tests:**
  - `tests/unit` — pure functions (highlight rules, limit parser, timers, schema validation, argv/env builders) and DB-backed services; `tests/integration` — HTTP via `httpx.AsyncClient(ASGITransport)` and real subprocesses (worker, bridge, fake CLI, fixture MVPs); `tests/e2e` — live server + Playwright.
  - Real Postgres only: `CODE0_TEST_DATABASE_URL` must point at a database whose name ends in `_test` (conftest refuses otherwise). Session start: drop + recreate schema `public`, `alembic upgrade head`. Each test: `TRUNCATE … RESTART IDENTITY CASCADE` on all tables (cross-process safe).
  - Fake CLI: `CODE0_CLAUDE_BIN="<sys.executable> tests/fixtures/fake_claude.py"`, scenario via `FAKE_CLAUDE_SCENARIO` (a `.json` reply file, a directory of `round_<n>.json`, or a `.jsonl` stream with directives `{"_sleep": s}`, `{"_exit": n}`, `{"_ask_user": {…tool input…}}` — the last spawns the bridge from `--mcp-config` and calls the real tool over MCP stdio, printing matching `tool_use`/`tool_result` lines), `FAKE_CLAUDE_SCENARIO_RESUME` used when `--resume` is passed, and `FAKE_CLAUDE_RECORD=<file>` appending `{"argv": [...], "stdin": "..."}` per call. With `CLAUDE_CONFIG_DIR` set (the test conftest points it at a per-test tmp dir, so tests never touch the real `~/.claude`) the fake keeps a session transcript at `$CLAUDE_CONFIG_DIR/projects/<encoded cwd>/<session_id>.jsonl` like the real CLI and refuses `--resume <id>` (exit 1, no `init`) when that transcript is missing for the cwd.
  - Real-CLI tests are skipped unless `CODE0_REAL_CLAUDE=1` (and `CODE0_REAL_E2E=1` for the long build); a gate that lists the flag is BLOCKED if they skip.
  - `pytest.ini_options`: `addopts = "--import-mode=importlib"` (same-named test files in different `tests/<tier>/<area>/` dirs, no `__init__.py`), `asyncio_mode = "auto"`, `testpaths = ["tests"]`, timeout per test 120 s except e2e.

## Security notes

- The build session runs with `--permission-mode bypassPermissions` in its workspace. Locally that means
  the owner's user permissions on this Mac. > **Assumed:** acceptable for Phase 1 (owner-operated,
  team-internal); Phase 2 runs builds inside a Cloud Run Job container.
- Demos run generated code. They get a scrubbed env (no secrets, no `CODE0_*`) and bind to 127.0.0.1.
  > **Assumed:** in Phase 2 they run inside the code0 service container with the same scrubbing; moving
  them to a separate sandboxed service is a later hardening item.
- The bridge token is per build, random 32 bytes, stored hashed, valid only while the build is non-terminal.
- **What a Cloud Run build session can reach (Phase 2).** The Claude session runs `bypassPermissions` as
  the same uid as the worker in the `code0-worker` container. Scrubbing `CODE0_*` from the CLI's env does
  **not** contain it there: it can read the worker's `/proc/<pid>/environ`, and it can call the metadata
  server for the job SA's access token and read whatever that SA can. Precisely:
  - `CLAUDE_CODE_OAUTH_TOKEN` — inherent: the CLI itself needs it. (The tenant's own Claude login.)
  - `code0-database-url` → **full read/write on the `code0` database** (every tenant's builds, users,
    questions, events, bridge-token hashes) — via the worker's env or via Secret Manager with the job SA.
  - **All objects in the GCS bucket** (`roles/storage.objectAdmin` on the bucket): every build's raw
    stream logs, repo bundles, Claude session snapshots and demo snapshots — read, overwrite, delete.
  - The **job SA's token** (metadata server) — limited to the above: the two secrets and the bucket. It
    holds no `run.*`, no Cloud SQL IAM and no project-wide role; `CODE0_SESSION_SECRET` and the Zer0
    client secret are not mounted in the job and not readable by its SA, so a session cannot forge logins.
  - Network: the service's public URL and the VPC's private ranges (incl. the Cloud SQL private IP).
  > **ACCEPTED RISK — PENDING explicit owner acceptance:** for the single-tenant smallTech deployment
  > (every build is started by a smallTech member, with smallTech's own Claude login, on code the team
  > asked for), a build session's access to the database and the whole bucket is accepted. It is **not**
  > acceptable once tenants are separate parties.
  >
  > **Planned structural fix — prerequisite for per-tenant Claude logins (Phase 4):** the worker holds
  > **no DB credentials** (no `CODE0_DATABASE_URL`, no DB secret on the job SA) and talks only to the
  > service's internal API with its per-build bridge token (heartbeat, events, questions, status,
  > checkpoint registration — the token mint moves into the service at dispatch); bucket access is scoped
  > per build (service-issued signed URLs for that build's prefix, or short-lived per-build-prefix
  > credentials), and the job SA keeps no bucket-wide role. Until then the job may only run one tenant's
  > builds.
- Demo responses are served on the same origin as code0: the proxy never forwards `code0_session`, and
  code0's cookies are `Path=/` but `HttpOnly`; state-changing code0 APIs require the CSRF header, so a demo
  page's scripts cannot act as the user. > **Assumed:** same-origin demos are acceptable for an internal tool.

## Phase 2 deployment notes

- One image (Python + uv, Node + `@anthropic-ai/claude-code`, git, harness plugin baked in) serves both
  the service (`python -m code0`) and the job (`python -m code0 worker run <id>` via the execution's args
  override; see "Runner on Cloud Run").
- Scale-to-zero: the dispatcher only runs while an instance is up, so the worker calls
  `POST /internal/builds/<id>/finished` on finish (slice 2B) and the service dispatches on every API hit; intake/answer deadlines
  are also checked on each request to `/api/builds*`.
- The job reaches the service at `CODE0_INTERNAL_URL` (the service URL) for the ask bridge.

### Deploy (`deploy/`, slice 2D) — runbook and costs in `deploy/README.md`

- **Image (`deploy/Dockerfile`, context = repo root):** pinned `python:3.12.16-slim-bookworm`; Node 22 LTS
  copied from pinned `node:22.23.5-bookworm-slim`; `@anthropic-ai/claude-code@2.1.331`; uv `0.13.7`; git,
  ca-certificates, tini. `uv sync --frozen --no-dev` into `/app/.venv` (on `PATH`). Non-root user `code0`
  (uid 10001, `HOME=/home/code0`, writable: `~/.claude`, `~/.cache/uv`, global git identity for the
  harness's commits); data dir `/data`. Harness baked in as that user: `claude plugin marketplace add
  https://github.com/smallTechOrg/zero-shot-harness.git#<pinned sha>` + `claude plugin install
  zero-shot-harness@zero-shot-harness` (needs no Claude login), symlinked to
  `/home/code0/zero-shot-harness` = `CODE0_HARNESS_DIR`. Baked env: `CODE0_HOST=0.0.0.0`, `CODE0_PORT=8080`
  (Cloud Run is deployed with `--port 8080`, so `PORT` needs no handling), `CODE0_DATA_DIR=/data`,
  `DISABLE_AUTOUPDATER=1`. `ENTRYPOINT ["/usr/bin/tini","--","python","-m","code0"]`, no `CMD`. No secrets
  and no `CODE0_ENV` in the image.
- **`deploy/deploy.sh`:** dry-run unless `--apply`; `--only <steps>`; steps `apis registry bucket accounts
  secrets database iam image migrate job service verify`; every name overridable by env. Builds with
  Cloud Build (`deploy/cloudbuild.yaml`). Service `code0`: `min-instances 0`, `max-instances 1`,
  concurrency 80, timeout 3600 s, `--allow-unauthenticated`. Job `code0-worker`: tasks 1, `max-retries 0`,
  task timeout 86400 s, 2 vCPU / 4 GiB. Both: Direct VPC egress (`network default`, `subnet default`,
  `private-ranges-only`) to Cloud SQL `ai-agent-db` private IP; env `CODE0_ENV=production`,
  `CODE0_RUNNER=cloudrun`, `CODE0_STORAGE=gcs`, `CODE0_GCS_BUCKET`, `CODE0_GCP_PROJECT/REGION`,
  `CODE0_JOB_NAME`, `CODE0_PUBLIC_URL` = `CODE0_INTERNAL_URL` = the deterministic service URL
  `https://code0-<project-number>.<region>.run.app`, Zer0 issuer/client/tenant; secrets
  `code0-claude-oauth-token` → `CLAUDE_CODE_OAUTH_TOKEN` (service + job), `code0-database-url` →
  `CODE0_DATABASE_URL` (service + job + migrate; composed from `code0-db-password`, `sslmode=require`), and
  service only: `code0-session-secret` → `CODE0_SESSION_SECRET`, `code0-zer0-client-secret` →
  `CODE0_ZER0_CLIENT_SECRET`. Migrations: job `code0-migrate` (`alembic upgrade head`), executed with
  `--wait` before the service deploy.
- **Secret handling in `deploy.sh`:** xtrace is forced off (`{ set +x; } 2>/dev/null`, also inside every
  secret-handling function). Secret values only ever travel on pipes/stdin — never on any argv and never
  in a shell variable: the Cloud SQL user is created with the SQL Admin API `users.insert` (`curl
  --data-binary @-`, JSON body streamed `secrets versions access | sed`; bearer from `gcloud auth
  print-access-token` as a header file `-H @<(…)`), not `gcloud sql users create --password=…`; the
  `code0-database-url` value is composed by `sed` in a pipe. If the `code0` SQL user exists but
  `code0-db-password` has no enabled version, the script refuses (a fresh password would not match).
  Tested: `--apply` under `bash -x` against recording `gcloud`/`curl` stubs (sentinel password/token
  never in stdout/stderr/argv).
- **IAM (least privilege):** both SAs: `roles/storage.objectAdmin` on the bucket and
  `roles/secretmanager.secretAccessor` per secret they mount (`code0-worker`: only the Claude token and
  the DB URL). **No `roles/cloudsql.client`:** both connect to the private IP over direct TCP with a
  password (no Cloud SQL connector / Auth Proxy / IAM DB auth), which needs no Cloud SQL IAM permission.
  `code0-run` additionally, **on the `code0-worker` job resource only:** `roles/run.jobsExecutorWithOverrides`
  (`run.jobs.run`, `run.jobs.runWithOverrides`, `run.executions.cancel`) **and `roles/run.viewer`**
  (`run.executions.get` — `CloudRunJobRunner.is_alive`; jobsExecutorWithOverrides lacks it), plus
  `roles/iam.serviceAccountUser` on `code0-worker`. If `executions.get` is ever denied anyway,
  `is_alive` logs `cloudrun_liveness_denied` at ERROR once per execution and reports "unknown" (alive) —
  the stale-heartbeat watchdog (3 min) then interrupts/resumes the build.
- **Human-only:** the Claude token (`claude setup-token` → `gcloud secrets versions add
  code0-claude-oauth-token`) and the Zer0 client registration (`code0=<PUBLIC_URL>/auth/zer0/callback`).
- **Tests:** `tests/unit/deploy/test_deploy_static.py` (bash -n, shellcheck, dry-run plan with a recording
  `gcloud` stub that must see zero calls, Dockerfile/ignore-file checks).
