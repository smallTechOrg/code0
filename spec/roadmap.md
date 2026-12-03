# code0 — Roadmap

## What

code0 is smallTech's build agent, part of the Zer0 product line. A smallTech team member signs in with
their Zer0 identity, types an idea into a web page, answers a short friendly Q&A ("intake"), and walks
away. code0 then builds a working MVP of the idea autonomously — driving the `claude` CLI headless,
authenticated with the tenant owner's Claude Pro subscription and guided by the zero-shot-harness build
doctrine — and serves the finished MVP as a public demo link at `/apps/<build_id>/`.

While a build runs, the person sees **key highlights only** (stage milestones, slices, gate pass/fail,
commits, "needs you" question cards), a total timer and per-stage timers, and the Claude usage-limit
status ("paused: limit hit, resumes ~14:30"). code0 never streams the raw agent chat or thinking.

## Who

| Who | Zer0 role for agent `code0` | Can |
|---|---|---|
| smallTech team member who wants to try an idea | `editor` | start builds, answer intake and build questions, cancel their builds |
| teammate watching | `viewer` | see the build list, timelines, timers, demo links; cannot start or answer |
| code0 admin | `admin` | everything an editor can, plus (later) tenant settings |
| anyone with the link | none | open a finished demo at `/apps/<build_id>/` (public, no sign-in) |

## Success Criteria (product level)

- [ ] An editor can go from "type idea" to a clickable, working demo link with no terminal command.
- [ ] Intake asks at least `CODE0_INTAKE_MIN_ROUNDS` rounds of idea-specific multi-select questions (each option labelled and described) and produces a written brief the person can read.
- [ ] A build that needs an answer shows a "needs you" card; if nobody answers within `CODE0_ANSWER_TIMEOUT_MIN` minutes, the lowest-risk default is used and an `Assumed:` highlight is recorded.
- [ ] Only one build runs at a time; others wait in a visible queue with their position.
- [ ] A Claude usage-limit hit pauses the build, shows the expected resume time, and resumes on its own after the reset.
- [ ] A failed build shows a plain-English reason and the last lines of output.
- [ ] Every finished build's demo is served at `/apps/<build_id>/` and works from a fresh browser without sign-in.
- [ ] The build page shows total duration and time spent per stage, live.

## Out of Scope (whole product, until a phase below adds it)

- Streaming the full agent transcript or thinking to the UI (raw log is kept in storage only).
- MVP stacks other than a Python web app (FastAPI or Flask) with SQLite; MVPs needing other databases, Node frontends with a build step, or external paid API keys.
- Running more than one build at a time per tenant.
- Persisting demo data (demo SQLite data is ephemeral; it resets when the demo restarts).
- Billing, per-user quotas, API-key–based Claude usage.

## Phases of Development

All commands run from the repo root (`/Users/sai/workspace/code/on-the-road`). Run command for the
server: `uv run python -m code0` → **http://127.0.0.1:8001/** (port from `CODE0_PORT`, default 8001).
Tests use the real local Postgres (`CODE0_TEST_DATABASE_URL`, database `code0_test`); never SQLite.

Test-tier flags (see `spec/architecture.md` → Conventions → Tests):
- default `uv run pytest` — unit + integration using the fake CLI (`tests/fixtures/fake_claude.py`) and real Postgres.
- `CODE0_REAL_CLAUDE=1` — additionally runs the small real-CLI tests (cheap single calls). Skipped ≠ passed: gates that list this flag are BLOCKED if the CLI is not logged in.
- `CODE0_REAL_E2E=1` — the one long real end-to-end build (many minutes, burns Pro quota).

---

### Scaffold (slice S0) — runnable skeleton + the CLI spike

**Goal:** the layout in `spec/architecture.md` → `## Layout` exists as a booting skeleton, the full
Phase-1 schema is migrated, the shared core modules exist, and the **headless-question mechanism is
proven against the real `claude` CLI** before any feature slice is built.

**Owns:** `pyproject.toml`, `uv.lock`, `alembic.ini`, `.env.example`, `.gitignore`, `README.md`,
`scripts/spike_cli.py`, `src/code0/__init__.py`, `__main__.py`, `main.py`, `config.py`, `logging.py`,
`errors.py`, `db/**` (engine, models for ALL Phase-1 tables, migration `0001_initial`), `events.py`,
`questions.py`, `storage/**`, `claude/**` (`cli.py`, `limits.py`, `credentials.py`),
`askbridge/__main__.py` (spike mode only), `intake/schema.py` and `prompts/intake.md` (written exactly
per `spec/agent.md` §3 because the spike needs them; 1C takes ownership afterwards), stub routers/lifespan hooks for every slice
(`auth/routes.py`, `intake/routes.py`, `builds/routes.py`, `demos/routes.py`, `web/routes.py`, each an
empty `APIRouter` + no-op `start(app)`/`stop(app)`), stub `demos/launcher.py` (signatures from
architecture, raising `NotImplementedError`), `auth/sessions.py`, `tests/conftest.py`,
`tests/fixtures/fake_claude.py`, `tests/unit/test_smoke.py`, `tests/unit/core/**`.
Deletes the old product (see architecture → Layout → "Deleted").

**Gate (all must pass, in order):**
1. `uv sync` exits 0 (psycopg, alembic, sqlalchemy, mcp are in the main dependency block).
2. `createdb code0 2>/dev/null; createdb code0_test 2>/dev/null; uv run alembic upgrade head && uv run alembic current` → prints `0001_initial (head)`.
3. `uv run pytest -q` → green (smoke test + core unit tests: events seq, questions defaults, limits parser, storage local, cli argv/env hygiene).
4. Boot: `uv run python -m code0` (background), then `curl -s http://127.0.0.1:8001/healthz` → `{"ok": true, "db": "ok", "claude_bin": true}`.
5. **CLI spike (real claude, Pro login, no API key):** `uv run python scripts/spike_cli.py` exits 0 and prints exactly these four lines, each `PASS`:
   - `SPIKE auth PASS` — runs `env -u ANTHROPIC_API_KEY claude -p "Reply with exactly: OK" --output-format json`; asserts `is_error == false` and `result.strip() == "OK"`.
   - `SPIKE intake-json PASS` — runs one real intake round through `code0.claude.cli` with `prompts/intake.md` rendered for the idea "a shared grocery list for a flat" (`--output-format json`, no tools); asserts the result parses into the `IntakeReply` schema (`spec/agent.md` §3) with ≥2 questions, each with ≥2 options.
   - `SPIKE ask-user PASS` — runs `claude -p "Call the mcp__code0__ask_user tool with one question 'Pick a colour' (options red, blue; default red). Then reply with exactly the label(s) you received, nothing else." --output-format stream-json --verbose --disallowedTools AskUserQuestion --permission-mode bypassPermissions --mcp-config <tmp>/mcp.json --strict-mcp-config` where `mcp.json` starts `python -m code0.askbridge` in spike mode (`CODE0_ASKBRIDGE_SPIKE_ANSWER=blue`, `CODE0_ASKBRIDGE_SPIKE_DELAY_S=75`). Proof: the stream contains an `assistant` `tool_use` with `name == "mcp__code0__ask_user"`, the matching `user` `tool_result` contains `blue` and is not an error, the final `result` event's `result` contains `blue` and not `red`, and the elapsed tool time is ≥ 75 s (proves a long-blocking tool call is not killed; `MCP_TOOL_TIMEOUT` is set by `claude/cli.py`).
   - `SPIKE harness PASS` — from the same stream's `system`/`init` event, asserts the harness build skill is available: `slash_commands` contains an entry ending in `:build` from plugin `zero-shot-harness` (or `plugins` lists `zero-shot-harness`). On FAIL the script prints which fallback applies (`CODE0_HARNESS_MODE=skillfile`, `spec/agent.md` §4.3).
   The script saves the real streams to `tests/fixtures/streams/spike_ask_user.jsonl` and `tests/fixtures/intake/spike_round.json` (redacted of session ids) so unit tests replay real shapes.
6. `.env.example` lists every variable in `spec/architecture.md` → Configuration.
7. Commit `scaffold: code0 skeleton + CLI spike` and push; PR updated.

> **Assumed:** the spike's observed facts (exact init-event fields, whether `--tools ""` disables tools, the effective MCP tool timeout, the slash-command name) are recorded by the scaffold builder in `spec/agent.md` §9 "Spike results" and in `NOTES.md`. If `ask-user` FAILS, the fallback is mechanism (b) — `--permission-prompt-tool mcp__code0__approve` intercepting `AskUserQuestion` and returning the answers via `updatedInput` — and `spec/agent.md` §5 is amended before Phase 1 starts.

**How the user tests it:** nothing to click yet; the build reports the five gate outputs.

---

### Phase 1 — Idea → intake → autonomous build → live demo (local)

**Goal:** on this Mac, an editor signs in (dev login), types an idea, answers intake cards generated by
the real Claude CLI, watches a real harness-driven build progress as highlights with timers and
"needs you" cards, and opens the finished MVP at `http://127.0.0.1:8001/apps/<build_id>/`.

Capabilities delivered: `sign-in`, `intake`, `autonomous-build`, `demo-serving` (all four).

**Real vs stub in Phase 1**
- Real: dev login (local only) and the full Zer0 OIDC code path (tested against a fake issuer), roles, idea form with scope (`phase1` default, `full`), "Just build it" (skip intake), intake rounds, brief, queue (one at a time, queue position), build worker with harness, highlights timeline, total + per-stage timers, "needs you" cards with answer / "let code0 decide" / timeout default, usage-limit pause + auto-resume + status pill, cancel, failure reason + output tail, automatic demo verification with up to 2 repair attempts, on-demand demo serving at `/apps/<id>/`.
- Labelled stubs (visible, disabled, chip "Coming in a later phase"): "Notify me in Slack", "Export to GitHub", "Iterate on this build" chat box, "Give a hint & retry" on failed builds, "Download repo", tenant settings / "Claude account" panel (read-only text "smallTech owner's Claude Pro").

**Independent slices** (all start after S0; disjoint file ownership; no slice edits another's files)

| Slice | Owns | Depends on |
|---|---|---|
| **1A Auth** | `src/code0/auth/oidc.py`, `auth/dev_login.py`, `auth/routes.py`, `tests/unit/auth/**`, `tests/integration/auth/**`, `tests/fixtures/fake_issuer.py` | S0 only |
| **1B Build worker** | `src/code0/worker/**` (`__main__.py`, `session.py`, `highlights.py`, `checkpoint.py`, `failures.py`, `workspace.py`), `src/code0/askbridge/**` (extends S0 spike mode with the real HTTP mode), `src/code0/prompts/build.md`, `prompts/resume_after_limit.md`, `prompts/repair_demo.md`, `tests/unit/worker/**`, `tests/integration/worker/**`, `tests/fixtures/streams/build_*.jsonl` | S0; calls `demos.launcher.verify_snapshot` (interface fixed in architecture; tests monkeypatch it) and the bridge's `/internal/...` endpoints (contract in `spec/api.md`; 1B tests run the bridge against an in-test stub server `tests/integration/worker/internal_api_stub.py`). Real wiring with 1D/1E is proven by the Phase 1 gate e2e |
| **1C Intake** | `src/code0/intake/**` (`service.py`, `schema.py` (from S0), `routes.py`, `loop.py`), `src/code0/prompts/intake.md` (from S0), `prompts/intake_repair.md`, `tests/unit/intake/**`, `tests/integration/intake/**`, `tests/fixtures/intake/*.json` (except the spike file) | S0 only (tests answer cards through `code0.questions.answer()`, not 1D's HTTP endpoint) |
| **1D Builds API + queue** | `src/code0/builds/**` (`routes.py`, `internal_routes.py`, `queue.py`, `runner.py`, `timers.py`), `tests/unit/builds/**`, `tests/integration/builds/**`, `tests/fixtures/stub_worker.py` | S0 only (tests use `stub_worker.py`, not 1B) |
| **1E Demo serving** | `src/code0/demos/**` (`manifest.py`, `launcher.py` (replaces S0 stub), `manager.py`, `proxy.py`, `routes.py`), `tests/unit/demos/**`, `tests/integration/demos/**`, `tests/fixtures/mvp_fastapi/**`, `tests/fixtures/mvp_flask/**` | S0 only |
| **1F UI** | `src/code0/web/**` (`routes.py`, `static/*.html`, `static/*.css`, `static/*.js`), `tests/e2e/**` | API contract in `spec/api.md` only; its e2e gate runs after 1A–1E land |

**Slice gates** (each must pass before the slice is VERIFIED):
- 1A: `uv run pytest tests/unit/auth tests/integration/auth -q`
- 1B: `uv run pytest tests/unit/worker tests/integration/worker -q` (worker + askbridge driven by `fake_claude.py` replaying `build_*.jsonl`, real Postgres, real local bucket)
- 1C: `CODE0_REAL_CLAUDE=1 uv run pytest tests/unit/intake tests/integration/intake -q` (includes one real intake round via the CLI)
- 1D: `uv run pytest tests/unit/builds tests/integration/builds -q`
- 1E: `uv run pytest tests/unit/demos tests/integration/demos -q` (starts the fixture FastAPI and Flask MVPs for real, proxies `/apps/<id>/` and a nested asset path)
- 1F: `uv run pytest tests/e2e/test_ui_fake.py -q` (Playwright, live server on port 8011 with `CODE0_CLAUDE_BIN=tests/fixtures/fake_claude.py`)

**Phase 1 gate (all must pass):**
1. `uv run alembic upgrade head && uv run alembic current` against `CODE0_DATABASE_URL` → `0001_initial (head)` (or the latest revision if a slice added one).
2. Boot via `uv run python -m code0` (background, with `CODE0_DEV_LOGIN=1`) → `curl -s http://127.0.0.1:8001/healthz` ok; dev-login and fetch home: `curl -s -c "$TMPDIR/c0" -o /dev/null -d 'email=gate@smalltech.in&name=Gate&role=editor' http://127.0.0.1:8001/auth/dev && curl -s -b "$TMPDIR/c0" http://127.0.0.1:8001/ | grep -q 'data-testid="idea-form"'`; `curl -sf http://127.0.0.1:8001/static/app.css | head -c1` and the same for `/static/app.js` return non-empty.
3. `uv run pytest -q` → all unit + integration green (fake CLI, real Postgres).
4. `uv run pytest tests/e2e/test_ui_fake.py -q` → headless browser walks: dev login → idea → intake cards (fake CLI) → answer → build timeline shows `Spec written`, `Slice 1`, `Gate passed`, a needs-you card that the test answers, `Demo ready` → clicking the demo link shows the fixture MVP's page text.
5. **Real end-to-end:** `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_build.py -q -s` → with the real CLI and the installed harness: creates a build for idea "a todo list: an API to add/list/complete todos and one HTML page to use it", intake limited to one question round answered with "let code0 decide", then the brief (`CODE0_INTAKE_MIN_ROUNDS=1 CODE0_INTAKE_MAX_ROUNDS=2`), scope `phase1`; polls until terminal (timeout 3 h; usage-limit pauses extend it); asserts status `succeeded`, a `demo_ready` highlight exists, `GET /apps/<id>/` returns 200 HTML, and an HTTP round-trip through the MVP (add a todo via its API under `/apps/<id>/`, list it back) returns the added text. Also asserts ≥1 `gate_pass` and ≥1 `commit` highlight and no raw transcript text in `/api/builds/<id>` responses.
6. Observability: the server log for the run in (5) contains JSON lines `event=request` (method, path, status, latency_ms), `event=claude_call` (kind, model, duration_ms, is_error) and `event=highlight` (build_id, kind).
7. Working tree clean, `phase-1: …` committed and pushed, README updated with run/test commands and the dev-login note.

**How the user tests it:** open http://127.0.0.1:8001/ → "Dev sign-in" (pick role editor) → type an idea → answer 3+ rounds of cards (or tick "Just build it") → read the brief → watch the build page: stage chips, timers ticking, highlights appearing; answer a "needs you" card if one appears, or leave it and see `Assumed:` after the timeout → when "Demo ready" appears, click the link and use the MVP. Sign in again as `viewer` in a private window: same pages, no answer/cancel buttons. Labelled stubs: Slack notify, GitHub export, Iterate, Hint & retry, Download repo, Claude account panel.

---

### Phase 2 — code0 in the cloud (Cloud Run service + build jobs + GCS + resume)

**Goal:** the team uses code0 at its Cloud Run URL with real Zer0 sign-in; each build runs as a Cloud Run
Job execution; work survives job interruption; demos load on demand from GCS.

Capabilities: `sign-in` (real Zer0 OIDC in production, dev login refused), `autonomous-build`
(CloudRunJobRunner, checkpoint/resume from GCS after interruption, queue chaining without a live
service instance), `demo-serving` (snapshots from GCS on a cold service instance).

**Slices:** 2A `storage/gcs.py` + storage selection; 2B `builds/runner_cloudrun.py` (Jobs API `run` with
overrides `args=["worker","run",<id>]`, execution name stored in `runner_ref`) + worker-side "on finish,
ask the service to dispatch next" call; 2C worker resume-from-checkpoint (restore repo bundle, `--resume`
when the session file exists in the restored `~/.claude` snapshot, else a fresh session with
`prompts/resume_from_checkpoint.md`); 2D `deploy/` (Dockerfile with Python+uv, Node + `@anthropic-ai/claude-code`, git, harness
plugin baked in via `claude plugin marketplace add smallTechOrg/zero-shot-harness && claude plugin install zero-shot-harness@zero-shot-harness`; `deploy/deploy.sh` for service + job, Secret Manager `code0-claude-oauth-token` → `CLAUDE_CODE_OAUTH_TOKEN`, `code0-zer0-client-secret`, `code0-session-secret`; Cloud SQL `ai-agent-db` database `code0` via private IP; Zer0 client registration `code0=https://<url>/auth/zer0/callback`).

**Gate:** `uv run pytest -q` green, plus `CODE0_REAL_E2E=1 CODE0_E2E_BASE_URL=https://<service-url> uv run pytest tests/e2e/test_real_build.py -q -s` against the deployed service (sign-in via a Zer0 test session cookie minted by the test from a dedicated editor account), plus a forced-interrupt test: cancel the job execution mid-build via `gcloud run jobs executions cancel`, start a new execution, assert the build resumes and reaches `succeeded` with the earlier commits intact.

**How the user tests it:** sign in with Google via Zer0 at the service URL; run a build; close the laptop; come back to a demo link.

---

### Phase 3 — Away mode + recovery

**Goal:** builds that need you or fail don't waste the day.

Capabilities: Slack/Zer0 notifications (needs-you, finished, failed — via Zer0's Slack hub, recipient
mapped by Zer0 `sub`); "give a hint & retry" (resume from the last checkpoint with the hint injected,
`claude --resume <session_id>` or a fresh session on the checkpointed repo); partial demo on failure (serve
the last commit whose gate passed); per-build answer-timeout override in the idea form.

**Gate:** `uv run pytest -q` + `CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_hint_retry.py -q -s` (a build forced to fail by an impossible constraint, then retried with a hint, reaches `succeeded`).

---

### Phase 4 — Iterate, export, integrate

**Goal:** a finished build becomes a living project.

Capabilities: continue chatting with a finished build to change it (iterate → new build revision on the
same repo, which generalises to modifying existing codebases); GitHub export (create repo under
smallTechOrg, push the bundle); MCP agent surface so Zer0 can start/list builds for a Slack user
(identity per `zer0/spec/identity.md` section A, `editor`+ for start); per-tenant Claude logins (tenant
settings page, admin-only, token stored in Secret Manager per tenant behind `ClaudeCredentialProvider`).

**Gate:** `uv run pytest -q` + `CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_iterate.py -q -s`.
