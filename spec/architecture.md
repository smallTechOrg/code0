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
`seq`) and storage — from Phase 4 (B3) the worker reaches both only through the service's internal API
("Worker isolation" below). The UI reads events through SSE backed by a 1-second DB poll, so it works the same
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
| Web | `web/routes.py`, `web/pages.py`, `web/static/` | pages `/login`, `/`, `/b/{id}`, (Phase 4) `/settings`; static assets (versioned `?v=`, cached; UI polish round 1); `/favicon.ico`; styled HTML 404/error pages |
| Prompts | `prompts/*.md` | intake, intake_repair, build, resume_after_limit, resume_from_checkpoint, repair_demo; Phase 3: retry_with_hint; Phase 4: iterate, `_rules` (spec/agent.md) |
| Notifications (Phase 3) | `notify/base.py`, `notify/zer0.py`, `notify/log.py`, `notify/outbox.py`, `notify/messages.py`, `notify/loop.py`, `notify/routes.py` | `Notifier` selection, outbox sweep (loop every 5 s + bounded sweep inside `/finished`), prefs + per-build toggle API |
| Partial demos (Phase 3) | `demos/partial.py` (+ `launcher.prepare(ref=)`, ref-aware `manager`) | last gated commit from events; serve it for failed/retrying builds |
| Hint & retry (Phase 3) | `builds/retry.py`, `builds/queue.py`, `worker/session.py`, `prompts/retry_with_hint.md` | `failed → queued` with a hint; worker retry path (spec/agent.md §4.7) |
| Worker API (Phase 4, B3) | `builds/internal_routes.py`, `builds/worker_ops.py`, `worker/api.py`, `storage/service.py`, `storage/grants.py` | the worker's only interface: claim, heartbeat, events, transitions, storage grants (spec/api.md) |
| Tenant settings (Phase 4) | `tenants/store.py`, `tenants/service.py`, `tenants/routes.py`, `claude/credentials.py` | per-tenant Claude login store + provider + admin API |
| Iterate (Phase 4) | `builds/iterate.py`, `worker/iterate.py`, `prompts/iterate.md` | revisions (spec/agent.md §4.8) |
| Export (Phase 4) | `export/github.py`, `export/service.py`, `export/download.py`, `export/routes.py` | GitHub export behind `GitHubClient`; zip download |
| Zer0 MCP surface (Phase 4) | `zer0/identity.py`, `zer0/tools.py`, `zer0/server.py` | `/mcp` for Zer0; X-Zer0-Identity verification; list/get/start build tools |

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
# Phase 3 (3C): prepare(build_id, storage, dest, ref: str | None = None) — ref = a commit (short sha) to
#   check out detached instead of main; unknown ref → DemoUnavailable("commit not found").

# ---- Phase 3 ----------------------------------------------------------------------------------
# notify/base.py   (3A writes the stub package; 3B implements)
@dataclass(frozen=True)
class Notification:
    tenant: str; recipient_sub: str; kind: str          # needs_you | succeeded | failed
    build_id: str; event_seq: int; title: str; text: str
    url: str; demo_url: str | None; deadline_at: datetime | None
    @property
    def dedupe_key(self) -> str: ...                     # "code0:<build_id>:<event_seq>"
@dataclass(frozen=True)
class SendResult: ok: bool; permanent: bool; reason: str  # reason: "", "http_503", "no_slack_link", …
class Notifier(Protocol):
    name: str                                           # "none" | "log" | "zer0"
    def send(self, n: Notification) -> SendResult: ...   # never raises; Zer0HubNotifier: send(n, *, max_s=None),
                                                         #   10 s per phase + 20 s total cap (min(20, max_s))
def get_notifier() -> Notifier: ...                      # by CODE0_NOTIFIER; reset_notifier() for tests
# notify/outbox.py
def sweep(limit: int = 50, budget_s: float = 10.0, build_id: str | None = None) -> int: ...
    # enqueue new rows, send due ones within budget_s; build_id → that build's rows first; returns sent count
# notify/loop.py: start(app)/stop(app) — sweep every 5 s while the service is up

# demos/partial.py (3A stub → 3C)
@dataclass(frozen=True)
class GatedCommit: sha: str; subject: str; seq: int
def last_gated_commit(events: Sequence[Event]) -> GatedCommit | None: ...      # pure (spec/data.md → "Partial demo")
def describe(session: Session, build: Build) -> dict | None: ...             # {url, sha, subject} when served, else None
def demo_ref(session: Session, build: Build) -> str | None | Literal[False]: ... # None = main, sha = partial, False = no demo

# ---- Phase 4 ----------------------------------------------------------------------------------
# storage/base.py — added to Storage (4B):
    def grant(self, key: str, method: Literal["GET", "PUT"], *, ttl_s: int,
              create_only: bool = False) -> Grant: ...          # service side only; LocalBucket.grant also
                                                                # takes base_url= (the grants request's own base URL)
@dataclass(frozen=True)
class Grant: key: str; method: str; url: str; headers: dict[str, str]; expires_at: datetime; exists: bool
# storage/service.py — ServiceBucket(build_id, api: WorkerApi) implements Storage for the worker:
#   put/get via grants + httpx (600 s for bundles), log lines buffered and flushed as create-only chunks
#   (same buffering rules as GcsBucket — both share storage/chunklog.py), any key outside
#   builds/<build_id>/ → StorageError before any call.

# claude/credentials.py (4C)
class ClaudeCredentialProvider(Protocol):
    def env_for(self, tenant: str) -> dict[str, str]: ...
    def source(self, tenant: str) -> Literal["tenant", "owner", "none"]: ...
class TenantCredentialProvider:   # tenant store → else OwnerLoginProvider for CODE0_ZER0_TENANT → else {}
    def __init__(self, store: TenantCredentialStore, owner: OwnerLoginProvider): ...
# tenants/store.py
class TenantCredentialStore(Protocol):
    name: str                                            # "db" | "secretmanager"
    def get(self, tenant: str) -> str | None: ...        # cached 60 s
    def put(self, tenant: str, token: str) -> None: ...
    def delete(self, tenant: str) -> None: ...
# DbEncryptedStore (Fernet, CODE0_CREDENTIALS_KEY), SecretManagerStore (secret code0-claude-token-<tenant>)

# export/github.py (4E)
@dataclass(frozen=True)
class RepoInfo: full_name: str; html_url: str; clone_url: str; default_branch: str
class GitHubError(Exception): code: str                  # "name_taken" | "unauthorized" | "not_found" | "unavailable"
class GitHubClient(Protocol):
    def create_repo(self, org: str, name: str, *, private: bool, description: str) -> RepoInfo: ...
    def get_repo(self, full_name: str) -> RepoInfo | None: ...
    def push_env(self) -> dict[str, str]: ...            # git env carrying auth (GIT_CONFIG_*), never argv/URL

# zer0/identity.py (4F)
@dataclass(frozen=True)
class Zer0Identity: sub: str; tenant: str; email: str | None; name: str; role: Role | None
                    linked: bool; slack_user_id: str | None; jti: str; exp: int = 0
class IdentityRefused(Exception): reason: str; decision: str   # reason = the plain sentence for the tool result
async def verify_identity(header: str | None, settings: Settings, oidc: OidcClient) -> Zer0Identity: ...

# builds/iterate.py (4A stub → 4D)
def create_revision(session: Session, parent: Build, user: User, request: str, storage: Storage) -> Build: ...
# worker/iterate.py (4A stub → 4D)
def prepare_workspace(build: WorkerBuild, token: str, settings: Settings, storage: Storage) -> Path: ...
def render_prompt(build: WorkerBuild, settings: Settings) -> str: ...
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
| Phase 3 notifications: a Postgres outbox + httpx, no queue service | delivery must survive restarts and scale-to-zero; the volume (a few messages per build) needs nothing more; idempotency from a unique key |
| Phase 4 worker isolation: service-issued claim + internal JSON API + GCS V4 signed URLs (IAM `signBlob`) | removes every credential from the job without per-build IAM or secrets; signed URLs keep large bundles off the service; `signBlob` avoids SA key files |
| Phase 4 tenant secrets: `cryptography` Fernet (local/db store), `google-cloud-secret-manager` (cloud) | Fernet is authenticated encryption already in the dependency tree (PyJWT[crypto]); Secret Manager is where the deployment's other secrets live |
| Phase 4 GitHub: REST over httpx + the `git` CLI for the push | two REST calls don't justify an SDK; `git push` of a bundle clone is the simplest correct transfer; auth via git env config keeps the token off argv |
| Phase 4 MCP server: the `mcp` SDK (already a dependency) in streamable-HTTP, stateless, JSON-response mode | matches Zer0's `McpClient` (Streamable HTTP, JSON responses); stateless suits one Cloud Run instance that scales to zero |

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
  main.py                 # create_app(), app; BodySizeLimitMiddleware (1 MiB, BODY_CAP_PREFIXES)
  usertext.py             # Phase 3 (3D): strip_user_tags / USER_TAG_RE — shared by intake, retry API, iterate, worker; 4B: clean_hint / HINT_MIN / HINT_MAX moved here (DB-free for the worker)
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
      versions/0001_initial.py  0002_resume_attempts.py  0003_away_mode.py (3A)  0004_living_projects.py (4A)
  storage/
    __init__.py           # get_storage()
    base.py
    local.py
    gcs.py                # GcsBucket (Phase 2)
    chunklog.py           # 4B: the chunked raw-log buffer shared by GcsBucket and ServiceBucket
    service.py            # 4B: ServiceBucket — the worker's Storage, via service-issued grants
    grants.py             # 4B: grant issuing + key-prefix check + local blob HMAC + /internal/blob routes
  notify/                 # 3B (3A stubs): base.py zer0.py log.py outbox.py messages.py loop.py routes.py
  tenants/                # 4C (4A stub routes): store.py service.py routes.py
  export/                 # 4E (4A stub routes): github.py service.py download.py routes.py
  zer0/                   # 4F (4A stub server): identity.py tools.py server.py — NOT named "mcp" (would shadow the SDK)
  claude/
    __init__.py
    cli.py
    limits.py
    credentials.py
    onboarding.py         # close-out: ensure_onboarded(env) — the CLI's {"hasCompletedOnboarding":true} marker (see Deploy)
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
    retry.py              # 3D (3A stub): POST /api/builds/{id}/retry
    iterate.py            # 4D (4A stub): POST /api/builds/{id}/iterate, create_revision
    worker_ops.py         # 4B: worker-requested transitions (pause/resume/succeed/fail/cancel)
  worker/                 # 1B
    __init__.py
    __main__.py           # `python -m code0.worker run <build_id>`
    session.py
    highlights.py
    checkpoint.py
    failures.py
    workspace.py
    token.py              # 2B: mint_build_token (cloudrun), notify_finished (dispatch-next nudge); 4B: nudge only
    claude_session.py     # 2C
    shellscan.py
    api.py                # 4B: internal-API client (claim, heartbeat, events, transition, grants)
    iterate.py            # 4D (4A stub): revision workspace from base.bundle + iterate prompt
  askbridge/
    __init__.py
    __main__.py           # S0 spike mode; 1B adds HTTP mode
  demos/                  # 1E
    __init__.py
    manifest.py
    launcher.py           # (S0 stub with the signatures above)
    manager.py
    partial.py            # 3C: last gated commit from events → partial demo ref (3A stub)
    proxy.py              # REUSED core of ontheroad/preview/proxy.py (hop-by-hop stripping, streaming) without token auth
    routes.py             # (S0 stub)
  web/                    # 1F
    __init__.py
    routes.py             # (S0 stub)
    pages.py              # UI polish round 1: asset version (?v=), page render, styled 404/error pages
    static/
      login.html  index.html  build.html  settings.html (4G)  forbidden.html (4G: /settings 403 page)
      notfound.html  favicon.svg   # UI polish round 1
      app.css
      app.js              # shared: api() with CSRF + 401 redirect, formatting, timers
      login.js  home.js  build.js  settings.js (4G)
  prompts/
    intake.md  intake_repair.md  build.md  resume_after_limit.md  resume_from_checkpoint.md  repair_demo.md
    retry_with_hint.md (3D)  iterate.md (4D)  _rules.md (4D)
tests/
  conftest.py             # S0: test DB, truncation, app client, session fixtures, fake CLI fixture
  fixtures/
    fake_claude.py        # S0
    fake_issuer.py        # 1A
    stub_worker.py        # 1D
    streams/              # *.jsonl stream fixtures (spike_* from S0; build_* from 1B)
    intake/               # *.json intake replies (spike_round.json from S0; others 1C)
    mvp_fastapi/  mvp_flask/   # 1E: tiny MVP repos with code0.json + uv.lock
    fake_gcs.py           # 2A (4B: XML-API signed URLs)
    fake_zer0_notify.py   # 3B: records POSTs, scripted responses (202 / 200 delivered:false / 401 / 503)
    fake_secretmanager.py # 4C: Secret Manager REST (create version, access latest, disable, list)
    fake_github.py        # 4E: POST /orgs/{org}/repos, GET /repos/{o}/{r}; file:// bare repos as clone_url
    fake_zer0_signer.py   # 4F: RSA key, discovery + JWKS server, mint_identity(...) per zer0 identity §A
    worker_harness.py     # 4B: WorkerHarness — runs the real worker as a DB-less subprocess against a live service (claim, scrubbed env, CODE0_STORAGE=service)
    worker_shim.py        # 4B: the subprocess entry (`worker_shim.py run <id>`): makes the DB engine unimportable, then runs code0.worker with test seams (verify/wait RPC, faults)
  unit/<area>/            # core (S0), auth, intake, builds, worker, demos, storage, deploy, notify, tenants, iterate, export, zer0, claude (close-out: test_onboarding.py)
  integration/<area>/     # auth, intake, builds, worker, demos, notify, tenants (+ claude_env_probe.py), iterate, export, zer0
  e2e/
    conftest.py           # puts tests/e2e on sys.path (so tests import e2e_support)
    e2e_support.py        # 1F (3E, 4G extend it): dedicated DB, live `python -m code0` subprocess, api_factory, seeded builds/briefs, log + bundle helpers
    test_e2e_helpers.py   # 3E/4G: unit checks of e2e_support helpers (runs on every `pytest -q`)
    worker_env_probe.py   # 4G: CODE0_WORKER_CMD wrapper that records which env names a worker got (B3 proof), then execs the real worker
    test_ui_fake.py       # 1F (3E, 4G extend it)
    test_real_build.py    # 1F (real CLI; CODE0_REAL_E2E=1); 2D: CODE0_E2E_BASE_URL → the deployed service
    test_hint_retry.py    # 3E (real CLI; CODE0_REAL_E2E=1)
    test_iterate.py       # 4G (real CLI; CODE0_REAL_E2E=1)
    test_real_build_iterate.py  # close-out (real CLI; CODE0_REAL_E2E=1): a real build, then one real change request on it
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
| `CODE0_INTAKE_MODEL` | `claude-sonnet-5-5` | usage policy (2026-12-06): Sonnet 5.5 for every Claude call |
| `CODE0_INTAKE_EFFORT` | `low` | `--effort` for intake; empty = CLI default |
| `CODE0_BUILD_MODEL` | `claude-sonnet-5-5` | the harness sub-agents use `model: inherit`, so this covers them too; sent to the worker in the claim config |
| `CODE0_BUILD_EFFORT` | `low` | `--effort` for build/resume/repair/iterate sessions; sent in the claim config |
| `CODE0_HARNESS_MODE` / `CODE0_HARNESS_DIR` | `slash` / unset (auto-discovered from `~/.claude/plugins/installed_plugins.json`) | spec/agent.md §4.3, §9 (passed as `--plugin-dir`) |
| `CODE0_INTAKE_MIN_ROUNDS` / `CODE0_INTAKE_MAX_ROUNDS` | `3` / `6` | |
| `CODE0_ANSWER_TIMEOUT_MIN` | `30` | needs-you timeout (float minutes); default for builds without a per-build `answer_timeout_min` (Phase 3) |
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
| `CODE0_NOTIFIER` | `none` | (Phase 3) `none` (outbox rows `skipped`) \| `log` (JSON line `event=notify`, status `sent`) \| `zer0` (requires `CODE0_ZER0_CLIENT_SECRET` and a notify URL — `CODE0_ZER0_NOTIFY_URL` or one derived from `CODE0_ZER0_ISSUER`; refuses to start otherwise) |
| `CODE0_ZER0_NOTIFY_URL` | `{CODE0_ZER0_ISSUER}/api/agents/notify` (unset when no issuer) | (Phase 3) the Zer0 notify endpoint (spec/api.md → "Outbound: Zer0 notify") |
| `CODE0_MAX_RETRIES` | `3` | (Phase 3) hint & retry attempts per build |
| `CODE0_STORAGE` | (adds) `service` | (Phase 4) worker only: `ServiceBucket`; the runner sets it on every worker it starts |
| `CODE0_BUILD_CLAIM` | — (runtime, set by the runner) | (Phase 4) the one-time claim code; not a config setting, popped from the env at worker start |
| `CODE0_SIGNED_URL_TTL_S` | `900` | (Phase 4) storage grant lifetime |
| `CODE0_SERVICE_ACCOUNT_EMAIL` | unset (from the metadata server on Cloud Run) | (Phase 4) the SA whose IAM `signBlob` signs GCS V4 URLs; `deploy.sh` sets it on the service to `code0-run@…` |
| `CODE0_CREDENTIALS_STORE` | `env` | (Phase 4) `env` (owner login only, Phases 1–3 behaviour) \| `db` \| `secretmanager` (needs `CODE0_GCP_PROJECT`; without it every store call fails `unavailable`) |
| `CODE0_CREDENTIALS_KEY` | unset → local: `{CODE0_DATA_DIR}/credentials.key` (generated, 0600, warning) | (Phase 4) Fernet key for the `db` store; required in production with `db` |
| `CODE0_GITHUB_TOKEN` | unset (export disabled) | (Phase 4) secret; service only |
| `CODE0_GITHUB_ORG` / `CODE0_GITHUB_API_URL` / `CODE0_GITHUB_PRIVATE` | `smallTechOrg` / `https://api.github.com` / `true` | (Phase 4) |
| `CODE0_MCP_TOKEN` | unset (`/mcp` → 404) | (Phase 4) secret; the bearer Zer0 sends to code0's MCP endpoint |

### Storage on GCS (`storage/gcs.py`, slice 2A)

- **Selection:** `CODE0_STORAGE=gcs` + `CODE0_GCS_BUCKET=<name>` (missing bucket → `StorageError` at
  `get_storage()`). The `google.cloud.storage.Client()` is created lazily with Application Default
  Credentials (Cloud Run service account; `gcloud auth application-default login` locally) — no key files.
  The SA needs object create/get/list/delete on the bucket (`roles/storage.objectAdmin`); the client's
  background bucket-metadata lookup (`storage.buckets.get`) is optional and degrades silently on 403.
  (Phase 4: only the service SA keeps bucket access; the worker uses `ServiceBucket` grants.)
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
  override (exposed), a Secret Manager secret per build (extra infra + IAM per build). **Superseded in
  Phase 4 (4B):** the worker has no DB credentials, so the service mints the token and hands it over in
  exchange for a one-time claim code ("Worker isolation").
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

### Notifications (`notify/`, Phase 3, slice 3B)

- **Outbox, driven by events.** `outbox.sweep()`: (1) for builds with `notify` and `last_seq >
  notify_cursor`, read their events with `seq > notify_cursor` that trigger (`needs_you`, or `status`
  with `detail.status` ∈ {`succeeded`, `failed`}), insert one `notifications` row each (`INSERT … ON CONFLICT (build_id, event_seq) DO NOTHING`), advance
  `notify_cursor` — one transaction per build with the build row locked; (2) repeatedly claim ONE due row
  (`pending`, `next_attempt_at ≤ now`, `FOR UPDATE SKIP LOCKED`; up to `limit` rows per sweep) by pushing
  its `next_attempt_at` out by a 60 s lease, build the text (`outbox.compose()` over `messages.py`, spec/agent.md §11),
  commit, `Notifier.send()` with no transaction open, then record `sent` / retry (`attempts` + 1, backoff
  30 s, 2 min, 8 min, 30 min; the 5th failed attempt → `failed`) / `failed` on a permanent result. A
  pending row whose build has since switched `notify` off → `skipped` (`last_error = notify_off`);
  `CODE0_NOTIFIER=none` → `skipped` (`notifier_none`). A `compose()` exception marks only that row `failed`
  (`compose_error`, logged `notify_compose_error`); the sweep goes on. The lease is longer than a whole
  send (Zer0's 20 s total cap), so two concurrent sweeps never send the same row; a crash between claim
  and record only delays the row until the lease ends (Zer0 dedupes by `dedupe_key`).
- **When it runs:** `notify/loop.py` every 5 s while the service is up (`sweep(limit=50, budget_s=10)`),
  and once inside `POST /internal/builds/{id}/finished` (`sweep(budget_s=5, build_id=<caller>)`: the
  calling build's rows are enqueued and sent first, the rest of the 5 s goes to everyone else's) — on
  Cloud Run (request-based CPU) a scaled-to-zero
  service only has CPU while a request is in flight, and `/finished` is the request that follows every
  worker-recorded outcome. `needs_you` events are written by the service during the bridge's request and
  the bridge then polls every 2 s, so the loop has CPU for them.
- **Notifiers:** `NullNotifier` (`none`, default: rows `skipped`), `LogNotifier` (`log`: one JSON line,
  `sent`), `Zer0HubNotifier` (`zer0`: the contract in spec/api.md, HTTP Basic with
  `CODE0_ZER0_CLIENT_ID`/`CODE0_ZER0_CLIENT_SECRET`, 10 s timeout per phase plus a 20 s TOTAL wall-clock
  cap per send enforced inside the network stream (`send(n, max_s=…)` lowers it to the sweep budget left;
  the cap must stay below the 60 s lease); redirects are never followed (a 3xx → permanent `http_<code>`, and the Authorization header never reaches a redirect target);
  the response body read is capped at 64 KB; 2xx `delivered: true` → ok; `delivered: false`/400/401/403/404
  (any 4xx but 408/429) → permanent; 401 is also logged at ERROR as `notify_unauthorized` (misconfigured
  credentials); 408/429/5xx/timeouts/connection errors/an unreadable 2xx body → transient). > **Assumed:** code0 authenticates
  to Zer0's notify endpoint with its existing OIDC client credentials (client_secret_basic, exactly as at
  the token endpoint) — no new secret on either side; Zer0 already stores the client secret's hash.
- **Recipient:** the creator's `users.sub` in the build's tenant; code0 never sends emails or Slack ids.
  Dev users (`dev:<email>`) are sent like anyone else (Zer0 answers `unknown_recipient`); dev login only
  exists locally.

### Partial demos (`demos/partial.py`, Phase 3, slice 3C)

- `last_gated_commit` is a pure walk over the build's events (spec/data.md → "Partial demo"); a `commit`
  whose `detail.sha` is missing or not 4–40 hex characters is ignored (`gated_commit` runs the same rule
  as one indexed SQL query). `demo_ref(build)`: `succeeded` + `demo_status=ready` → `None` (main);
  `failed`, or `retry_count > 0` and not terminal → the gated sha, or `False` (no demo) if none; anything
  else → `False`.
- `demos/manager.py` asks `demo_ref` before starting a demo. Its state stays keyed by `build_id` (one
  `/apps/<id>/` per build, so at most one demo per build) and each state records its `ref`; a partial
  extracts to `{CODE0_DATA_DIR}/demos/<id>@<sha>/` (main: `demos/<id>/`). A running or broken PARTIAL demo
  re-asks `demo_ref` at most every 2 s (`REF_RECHECK_S`); when the wanted ref differs (the retried build
  succeeded → main, failed again → a newer gated commit, or no demo any more) the old process is stopped
  and the next hit starts the new ref. A main demo never changes ref (succeeded is terminal), so it costs
  no extra query. `launcher.prepare(..., ref=sha)` clones the bundle and checks out
  the sha detached; a sha missing from the bundle → "No demo for this build" page.
- No eager verification: a partial demo is proven by starting it on demand (the same `wait_healthy` as
  any demo); a failure shows the existing "The demo couldn't start" page with the log tail. > **Assumed:**
  verifying eagerly would need CPU after the worker exits (scale-to-zero) and costs a `uv sync` per
  failure that nobody may open.

### Worker isolation (B3 structural fix, Phase 4, slice 4B)

Goal: a build session — which runs `bypassPermissions` and can read its worker's memory, env and the
metadata server — can reach only **its own build**.

- **Claim instead of token minting.** At dispatch the service creates a 32-byte claim code, stores its
  SHA-256 in `builds.claim_hash` (+ `claim_expires_at = now + 15 min`) and starts the runner with
  `CODE0_BUILD_CLAIM=<code>`, `CODE0_STORAGE=service`, `CODE0_INTERNAL_URL` — and nothing secret: no DB
  URL, no Claude token, no session secret (LocalRunner strips `CODE0_DATABASE_URL`,
  `CODE0_TEST_DATABASE_URL`, `CODE0_SESSION_SECRET`, `CODE0_ZER0_CLIENT_SECRET`, `CODE0_GITHUB_TOKEN`,
  `CODE0_MCP_TOKEN`, `CODE0_CREDENTIALS_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` from the child env so local runs
  prove the same isolation). The worker pops the code from its env and calls `POST …/claim` with its
  execution identity; the service checks the slot, expiry and `runner_ref` (the 2B guard), mints the
  bridge token and returns it with the build, the Claude env and the config. A claim is single-use: a
  second claim (another execution, or the build session replaying the code it read from
  `/proc/<pid>/environ`) is refused; a refusal is a 403 that never says which check failed. > **Assumed:** the claim code is visible in the Cloud Run execution's
  overrides to project viewers for the seconds before the worker claims it; that is acceptable (project
  viewers are smallTech operators, the code is single-use and dies with the claim) — the raw bridge token
  never appears there.
- **State only through the API** (spec/api.md → "Phase 4 — the worker's whole interface", spec/agent.md
  §4.9). `builds/worker_ops.py` holds the transition logic that used to run in the worker
  (`_pause`, `_succeed`, `_fail`, `_stopped`, heartbeat, session id, claude_status), unchanged in effect.
- **Storage scoped per build by signed URLs.** The service (which keeps `roles/storage.objectAdmin`)
  issues short-lived grants for keys under `builds/<id>/` only. GCS: V4 signed URLs signed through the
  IAM Credentials `signBlob` API as `code0-run` (no key file) — hence `code0-run` gets
  `roles/iam.serviceAccountTokenCreator` **on itself only**; every PUT grant also signs
  `x-goog-content-length-range: 0,2147483648` (one object ≤ 2 GiB). Local: `/internal/blob/…` HMAC URLs
  whose base is the base URL of the grants request itself (`/internal/blob/` is exempt from the
  app-wide 1 MiB body cap and has its own 2 GiB per-object cap → 413; Conventions → "Request body
  cap"; contract in spec/api.md).
  The worker's `ServiceBucket` keeps the `GcsBucket` chunked-log design (`storage/chunklog.py`,
  shared by both; create-only chunks via `create_only` grants). Bundles stream with 600 s timeouts;
  with GCS no byte goes through the service. The worker flushes its buffered log before every terminal
  transition (the transition retires the token, and its storage grants die with it).
- **Slot-holding writes only.** Every worker write endpoint (heartbeat, events, session, claude-status,
  transition, storage grants) answers 409 unless the build holds its tenant slot (`running`/`waiting`/
  `paused`); the ask bridge's endpoints answer 401 in that case. Re-queueing an interrupted build and a
  hint & retry both clear `bridge_token_hash` (re-queueing also clears the claim; every dispatch issues
  a fresh one), so a lingering old execution can never write to the attempt that follows; the next
  claim mints a fresh token. The claim itself refreshes
  `heartbeat_at`, and its `config.internal_url` is the URL the worker's ask bridge calls.
- **Bounded tenant-wide effect.** `claude-status` and the `paused` transition act on the build's tenant
  (its Claude status, hence its queue): the service clamps a reported `resets_at` / `paused_until` to
  `[now, now + 8 days]`, and a `limited` report without a reset time means now + 5 h — a build session
  can hold back its tenant's dispatch for a bounded time, never indefinitely. The `paused` highlight's
  title is written by the server, not taken from the worker.
- **Iterate base bundles** are copied by the service (`builds/<parent>/repo.bundle` →
  `builds/<child>/base.bundle`), so a worker never needs another build's prefix. `GcsBucket.copy` is a
  server-side JSON-API `rewrite` loop (looping on its token, so large objects complete; no bytes pass
  through code0); `LocalBucket.copy` copies the file.
- **Network:** the job no longer needs the VPC (no Cloud SQL), so Direct VPC egress is removed from the
  job: it reaches only the public internet (Anthropic, PyPI for `uv sync`, the service URL).
- **What a build session can still reach after B3** (the new accepted surface — PENDING-HUMAN owner
  acceptance, Security notes): the build's own bridge token (it is in `.code0/mcp.json` anyway) and
  therefore its own build's internal API and `builds/<id>/` objects (each object ≤ 2 GiB), only while
  the build holds its slot; through that API, the **bounded tenant-wide effect** above (it can report
  its tenant `limited` or pause its build, holding back its tenant's queue for at most now + 8 days); its
  tenant's Claude token (inherent: the CLI needs it); the job SA's metadata token (no roles at all); the
  public internet. On Cloud Run the one-time claim code is also visible in the execution's overrides
  (to project viewers, not to other tenants' sessions) until the worker redeems it, which it does within
  seconds of starting. It cannot reach the database, other builds' objects, the session secret, the Zer0
  client secret, the GitHub token, the MCP token or other tenants' Claude logins.

### Tenant Claude logins (`tenants/`, `claude/credentials.py`, Phase 4, slice 4C)

- `get_credential_provider()` → `TenantCredentialProvider(store, OwnerLoginProvider())` with the store
  from `CODE0_CREDENTIALS_STORE`; `env` keeps the Phases 1–3 behaviour (`OwnerLoginProvider` only).
- Resolution for tenant T: T's stored token → `{"CLAUDE_CODE_OAUTH_TOKEN": token}` (source `tenant`);
  else, if T == `CODE0_ZER0_TENANT` (the home tenant), the owner provider (source `owner`; locally `{}` =
  the logged-in CLI); else `{}` with source `none` — and `intake.service.create_build` /
  `builds.iterate` / `builds.retry` / MCP `start_build` / "Test login" refuse with 409 before any CLI
  call (`tenants.service.require_claude_login`). A store that can't be read
  (`CredentialStoreError`) → 503 `unavailable`.
- **At the claim:** a build whose tenant has source `none` (e.g. its login was removed while it was
  queued) is never handed `{}` (which locally would fall through to the developer's own CLI login): the
  service fails it — `failure_kind = auth`, reason "This team has no Claude login, so the build couldn't
  start. A code0 admin can add one in Settings; then retry the build." — commits, and refuses the claim
  (403). A `CredentialStoreError` at the claim → 503 `unavailable`, rolled back, so the claim stays
  redeemable and the worker's retrying client tries again.
- **DbEncryptedStore:** `cryptography.fernet.Fernet(CODE0_CREDENTIALS_KEY)`; ciphertext in
  `tenant_settings`. Locally a missing key is generated into `{CODE0_DATA_DIR}/credentials.key` (0600)
  with a WARNING; production + `db` + no key → refuse to start. Rotating the key is out of scope.
- **SecretManagerStore** (`google-cloud-secret-manager`, ADC; project `CODE0_GCP_PROJECT`, required):
  secret `code0-claude-token-<tenant>` (characters a secret id can't hold — anything outside
  `[A-Za-z0-9_-]` — become `_`) must
  already exist (provisioned by `deploy.sh`, PENDING-DEPLOY) — `put` = `add_secret_version` then disable
  older enabled versions; `get` = access `latest` (cached 60 s; `NotFound`/no enabled version → None);
  `delete` = disable all versions. Tests run the real client with REST transport against
  `tests/fixtures/fake_secretmanager.py`.
- The token is accepted only from the admin API (surrounding whitespace trimmed before validation),
  never logged (the `SecretStr` pattern of `config.py`), never returned; "Test login" runs the CLI with
  that env (the intake argv, `cli.intake_argv`, kind `credential_check`) and records only ok/message.
  Saving or removing a token clears the last "Test login" result. With `CODE0_CREDENTIALS_STORE=env`
  there is nothing to save: PUT/DELETE answer 409.

### GitHub export and download (`export/`, Phase 4, slice 4E)

- Export job (background thread in the service, one per lineage): clone the revision's `repo.bundle`
  bare (fsck on, hooks off) into a temp dir; the repo is the one named by the lineage's **latest export
  that has a `repo_full_name`, whatever its status** (looked up with `get_repo`; a repo deleted on
  GitHub is created again under the same name), else a new
  `<CODE0_GITHUB_ORG>/<slug(title)[:40]>-<root id without "b_">` (private per `CODE0_GITHUB_PRIVATE`,
  description = title + "— built by code0"; on `name_taken` try `-2`, `-3` once each); `git push` of
  `<sha>:refs/heads/main` and `<sha>:refs/tags/code0-rev-<revision>` (no force) with `push_env()`; a
  non-fast-forward (an older revision after a newer one) is refused up front by comparing revisions
  with the lineage's `done` exports, and again in the job just before the push. Status in `exports`.
  Timeout 10 min.
- **Stale exports:** a `pending`/`running` export older than 15 min (its process died) is marked
  `failed` ("The export was interrupted. Try again.") at service start, on `GET …/exports/{id}`, and when
  the lineage is next exported — a crash never blocks a lineage for good.
- **Cloud Run caveat (background thread):** the service runs `min-instances 0` with request-based CPU
  (CPU throttled outside requests), so an export thread only gets CPU while some request is in flight.
  **Decision: accept it, with the mitigation above — no `--no-cpu-throttling`.** The UI polls the export
  every 2 s while the person waits, which keeps the instance up and its CPU allocated for the whole push
  (a push of one bundle takes seconds); if the person leaves and the instance is throttled or scaled
  away, the 15-min stale rule fails the export and "Export again" re-runs it (the push is a fast-forward
  to the same repo, so a repeat is harmless). Instance-based CPU would bill every idle instance-minute
  for a rare, short, user-attended action.
- `HttpGitHubClient` uses httpx; the token comes from `CODE0_GITHUB_TOKEN` (fine-grained PAT). The
  `http.<origin>.extraHeader` carrying it is scoped to the git host (`https://github.com/` for the
  public API; the API's own origin for GitHub Enterprise or the test fake).
  > **Assumed:** a token secret now, a GitHub App later — the `GitHubClient` interface hides which; only
  `push_env()` and the auth header would change.
- Download (`export/download.py`): the zip is built from git objects, not `git archive` — a bare
  `transfer.fsckObjects` clone of the bundle (no checkout), `git ls-tree -r -l -z HEAD` sized up front
  (over 512 MiB uncompressed or 50 000 files → 409 "This repo is too big to download here."), blobs
  streamed through one `git cat-file --batch` in 64 KiB chunks into a streaming zip under `<slug>/`.
  Only regular files go in: symlinks, submodules, unsafe paths (absolute, `..`/`.`/empty parts,
  backslash, control chars, drive letters), any `.git` part and the top-level `.code0/` are left out.
  At most 4 concurrent downloads per process (beyond → 503 `unavailable`); the temp clone is removed
  when the stream ends. Viewer role: the code is team-internal, like the build page.

### Zer0 MCP surface (`zer0/`, Phase 4, slice 4F)

- Mounted at `/mcp` by `zer0/server.mount(app)`: the `mcp` SDK's `MCPServer` streamable-HTTP app in
  stateless, JSON-response mode, behind an ASGI middleware that checks `Authorization: Bearer
  <CODE0_MCP_TOKEN>` (constant time; 401 before MCP), caps the request body at 256 KiB (413
  `payload_too_large`; `/mcp` is outside the app-wide `BODY_CAP_PREFIXES`) and exposes the raw
  `X-Zer0-Identity` header to the tool handlers through the request context.
- `verify_identity` — exactly zer0 `spec/identity.md` §A: RS256 signature with the key from Zer0's JWKS
  (discovery of `CODE0_ZER0_ISSUER`, cached ≤ 1 h, one refetch on an unknown `kid` — the existing
  `auth.oidc.OidcClient` caches are reused; such refetches are rate-limited to one per 10 s per process,
  so made-up `kid`s cannot hammer Zer0); `iss` = issuer; `aud` must **equal** `code0` (the agent's own
  name, `CODE0_ZER0_CLIENT_ID`) as a string — strict: a list containing it is refused;
  `exp`/`iat`/`sub`/`jti` required, leeway 60 s, `exp - iat ≤ 300`; `typ == "zer0-identity"`; `tenant ==
  CODE0_ZER0_TENANT`; role = `roles[0]` only, mapped with the `viewer < editor < admin` order
  (unknown/missing → no access). Extra claims: `linked` (only `true` counts — a missing claim means
  unlinked, and a `slack:` subject is never linked whatever the claim says), `slack_user_id`, `email`
  (read only for linked identities). `jti`s of accepted `start_build` calls are remembered for 10 min (in
  memory, per process); a replay is refused ("That request was already used once. Ask Zer0 again."). The
  `jti` is consumed **before** the Claude-login check, so a refused start cannot be replayed either.
  Never logs the token; logs `event=auth` with `sub`, `tenant`, `tool`, `decision`, plus `role` on
  allowed calls (and `build_id` on an allowed `start_build`).
- Rollout switch: the contract's `<AGENT>_REQUIRE_IDENTITY` has no "legacy" mode to fall back to here —
  every code0 tool acts for a person — so code0 behaves as `REQUIRE_IDENTITY=true` always (a missing
  header is refused). With no `CODE0_ZER0_ISSUER` the header cannot be verified: every tool call is
  refused and logged ("no issuer"). > **Assumed:** this is the contract's intent for an agent with no
  pre-identity behaviour.
- People: `linked: true` identities are upserted into `users` by (`tenant`, `sub`) (email/name from the
  claims); `linked: false` (`slack:<team>:<user>` subs) may use read tools but get no durable row and
  cannot start builds (zer0 identity.md: no durable per-person data for unlinked tokens).
- `start_build` calls the same `intake.service` path as the web form with `skip_intake=true`,
  `notify=true`, `origin='mcp'` — without touching the person's `notify_default`; Zer0 shows its
  Confirm/Cancel buttons because the tool is not `readOnlyHint` (zer0 spec/agent.md → "Actions need
  confirmation").
- Read tools never expose emails: `list_builds` gives the creator's name only. Its `failed` filter is
  status `failed` alone (cancelled builds appear only under `all`).
- Zer0-side registration (PENDING-HUMAN): spec/capabilities/zer0-agent.md → "Registration in Zer0".

## Conventions

- **Naming:** modules `snake_case`; ORM classes singular `CamelCase` (`Build`, `QuestionCard`), tables plural `snake_case`; build ids `b_xxxxxxxxxx`; event kinds and statuses lower `snake_case` strings (spec/data.md), defined once as `StrEnum`s in `db/models.py`.
- **Error envelope** at every API boundary: `{"error": {"code": "<snake_case>", "message": "<plain English>", "detail": {}}}`. Codes: `unauthenticated` 401, `forbidden` 403, `csrf` 403, `not_found` 404, `method_not_allowed` 405, `conflict` 409, `payload_too_large` 413, `validation` 422, `demo_starting` 503, `unavailable` 503 (Phase 4: a dependency — credential store, storage, download slots — is down or busy; try again), `internal` 500 (never a stack trace; a few Phase 4 storage failures send `internal` with status 503). The local blob route also answers `precondition_failed` 412 (create-only PUT on an existing object). HTML routes render a plain error page instead.
- **Request body cap:** `main.py`'s pure-ASGI `BodySizeLimitMiddleware` refuses any body over 1 MiB
  (`MAX_BODY_BYTES`) under `BODY_CAP_PREFIXES = ("/api/", "/auth/", "/internal/")` with 413
  `payload_too_large` — by `Content-Length` without reading, or for a chunked body after reading at most
  cap + 1 bytes (then replayed). `/apps/` (the demo proxy) is not capped. Phase 4 (4B):
  `BODY_CAP_EXEMPT_PREFIXES = ("/internal/blob/",)` — that route (multi-MB log chunks and bundles)
  enforces its own 2 GiB per-object cap while streaming (spec/api.md); `/mcp` has its own 256 KiB cap.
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
  >
  > **Scheduled:** Phase 4 slice **4B**, built and verified before 4C (per-tenant logins). Design:
  > "Worker isolation (B3 structural fix)" above; IAM: "Phase 4 deploy plan" below. **Built (4B).**
  > After B3 the build session can reach only what "Worker isolation" → "What a build session can still
  > reach after B3" lists: its own build's API + objects while the build holds its slot (incl. the
  > bounded tenant-wide Claude-status effect), its tenant's Claude token, the job SA's role-less
  > metadata token, the public internet, and — on Cloud Run, until redeemed — the one-time claim code
  > in the execution's overrides. **PENDING-HUMAN:** the owner accepts that remaining surface.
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
- **CLI onboarding marker (token-only auth; close-out fix):** with only `CLAUDE_CODE_OAUTH_TOKEN` set and a
  fresh HOME, `claude -p` answers `is_error: true` / "Not logged in · Please run /login" although the token
  is valid; once the CLI's global config holds `{"hasCompletedOnboarding":true}` the same call succeeds.
  The image writes `/home/code0/.claude.json` with that key as the `code0` user (mode `0600`, after the
  plugin install, merging the key in if the install created the file). At runtime
  `code0.claude.onboarding.ensure_onboarded(env)` creates the file when it is missing — never overwriting
  an existing one, even one without the key (a developer's real config is never modified). The path is
  resolved from the CLI child's env the way CLI 2.1.x does: `$CLAUDE_CONFIG_DIR/.claude.json` if
  `CLAUDE_CONFIG_DIR` is set, else `$HOME/.claude.json`; a legacy `.config.json` in the CLI's config home
  counts as an existing config. `O_CREAT|O_EXCL`, `0600`, best effort (a write failure is logged, the CLI
  call then fails and is classified as usual). A write that fails after the file was created removes
  that empty/partial file (it is ours, `O_EXCL`) and returns `False` without raising, so a half-written
  config never counts as "existing" on later calls. It runs in `cli.run_json` / `cli.run_stream` before every
  CLI spawn, and explicitly in intake, the tenant "Test login" check (`credential_check`), the worker after
  any checkpoint / session-snapshot restore (which may replace `~/.claude` / HOME content) and before each
  of its sessions. No DB imports (the worker stays DB-free).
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

## Phase 3 deploy notes (PENDING-DEPLOY; no `deploy.sh` change needed)

New image + `deploy.sh --apply --only image,migrate,job,service` (migration `0003_away_mode`). Once Zer0
serves the notify endpoint (PENDING-HUMAN), set `CODE0_NOTIFIER=zer0` on the service (env override
`SERVICE_EXTRA_ENV` or an edit of the service env list in `deploy.sh`, owned by whoever does that
deploy). No new secret: the notifier uses `code0-zer0-client-secret`, already mounted on the service.

## Phase 4 deploy plan (`deploy/deploy.sh`, slice 4B writes it; applying it is PENDING-DEPLOY)

Changes to the Phase 2 plan above — the dry-run output must show exactly these:

| Resource | Phase 2 | Phase 4 |
|---|---|---|
| Job `code0-worker` secrets | `CLAUDE_CODE_OAUTH_TOKEN` ← `code0-claude-oauth-token`, `CODE0_DATABASE_URL` ← `code0-database-url` | **none** (`--clear-secrets`): the Claude env comes from the claim response; no DB |
| Job `code0-worker` network | Direct VPC egress, private ranges | **none** (`--clear-network`): public egress only; nothing private to reach |
| Job `code0-worker` env | … `CODE0_STORAGE=gcs`, `CODE0_GCS_BUCKET` | `CODE0_ENV=production`, `CODE0_STORAGE=service`, `CODE0_INTERNAL_URL`, `CODE0_HARNESS_DIR` (baked); no bucket name, no Zer0 settings (the runner also passes `CODE0_STORAGE=service` + the claim per execution) |
| SA `code0-worker` | `storage.objectAdmin` on the bucket; `secretAccessor` on the two secrets | **no roles at all** — `deploy.sh` step `iam` **removes** the three old bindings (`remove-iam-policy-binding`). Only gcloud's "policy binding … not found" answer (already removed) is tolerated; any other failure (an API status such as `NOT_FOUND` for a missing secret/bucket, `PERMISSION_DENIED`, network) aborts the deploy with gcloud's error. The SA stays as the job's identity |
| SA `code0-run` | `storage.objectAdmin` on the bucket; `secretAccessor` per service secret; run roles on the job; `serviceAccountUser` on `code0-worker` | unchanged **plus** `roles/iam.serviceAccountTokenCreator` on **itself** (`iam.serviceAccounts.signBlob` for V4 signed URLs); `secretAccessor` on `code0-github-token` and `code0-mcp-token`; `secretAccessor` + `secretVersionAdder` + `secretVersionManager` on each `code0-claude-token-<tenant>` |
| Service `code0` secrets | session secret, Zer0 client secret, DB URL, Claude token | + `CODE0_MCP_TOKEN` ← `code0-mcp-token`; + `CODE0_GITHUB_TOKEN` ← `code0-github-token` **only once that secret has a version** (Cloud Run refuses a reference to a versionless secret; until then the service deploys without it and export stays off); env `CODE0_CREDENTIALS_STORE=secretmanager`, `CODE0_SERVICE_ACCOUNT_EMAIL=code0-run@…` |
| New secrets (step `secrets`) | — | `code0-mcp-token` (generated, 64 hex), `code0-github-token` (created empty; value is PENDING-HUMAN), `code0-claude-token-<tenant>` for each tenant in `TENANTS` (default `smalltech`; created empty; value set from `/settings`) |
| `code0-claude-oauth-token` | service + job | **service only** (owner fallback for the home tenant and intake) |
| `code0-database-url` | service + job + migrate | service + migrate |
| Migrate job `code0-migrate` | runs as `code0-worker` | runs as **`code0-run`** (the only SA that may still read `code0-database-url`); keeps the VPC for Cloud SQL |

Knobs (env of `deploy.sh`): `B3` (default `1` = the Phase 4 plan above; `0` = rollback: restores the
Phase 2 job settings and bindings) and `TENANTS` (space-separated tenant names, default `smalltech`,
each `^[a-z0-9][a-z0-9-]{0,40}$`; one `code0-claude-token-<tenant>` secret each).

Step `verify` (B3): reads the IAM policy of the bucket, `code0-database-url` and
`code0-claude-oauth-token`; a policy that cannot be read is a failed check (reported loudly, never
"ok"), and the step exits 1 if any read failed or the job SA is still listed.

`deploy/README.md` (4B) documents the change, the verification commands (spec/roadmap.md → Phase 4
PENDING items) and the rollback (re-deploying the Phase 3 image needs the old job config: `IMAGE_TAG=<old>
B3=0 deploy.sh --apply --only iam,job,service`). **Rollback caveat:** a Phase 3 image cannot insert
builds on the `0004` schema (`builds.root_build_id` is `NOT NULL` without a server default), so a full
rollback also needs a deliberate `alembic downgrade 0003_away_mode` through the migrate job (it drops
the Phase 4 columns and tables).
