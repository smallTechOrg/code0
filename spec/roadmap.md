# code0 — Roadmap

## What

code0 is smallTech's build agent, part of the Zer0 product line. A smallTech team member signs in with
their Zer0 identity, types an idea into a web page, answers a short friendly Q&A ("intake"), and walks
away. code0 then builds a working MVP of the idea autonomously — driving the `claude` CLI headless,
authenticated with the tenant owner's Claude Pro subscription and guided by the zero-shot-harness build
doctrine — and serves the finished MVP as a public demo link at `/apps/<build_id>/` (from Phase 5 on a
separate demos origin, `CODE0_DEMOS_URL`).

While a build runs, the person sees **key highlights only** (stage milestones, slices, gate pass/fail,
commits, "needs you" question cards), a total timer and per-stage timers, and the Claude usage-limit
status ("paused: limit hit, resumes ~14:30"). code0 never streams the raw agent chat or thinking.

## Who

| Who | Zer0 role for agent `code0` | Can |
|---|---|---|
| smallTech team member who wants to try an idea | `editor` | start builds, answer intake and build questions, cancel their builds |
| teammate watching | `viewer` | see the build list, timelines, timers, demo links; cannot start or answer |
| code0 admin | `admin` | everything an editor can, plus tenant settings (the team's Claude login, Phase 4) |
| Zer0 (on behalf of a Slack user) | the Slack user's role, sent as `X-Zer0-Identity` | list/get builds (`viewer`), start a build (`editor`) — Phase 4 |
| anyone with the link | none | open a finished demo at `/apps/<build_id>/` (public, no sign-in; Phase 5: on the demos origin, where a demo page can never act with a visitor's code0 session) |

## Success Criteria (product level)

- [ ] An editor can go from "type idea" to a clickable, working demo link with no terminal command.
- [ ] Intake asks at least `CODE0_INTAKE_MIN_ROUNDS` rounds of idea-specific multi-select questions (each option labelled and described) and produces a written brief the person can read.
- [ ] A build that needs an answer shows a "needs you" card; if nobody answers within `CODE0_ANSWER_TIMEOUT_MIN` minutes, the lowest-risk default is used and an `Assumed:` highlight is recorded.
- [ ] Only one build runs at a time; others wait in a visible queue with their position.
- [ ] A Claude usage-limit hit pauses the build, shows the expected resume time, and resumes on its own after the reset.
- [ ] A failed build shows a plain-English reason and the last lines of output.
- [ ] Every finished build's demo is served at `/apps/<build_id>/` and works from a fresh browser without sign-in.
- [ ] The build page shows total duration and time spent per stage, live.
- [ ] (Phase 3) With "Notify me in Slack" on, the build's creator gets exactly one Zer0 notification per needs-you card, per success and per failure of that build.
- [ ] (Phase 3) A failed build can be retried with a hint; it continues on the same build page from its last checkpoint and its earlier commits are kept.
- [ ] (Phase 3) A failed build that had a commit whose checks passed serves that commit at `/apps/<build_id>/`.
- [ ] (Phase 4) A finished build can be changed by chat; each change is a new revision with its own demo link that starts from the previous revision's code.
- [ ] (Phase 4) A build session on Cloud Run cannot read the database or any other build's stored files.
- [ ] (Phase 5) A demo page's scripts cannot read or act with the visitor's code0 session, and demo code never runs where code0's secrets live.
- [ ] (Phase 5) With nobody using code0, a queued build starts within ~1 minute of the usage limit resetting, and an unanswered intake card turns into defaults within ~1 minute of its deadline.

## Out of Scope (whole product, until a phase below adds it)

- Streaming the full agent transcript or thinking to the UI (raw log is kept in storage only).
- MVP stacks other than a Python web app (FastAPI or Flask) with SQLite; MVPs needing other databases, Node frontends with a build step, or external paid API keys.
- Running more than one build at a time per tenant.
- Persisting demo data (demo SQLite data is ephemeral; it resets when the demo restarts).
- Billing, per-user quotas, API-key–based Claude usage.
- Answering question cards from inside Slack (notifications link to the build page; answers happen there).
- Importing an arbitrary existing repository (Phase 4 iterates only on code0's own builds; see Phase 4 → "Scope decision").
- Signing in people from more than one Zer0 tenant per deployment (data and Claude logins are keyed by tenant so this can come later).

## Phases of Development

All commands run from the repo root (`/Users/sai/workspace/code/on-the-road`). Run command for the
server: `uv run python -m code0` → **http://127.0.0.1:8001/** (port from `CODE0_PORT`, default 8001).
Tests use the real local Postgres (`CODE0_TEST_DATABASE_URL`, database `code0_test`); never SQLite.

Test-tier flags (see `spec/architecture.md` → Conventions → Tests):
- default `uv run pytest` — unit + integration using the fake CLI (`tests/fixtures/fake_claude.py`) and real Postgres.
- `CODE0_REAL_CLAUDE=1` — additionally runs the small real-CLI tests (cheap single calls). Skipped ≠ passed: gates that list this flag are BLOCKED if the CLI is not logged in.
- `CODE0_REAL_E2E=1` — the one long real end-to-end build (many minutes, burns Pro quota).

**Rules for Phases 3, 4 and 5** (they apply to every slice gate below; Phase 5 relaxes file ownership,
see its preamble):

- **Strictly sequential.** Slices are built one at a time, in the listed **build order**, on the
  owner's single Claude Pro quota (NOTES.md: a parallel fan-out lost a whole phase to one limit hit).
  File ownership is still disjoint: no slice edits a file another slice of the same phase owns. A
  phase's first slice ("foundations") writes the phase's schema, settings and stub modules with fixed
  signatures — the same pattern S0 used — and the later slice that owns a stub replaces it.
- **Fresh test database per gate run.** Every pytest gate runs against its own, new, empty database
  named `code0_<slice>_<n>_test` (`<slice>` = the slice id in lower case, e.g. `3a`; `<n>` = the gate
  attempt, starting at 1 and bumped on every re-run so no attempt inherits another's state):

  ```sh
  createdb code0_3a_1_test
  CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_3a_1_test?host=/tmp' uv run pytest -q
  ```

  The name ends in `_test`, so `tests/conftest.py` accepts it (and drops/recreates its `public`
  schema). Gates below are written with `n = 1`.
- **Migrations are never applied to the dev database (`code0`) by a build.** A slice that adds a
  migration proves it on a scratch database instead:

  ```sh
  createdb code0_<slice>_<n>_mig
  export CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_<slice>_<n>_mig?host=/tmp'
  uv run alembic upgrade head && uv run alembic current        # → '<new revision> (head)'
  uv run alembic downgrade -1 && uv run alembic upgrade head   # round-trip
  ```

  Applying it to `code0` is a human step in the phase's test-handoff (`uv run alembic upgrade head`).
- **Every external integration has a fake** under `tests/fixtures/`; the real path is marked
  **PENDING-DEPLOY** (needs a deploy/IAM/secret change by the operator) or **PENDING-HUMAN** (needs a
  person outside this repo: a Zer0 change, a GitHub credential, an owner decision). Each phase lists
  its PENDING items. Nothing in a build creates resources in GCP, Zer0, Slack or GitHub.
- **Real-CLI budget:** one real e2e run per phase gate (re-run only after a fix). Slice gates use the
  fake CLI only.
- **Stubs:** a stub that a phase replaces becomes real UI with coverage in `tests/e2e/test_ui_fake.py`
  (fake CLI); stubs not delivered stay labelled "Coming in a later phase".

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
   - `SPIKE harness PASS` — from the same stream's `system`/`init` event, asserts the harness build skill is available: `slash_commands` contains `zero-shot-harness:zero-shot-build` (or `plugins` lists `zero-shot-harness`). On FAIL the script prints which fallback applies (`CODE0_HARNESS_MODE=skillfile`, `spec/agent.md` §4.3).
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
| **1B Build worker** | `src/code0/worker/**` (`__main__.py`, `session.py`, `highlights.py`, `checkpoint.py`, `failures.py`, `workspace.py`), `src/code0/askbridge/**` (extends S0 spike mode with the real HTTP mode), `src/code0/prompts/build.md`, `prompts/resume_after_limit.md`, `prompts/repair_demo.md`, `tests/unit/worker/**`, `tests/integration/worker/**`, `tests/fixtures/streams/build_*.jsonl` | S0; calls `demos.launcher.verify_snapshot` (interface fixed in architecture; tests monkeypatch it) and the bridge's `/internal/...` endpoints (contract in `spec/api.md`; in Phase 1, 1B tests ran the bridge against an in-test stub of the internal API; since 4B there is no stub — every worker integration test runs the real worker as a DB-less subprocess against a live service via `tests/fixtures/worker_harness.py` + `tests/fixtures/worker_shim.py`). Real wiring with 1D/1E is proven by the Phase 1 gate e2e |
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
4. `uv run pytest tests/e2e/test_ui_fake.py -q` → headless browser walks: dev login → idea → intake cards (fake CLI) → answer → build timeline shows `Spec written`, `Slice 1`, `Gate passed` (since UI polish round 1: `Building part 1`, `Tests passed (N)` — spec/agent.md §6), a needs-you card that the test answers, `Demo ready` → clicking the demo link shows the fixture MVP's page text.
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

**Gate:** `uv run pytest -q` green, plus (PENDING-DEPLOY, after the human steps in `deploy/README.md`)
`CODE0_REAL_E2E=1 CODE0_E2E_BASE_URL=https://code0-870371939888.us-central1.run.app CODE0_E2E_SESSION_COOKIE='<code0_session value>' uv run pytest tests/e2e/test_real_build.py -q -s`
against the deployed service. The test does **not** mint anything: the deployed service has no dev
login, so a person signs in through Zer0 as the dedicated editor account in a browser and copies the
`code0_session` cookie value into `CODE0_E2E_SESSION_COOKIE` (the test fails fast without it). Plus the
forced-interrupt check from `deploy/README.md` → "PENDING-DEPLOY gates": cancel the job execution
mid-build via `gcloud run jobs executions cancel`; the service sees the execution dead, re-queues the
build and starts a new execution; the build resumes and reaches `succeeded` with the earlier commits
intact.

**How the user tests it:** sign in with Google via Zer0 at the service URL; run a build; close the laptop; come back to a demo link.

---

### Phase 3 — Away mode + recovery

**Goal:** a person can start a build and walk away: code0 tells them in Slack when it needs them,
finishes or fails; a failed build can be rescued with a one-line hint instead of starting over; a
failed build still shows the last version that passed its checks; and each build can say how long
code0 waits for answers before deciding itself.

Capabilities: `notifications` (new), `hint-retry` (new), `autonomous-build` (partial demo on failure,
per-build answer timeout), `demo-serving` (serving a chosen commit). Contracts: spec/api.md →
"Phase 3", spec/data.md → migration `0003_away_mode`, spec/agent.md §4.7 (hint & retry), §11
(notifications), spec/architecture.md → "Notifications", "Partial demos", spec/ui.md → Phase 3.

**Real vs stub after Phase 3**
- Real: "Notify me in Slack" (idea-form checkbox that remembers the person's last choice + a toggle on
  the build page), answer-timeout select in the idea form, "Give a hint & retry" on failed builds (with
  hint history), partial-demo link on failed builds. Notifications go out through the `Notifier` chosen
  by `CODE0_NOTIFIER`; locally `log` (a JSON log line) or the fake Zer0 endpoint in tests.
- Still labelled stubs: "Export to GitHub", "Download repo", "Iterate on this build" chat box,
  "Settings" / Claude account panel (all real since Phase 4; no labelled stubs remain).

**Build order (strictly sequential):** 3A → 3B → 3C → 3D → 3E.

| Slice | Owns (no other Phase-3 slice edits these) | Depends on |
|---|---|---|
| **3A Foundations + per-build answer timeout** | `src/code0/db/migrations/versions/0003_away_mode.py` (new), `src/code0/db/models.py`, `src/code0/config.py`, `.env.example`, `src/code0/main.py` (registers 3B–3D routers/loops), `src/code0/questions.py` (card deadline from the build's `answer_timeout_min`), `src/code0/intake/routes.py` (`POST /api/builds` accepts `notify`, `answer_timeout_min`; stores `users.notify_default`), `src/code0/intake/service.py` (sets `notify`/`answer_timeout_min` on the row `queue.create_build` returns — no `queue.py` edit, 3D owns it), `src/code0/claude/cli.py` (`MCP_TOOL_TIMEOUT` from the max allowed timeout; call kind `retry`), `src/code0/worker/workspace.py` (bridge `CODE0_ANSWER_TIMEOUT_MIN` = the build's effective timeout), `src/code0/builds/routes.py` (BuildSummary/BuildDetail Phase-3 fields), **stubs** with the signatures in spec/architecture.md: `src/code0/notify/__init__.py`, `notify/routes.py` (empty router), `notify/loop.py` (no-op `start/stop`, `sweep()` returning 0), `src/code0/builds/retry.py` (empty router), `src/code0/demos/partial.py` (`describe()` returning `None`); tests `tests/unit/core/test_migration_0003.py`, `tests/unit/core/test_answer_timeout.py`, `tests/integration/builds/test_phase3_fields.py`, `tests/integration/intake/test_answer_timeout.py` | Phase 2 |
| **3B Notifications** | `src/code0/notify/**` (replaces the 3A stubs: `base.py` Notifier + Notification, `zer0.py` Zer0HubNotifier, `log.py` LogNotifier + NullNotifier, `outbox.py` sweep, `messages.py` deterministic texts, `loop.py`, `routes.py`), `src/code0/auth/routes.py` (`/api/me` gains `prefs`, `notify_available`), `src/code0/builds/internal_routes.py` (`/finished` runs one bounded `notify.outbox.sweep(budget_s=5, build_id=<caller>)` before answering — the calling build's rows first), `tests/fixtures/fake_zer0_notify.py` (new), `tests/unit/notify/**`, `tests/integration/notify/**` | 3A |
| **3C Partial demo** | `src/code0/demos/partial.py` (replaces the stub), `src/code0/demos/launcher.py` (`prepare(..., ref=None)` checks out a commit), `src/code0/demos/manager.py` (state still keyed by `build_id`, each state stores its ref; partial folders `<id>@<sha>`; a running partial re-checks its ref at most every 2 s and restarts on a ref change, so `main` replaces it; commit events whose sha is not 4–40 hex chars are ignored), `src/code0/demos/routes.py` (serves the partial ref for failed / retrying builds), `tests/unit/demos/test_partial.py`, `tests/integration/demos/test_partial_demo.py`, `tests/fixtures/streams/build_partial_fail.jsonl` | 3A |
| **3D Hint & retry** | `src/code0/builds/retry.py` (replaces the stub: `POST /api/builds/{id}/retry`), `src/code0/builds/queue.py` (`failed → queued` retry transition; only a retry's dispatch sets `attempt_started_at`), `src/code0/usertext.py` (new: shared `strip_user_tags`; `src/code0/intake/service.py` switched to it), `src/code0/main.py` (only `BodySizeLimitMiddleware`: 1 MiB cap on `/api/`, `/auth/`, `/internal/` → 413 `payload_too_large` — added in the 3D re-audit; 3A owns the rest of `main.py`, and the order is sequential), `tests/unit/core/test_usertext.py`, `tests/unit/core/test_body_limit.py`, `src/code0/builds/timers.py` (`active_seconds(..., since=attempt_started_at)` for the per-attempt cap; displayed totals unchanged), `src/code0/worker/session.py` (retry start path), `src/code0/worker/checkpoint.py` (final snapshot writes `state.json` + session snapshot even before the first commit), `src/code0/worker/failures.py` (`SESSION_LEVEL_KINDS`), `src/code0/prompts/retry_with_hint.md` (new), `tests/unit/builds/test_retry_rules.py`, `tests/integration/builds/test_retry_api.py`, `tests/integration/worker/test_retry_worker.py`, `tests/fixtures/streams/build_blocked.jsonl`, `tests/fixtures/streams/retry_success.jsonl` | 3A (3C only for the "partial demo stays served while retrying" assertion) |
| **3E UI + e2e** | `src/code0/web/**` (`static/index.html`, `build.html`, `home.js`, `build.js`, `app.js`, `app.css`), `tests/e2e/**` (`test_ui_fake.py` additions, `e2e_support.py`, new `test_hint_retry.py`), `README.md` | 3A–3D |

**Slice gates** (fresh DB per run; `n` bumped on re-runs):
- 3A: `createdb code0_3a_1_mig && export CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_3a_1_mig?host=/tmp' && uv run alembic upgrade head && uv run alembic current | grep -q '0003_away_mode (head)' && uv run alembic downgrade 0002_resume_attempts && uv run alembic upgrade head && unset CODE0_DATABASE_URL && createdb code0_3a_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_3a_1_test?host=/tmp' uv run pytest -q`
  — must include: a card created for a build with `answer_timeout_min=5` gets `deadline_at = created_at + 5 min` (intake and build cards); `null` uses `CODE0_ANSWER_TIMEOUT_MIN`; values outside `{5, 15, 30, 60, 120, 240, 480}` → 422; `.code0/mcp.json` carries the build's effective timeout; `MCP_TOOL_TIMEOUT` = `(max(480, CODE0_ANSWER_TIMEOUT_MIN) + 10) * 60000`; BuildDetail exposes every Phase-3 field with its default.
- 3B: `createdb code0_3b_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_3b_1_test?host=/tmp' uv run pytest -q`
  — must include, against `fake_zer0_notify.py`: a `needs_you` event on a `notify=true` build → exactly one POST with the contract body (spec/api.md → "Outbound: Zer0 notify") and HTTP Basic `code0:<client secret>`; a `status` event to `succeeded` and one to `failed` likewise (one POST each, even though a success also writes `demo_ready` and `done`); a `notify=false` build → none; toggling on later sends nothing for earlier events; a 503 then 202 → `sent` after a retry; a 200 `{"delivered": false}` → `failed`, not retried; the sweep run twice (or by two processes) sends once (unique `(build_id, event_seq)`); `POST /internal/builds/{id}/finished` sends the `succeeded` notification before answering; no token or secret in logs.
- 3C: `createdb code0_3c_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_3c_1_test?host=/tmp' uv run pytest -q`
  — must include: the gated-commit rule table (spec/architecture.md → "Partial demos"); a failed build whose bundle holds the `mvp_fastapi` fixture at commit A (preceded by a `gate_pass`) and a broken commit B (no gate) → `GET /apps/<id>/` serves A's page text and BuildDetail `partial_demo.sha` = A; a failed build without a gated commit → 404 page "No demo for this build"; after the build turns `succeeded`, the running partial demo is replaced by `main`.
- 3D: `createdb code0_3d_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_3d_1_test?host=/tmp' uv run pytest -q`
  — must include: retry rules (editor only; `failed` only; hint 3–2000 chars, a raw hint over 8000 chars → 422 before cleaning; `retry_count < CODE0_MAX_RETRIES` else 409; build goes to the back of the queue); the worker (fake CLI) on a `agent_blocked` failure with a session snapshot runs `--resume <session_id>` with `retry_with_hint.md` containing the hint inside `<user_text>`; on `crashed` it runs a fresh session on the restored repo with `build.md` + `retry_with_hint.md`; a build that failed before any commit retries on a fresh workspace (under LocalRunner: on the existing local workspace when it is a git repo — spec/agent.md §4.7); `--resume` failing before `init` falls back once to a fresh session; the timeout cap counts from `attempt_started_at`; the retried build reaches `succeeded` and its earlier commits are intact.
- 3E: `createdb code0_3e_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_3e_1_test?host=/tmp' uv run pytest tests/e2e/test_ui_fake.py -q`

**Phase 3 gate (all must pass, in order):**
1. Migration on a scratch DB (never `code0`): `createdb code0_3_gate_1_mig && CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_3_gate_1_mig?host=/tmp' uv run alembic upgrade head && CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_3_gate_1_mig?host=/tmp' uv run alembic current` → `0003_away_mode (head)`.
2. `createdb code0_3_gate_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_3_gate_1_test?host=/tmp' uv run pytest -q` → green (includes `test_ui_fake.py`).
3. `uv run pytest tests/e2e/test_ui_fake.py -q` (same env as 2) walks, headless, with the fake CLI and `CODE0_NOTIFIER=zer0` pointed at `fake_zer0_notify.py`: idea form with "Notify me in Slack" ticked and "Decide for me after 5 minutes" → the needs-you card's countdown shows a deadline 5 min after the card's creation → the fake received a `needs_you` notification for the dev user's `sub` → answer → `Demo ready` → the fake received `succeeded`. Second build (scenario `build_partial_fail.jsonl`: gate pass, commit, broken commit, failure) → failure panel shows "Open partial demo", which shows the fixture MVP's page text → type a hint, "Retry with this hint" → timeline shows the retry highlight → `Demo ready`. The labelled stubs that remain (Export, Download, Iterate, Settings) are still visible and disabled.
4. **Real e2e (one run):** `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_hint_retry.py -q -s` — local server on port 8013, own database `code0_3e_real_test` (recreated by the test), real CLI + installed harness. To spend minimal quota the test **does not run intake**: it creates the build in the test process with a fixed brief and enqueues it (same DB). The brief's Constraints line is the impossible constraint: *"The home page must show the unlock word. The unlock word is not known yet; it will be given later as a hint. Without it do not plan or write anything: end at once with `CODE0_BLOCKED unlock word missing`."* Asserts: the first attempt ends `failed` with `failure_kind = agent_blocked` within 15 min (if it doesn't fail, the test fails with "constraint ignored"); `POST /api/builds/<id>/retry {"hint": "The unlock word is <random word>. Put it on the home page."}` → 202; the build passes through `queued`/`running` again and reaches `succeeded` (timeout 3 h; limit pauses extend it); the server or worker log has a `claude_call` with `kind=retry` (the worker writes it); `GET /apps/<id>/` returns 200 HTML containing the random word; ≥ 1 `gate_pass` and ≥ 1 `commit` highlight after the retry highlight.
5. Working tree clean, `phase-3: …` committed and pushed; README documents `CODE0_NOTIFIER`, the hint & retry flow and the human step "apply `0003_away_mode` to `code0`".

**PENDING items (Phase 3)**
- **PENDING-HUMAN (Zer0):** Zer0 has no agent → person notify endpoint today (its spec only defines
  Zer0 → agent MCP calls and agent sign-in). Zer0 must add `POST /api/agents/notify` exactly as specified
  in spec/api.md → "Outbound: Zer0 notify" (HTTP Basic with the agent's OIDC client credentials,
  recipient by Zer0 `sub`, delivery as a Slack DM through the person's `slack_user_link`, dedupe by
  `dedupe_key`). code0 never edits Zer0.
- **PENDING-DEPLOY:** new image + `code0-migrate` run for `0003_away_mode` (now subsumed by the Phase 4
  deploy: `alembic upgrade head` applies `0003` and `0004` in one run); service env
  `CODE0_NOTIFIER=zer0` (and `CODE0_ZER0_NOTIFY_URL` only if Zer0 picks another path) once the Zer0
  endpoint is live. The service already holds `CODE0_ZER0_CLIENT_SECRET`; no new secret.
- **PENDING-HUMAN:** apply `0003_away_mode` to the local dev DB `code0` (`uv run alembic upgrade head`;
  after Phase 4 the same command goes straight to `0004_living_projects`).

**How the user tests it:** apply the migration (above), run with `CODE0_NOTIFIER=log`, sign in (dev),
tick "Notify me in Slack" and pick "Decide for me after 5 minutes", start a build; the server log shows
`event=notify` lines (kind `needs_you`, `succeeded`/`failed`, status). Leave a needs-you card: after
5 min it shows `Assumed: …`. For recovery, start a build whose idea contains an impossible demand (e.g.
"it must be written in COBOL"): when it fails, open the partial demo if one is offered, type a hint
("ignore the COBOL rule, use the normal stack") and press "Retry with this hint"; the same build page
continues to `Demo ready`. Labelled stubs: Export to GitHub, Download repo, Iterate, Settings.

---

### Phase 4 — Iterate, export, integrate

**Goal:** a finished build becomes a living project: the team keeps changing it by chat (each change
is a new revision with its own demo), takes the code to GitHub or downloads it, starts and checks
builds from Slack through Zer0, and each tenant builds on its own Claude login — on a worker that
holds no database credentials and can reach only its own build's files.

Capabilities: `iterate` (new), `export` (new: GitHub export + Download repo), `zer0-agent` (new: MCP
surface for Zer0), `tenant-settings` (new: per-tenant Claude login), plus the **B3 structural fix** to
`autonomous-build` (worker → internal API only). Contracts: spec/api.md → "Phase 4", spec/data.md →
migration `0004_living_projects`, spec/agent.md §4.8 (iterate), §4.9 (worker over the internal API),
spec/architecture.md → "Worker isolation (B3)", "GitHub export", "Zer0 MCP surface", "Tenant Claude
logins", spec/ui.md → Phase 4.

**Prerequisite — the B3 structural fix (slice 4B) is built and VERIFIED before per-tenant logins
(4C) and before anything else in Phase 4 touches the worker.** Rationale: spec/architecture.md →
Security notes → "What a Cloud Run build session can reach". Per-tenant Claude logins make tenants
separate parties; the accepted single-tenant risk (a build session can read the whole database and
bucket) stops being acceptable at that moment. After 4B the worker holds no DB credentials and no
secrets, talks only to the service's internal API with its per-build token, and reads/writes only its
own build's storage prefix through short-lived, service-issued signed URLs.

**Scope decision — importing an arbitrary repo is OUT of scope for Phase 4.** Iterate always starts
from a code0 build's own `repo.bundle`. The design is ready for it (a revision starts from a
`base.bundle` that need not come from code0, and `prompts/iterate.md` already handles a repo with no
`spec/`), but an import needs read access to private GitHub repos, a size/stack gate (code0 can only
serve uv-managed Python apps with a `code0.json`), and a manifest-adoption step — a later phase.

**Real vs stub after Phase 4:** everything is real. "Iterate on this build" chat box (revision
history = the chat's memory), "Export to GitHub" (needs `CODE0_GITHUB_TOKEN`; without it the button
says "GitHub export isn't set up yet"), "Download repo" (zip), "Settings" (admins) with the Claude
login panel. No labelled stubs remain.

**Build order (strictly sequential):** 4A → 4B → 4C → 4D → 4E → 4F → 4G.

| Slice | Owns (no other Phase-4 slice edits these) | Depends on |
|---|---|---|
| **4A Foundations** | `src/code0/db/migrations/versions/0004_living_projects.py` (new), `src/code0/db/models.py`, `src/code0/config.py`, `.env.example`, `pyproject.toml` + `uv.lock` (adds `cryptography` explicitly, `google-cloud-secret-manager`), `src/code0/main.py` (registers 4B–4F routers/mounts), `src/code0/builds/routes.py` (BuildSummary/BuildDetail Phase-4 fields: revision, lineage, origin, exports), **stubs** with the signatures in spec/architecture.md: `src/code0/builds/iterate.py` (empty router + `create_revision` raising `NotImplementedError`), `src/code0/worker/iterate.py` (`prepare_workspace`, `render_prompt` raising `NotImplementedError`), `src/code0/export/__init__.py`, `export/routes.py` (empty router), `src/code0/tenants/__init__.py`, `tenants/routes.py` (empty router), `src/code0/zer0/__init__.py`, `zer0/server.py` (`mount(app)` no-op → `/mcp` 404); tests `tests/unit/core/test_migration_0004.py`, `tests/integration/builds/test_phase4_fields.py` | Phase 3 |
| **4B B3 structural fix: worker → internal API only** | `src/code0/worker/**` **except** `worker/iterate.py` and `worker/highlights.py` (`__main__.py` claim instead of token/mint, `api.py` new internal-API client, `session.py`, `checkpoint.py`, `token.py` (finished nudge only), `workspace.py`, `claude_session.py`, `failures.py` (`done_line` also accepts `CODE0_DONE revision=N`)), `src/code0/builds/internal_routes.py`, `src/code0/builds/worker_ops.py` (new: the state transitions the worker used to do in SQL), `src/code0/builds/queue.py` (dispatch issues a one-time claim code), `src/code0/builds/runner.py`, `src/code0/builds/runner_cloudrun.py`, `src/code0/storage/**` (new `service.py` ServiceBucket, new `grants.py`, new `chunklog.py` (the chunked-log buffer shared by `GcsBucket` and `ServiceBucket`), `local.py` numbered chunks + local blob signing, `gcs.py` V4 signed URLs, `base.py`, `__init__.py`), `src/code0/claude/cli.py` (`child_env(..., credential_env=)`; call kinds `iterate`, `credential_check`), `src/code0/demos/launcher.py` (verify uses whatever `Storage` it is given; no DB import), `src/code0/main.py` (only the request body cap: exempt `/internal/blob/` from `BODY_CAP_PREFIXES` / `BodySizeLimitMiddleware` — built as `BODY_CAP_EXEMPT_PREFIXES`, with the blob route's own 2 GiB per-object cap — so a multi-MB blob PUT never gets the 1 MiB 413; 4A owns the rest of `main.py`, and the order is sequential), `src/code0/usertext.py` (4B moved `clean_hint` there, so the worker's `render_retry_prompt` no longer imports `code0.builds.queue`, which imports the DB engine; `strip_user_tags` stays as is). 4B also moves the Phase-3 retry hand-over into the claim (`retry_pending` cleared server-side, `WorkerBuild.retry`) and wires the iterate seam: `session.py` calls `worker.iterate.prepare_workspace` / `render_prompt` (4A stubs; 4B's tests monkeypatch them) when `parent_build_id` is set and the build has no checkpoint of its own. Files: `deploy/deploy.sh`, `deploy/README.md`, `tests/unit/deploy/test_deploy_static.py`, `tests/fixtures/fake_gcs.py` (XML-API signed PUT/GET), `tests/fixtures/stub_worker.py`, `tests/unit/worker/**`, `tests/integration/worker/**`, `tests/unit/storage/**`, `tests/integration/builds/test_worker_api.py` (new), `tests/integration/builds/test_token_guard.py`, `tests/integration/builds/test_cloudrun_flow.py` | 4A |
| **4C Per-tenant Claude logins** | `src/code0/tenants/**` (replaces the stub: `store.py` TenantCredentialStore + DbEncryptedStore + SecretManagerStore, `service.py` incl. `require_claude_login(tenant)` raising the 409 `AppError` — also called by 4D's `create_revision` and 4F's `start_build`, `routes.py`), `src/code0/claude/credentials.py` (TenantCredentialProvider), `src/code0/intake/service.py` + `src/code0/intake/routes.py` (refuse a build when the tenant has no Claude login), `tests/fixtures/fake_secretmanager.py` (new, REST), `tests/unit/tenants/**`, `tests/integration/tenants/**` | 4B (**hard**: the claim response is the only way a worker gets Claude credentials) |
| **4D Iterate** | `src/code0/builds/iterate.py` (replaces the stub), `src/code0/worker/iterate.py` (replaces the stub), `src/code0/worker/highlights.py` (rule 22), `src/code0/prompts/iterate.md` (new), `src/code0/prompts/_rules.md` (new: the BINDING STACK / BASE PATH / RUN MANIFEST blocks moved out of `build.md`), `src/code0/prompts/build.md` (renders `{{rules}}`; text otherwise unchanged), `src/code0/prompts/__init__.py` (`render()` supplies `rules` from `_rules.md`), `tests/unit/iterate/**`, `tests/integration/iterate/**`, `tests/fixtures/streams/iterate_*.jsonl` | 4B (worker seam), 4C (`require_claude_login`), 4A |
| **4E GitHub export + Download repo** | `src/code0/export/**` (`github.py` GitHubClient + HttpGitHubClient, `service.py`, `download.py`, `routes.py` replaces the stub), `tests/fixtures/fake_github.py` (new), `tests/unit/export/**`, `tests/integration/export/**` | 4A |
| **4F Zer0 MCP surface** | `src/code0/zer0/**` (`identity.py` X-Zer0-Identity verifier, `tools.py`, `server.py` replaces the stub), `tests/fixtures/fake_zer0_signer.py` (new), `tests/unit/zer0/**`, `tests/integration/zer0/**` | 4C (start_build goes through the same "tenant has a Claude login" check), 4A |
| **4G UI + e2e** | `src/code0/web/**` (adds `static/settings.html`, `settings.js`; route `/settings`), `tests/e2e/**` (`test_ui_fake.py` additions, `e2e_support.py`, new `test_iterate.py`), `README.md` | 4A–4F |

**Slice gates** (fresh DB per run):
- 4A: `createdb code0_4a_1_mig && export CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_4a_1_mig?host=/tmp' && uv run alembic upgrade head && uv run alembic current | grep -q '0004_living_projects (head)' && uv run alembic downgrade 0003_away_mode && uv run alembic upgrade head && unset CODE0_DATABASE_URL && createdb code0_4a_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_4a_1_test?host=/tmp' uv run pytest -q`
  — must include: existing builds get `root_build_id = id`, `revision = 1`, `origin = 'web'` from the backfill; the partial unique index on `events (build_id, idem)`.
- 4B: `createdb code0_4b_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_4b_1_test?host=/tmp' uv run pytest -q`
  — must include: (1) `tests/unit/worker/test_no_db_imports.py`: `python -c "import sys; sys.modules['code0.db.engine'] = None; import code0.worker.__main__, code0.worker.session, code0.askbridge.__main__, code0.demos.launcher"` exits 0; (2) every worker integration test runs the worker subprocess with **no** `CODE0_DATABASE_URL`/`CODE0_TEST_DATABASE_URL`/`CLAUDE_CODE_OAUTH_TOKEN` in its env and `CODE0_STORAGE=service`, against a live service on a free port; (3) `test_worker_api.py`: claim code single-use, 15-min expiry, refused for a non-matching execution or a build not holding a slot; build A's token is refused on every build-B endpoint (401); a grant for a key outside `builds/<id>/` → 403; events with a repeated `idem` are appended once; terminal transitions retire the token and `/finished` still accepts it for 1 h; (4) the Storage contract suite passes for `ServiceBucket` over local grants and over `fake_gcs.py` signed URLs, including a local `PUT /internal/blob/…` of a bundle larger than 1 MiB (not 413) while `POST /api/…` over 1 MiB still gets 413; (5) deploy dry-run plan: job `code0-worker` has no `--set-secrets`, no `--network/--subnet/--vpc-egress`; the `iam` step removes the job SA's bucket `objectAdmin` and its `secretAccessor` on `code0-database-url` and `code0-claude-oauth-token`, and grants `code0-run` `roles/iam.serviceAccountTokenCreator` on itself; the recording `gcloud` stub sees zero calls; (6) the full fake-CLI suite incl. `test_ui_fake.py` stays green (resume, limits, ask_user, cancel, retry all over the API).
- 4C: `createdb code0_4c_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_4c_1_test?host=/tmp' uv run pytest -q`
  — must include: admin-only API (viewer/editor → 403); the token is never returned, logged or stored in plaintext (DB column holds Fernet ciphertext; grep of the test log for the sentinel token finds nothing); the claim response carries the tenant's token as `CLAUDE_CODE_OAUTH_TOKEN`; the home tenant without its own token falls back to the owner env token; another tenant with none → `POST /api/builds` 409 `conflict` "No Claude login for this team yet…"; SecretManagerStore against `fake_secretmanager.py` (add version, read latest, disable old versions, missing secret → 409); "Test login" runs one `credential_check` call through the fake CLI with that token in its env.
- 4D: `createdb code0_4d_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_4d_1_test?host=/tmp' uv run pytest -q`
  — must include: iterate rules (editor; terminal parent with a `repo.bundle`; only the lineage's latest revision; one non-terminal revision per lineage → 409); the service copies `builds/<parent>/repo.bundle` → `builds/<child>/base.bundle`; the worker (fake CLI) clones it, so the child's history contains the parent's commits, and renders `iterate.md` with the change request inside `<user_text>` and the lineage history; rule 22 highlight; `build.md` renders byte-identical before/after the `_rules.md` extraction (golden file); the child's own checkpoint wins over `base.bundle` on resume.
- 4E: `createdb code0_4e_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_4e_1_test?host=/tmp' uv run pytest -q`
  — must include: export against `fake_github.py` creates `smallTechOrg/<slug>-<root id>` (private), pushes `main` + tag `code0-rev-<n>` (the fake's bare repo has the build's HEAD); a second revision pushes fast-forward to the same repo; exporting an older revision after a newer one → 409; name taken → retried with a `-2` suffix; the token travels only in the git env (`GIT_CONFIG_*` http.extraheader), never on an argv (recorded argv checked) and never in logs; `GET /api/builds/{id}/download.zip` returns a zip of HEAD containing `code0.json`; no `CODE0_GITHUB_TOKEN` → 409 "GitHub export isn't set up yet".
- 4F: `createdb code0_4f_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_4f_1_test?host=/tmp' uv run pytest -q`
  — must include every case in zer0 `spec/identity.md` → "Testing without Zer0" for section A, using `fake_zer0_signer.py` and a real `mcp` SDK streamable-HTTP client against the ASGI app: valid token; wrong `aud`; wrong `iss`; expired; `exp - iat > 300`; bad signature; unknown `kid` (one refetch); wrong `typ`; wrong `tenant`; no role; viewer may list/get but `start_build` is refused (`isError: true`, plain reason) while editor starts a build (row has `origin='mcp'`, `notify=true`, `created_by` = the user keyed by (`tenant`, `sub`)); `linked: false` may list but not start; missing header → refused; wrong/missing MCP bearer → HTTP 401; `CODE0_MCP_TOKEN` unset → `/mcp` 404; a replayed `jti` on `start_build` → refused; the token never appears in logs (`event=auth` lines carry `sub`, `tenant`, `tool`, `decision`).
- 4G: `createdb code0_4g_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_4g_1_test?host=/tmp' uv run pytest tests/e2e/test_ui_fake.py -q`

**Phase 4 gate (all must pass, in order):**
1. Migration on a scratch DB: `createdb code0_4_gate_1_mig && CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_4_gate_1_mig?host=/tmp' uv run alembic upgrade head && CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_4_gate_1_mig?host=/tmp' uv run alembic current` → `0004_living_projects (head)`.
2. `createdb code0_4_gate_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_4_gate_1_test?host=/tmp' uv run pytest -q` → green.
3. `uv run pytest tests/e2e/test_ui_fake.py -q` (same env) walks, headless, fake CLI + `fake_github.py`: a succeeded build → "Download repo" downloads a zip containing `code0.json` → "Export to GitHub" → "Exported to smallTechOrg/…" with the fake's URL → chat box "add a footer saying hello" → a new page for revision 2 shows "Revision 2 of …" and the request in the chat history → `Demo ready` at `/apps/<rev2>/` → the parent page lists revision 2. As admin: Settings → Claude login → paste a fake token → "Saved" → "Test login" → OK (fake CLI); as editor `/settings` → 403 page. No "Coming in a later phase" chip is left on any page.
4. **Real e2e (one run):** `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_iterate.py -q -s` — local server on port 8014, own database `code0_4g_real_test`, real CLI + harness, B3 in effect (worker without DB env, `CODE0_STORAGE=service`). To spend one build of quota, the parent is **seeded**, not built: the test turns `tests/fixtures/mvp_fastapi/` into a git repo (one commit), stores its bundle as `builds/<parent>/repo.bundle`, and inserts a `succeeded` build with `demo_status=ready` — a codebase code0 did not build and that has no `spec/`, which exercises the "existing codebase" path. Then `POST /api/builds/<parent>/iterate {"request": "Add an endpoint GET /api/ping that returns JSON {\"pong\": \"<random word>\"} and show that word on the home page."}` → poll the revision until terminal (timeout 3 h). Asserts: `succeeded`, `revision = 2`, `parent_build_id` = parent; `GET /apps/<rev2>/api/ping` → `{"pong": "<random word>"}` and `/apps/<rev2>/` contains the word; `GET /apps/<parent>/api/ping` → 404 (parent untouched); `GET /api/builds/<rev2>/download.zip` contains the fixture's original app module and a `spec/roadmap.md`; the parent's HEAD commit is an ancestor in the revision's history; ≥ 1 `gate_pass` and ≥ 1 `commit` highlight; no raw transcript text in API responses.
5. Working tree clean, `phase-4: …` committed and pushed; README documents iterate, export (token), download, the MCP surface (bearer + Zer0 registration) and tenant settings; the human steps below are listed.

**PENDING items (Phase 4)**
- **PENDING-DEPLOY (B3):** `deploy.sh --apply --only secrets,image,migrate` (new image; `code0-migrate`
  — now running as `code0-run` — applies `0004_living_projects`), then `deploy.sh --apply --only
  iam,job,service,verify` applies the new IAM plan (spec/architecture.md → "Phase 4 deploy plan"; knobs
  `B3=1` default, `TENANTS`): job without secrets and without VPC egress, job SA without bucket or
  secret roles (removals tolerate only "binding not found"), `code0-run` with
  `roles/iam.serviceAccountTokenCreator` on itself, service env `CODE0_SERVICE_ACCOUNT_EMAIL`. Step
  `verify` checks that `gcloud storage buckets get-iam-policy gs://code0-builds-ai-agent-boilerplate0`
  and `gcloud secrets get-iam-policy code0-database-url` / `code0-claude-oauth-token` list no
  `code0-worker` member (an unreadable policy fails loudly; exit 1 if the member is still listed). Then
  re-run the Phase 2 deployed e2e (`test_real_build.py` with `CODE0_E2E_BASE_URL` +
  `CODE0_E2E_SESSION_COOKIE`). Rollback: `IMAGE_TAG=<old> B3=0 deploy.sh --apply --only
  iam,job,service` — a Phase 3 image cannot insert builds on the `0004` schema, so a full rollback also
  needs `alembic downgrade 0003_away_mode` through the migrate job.
- **PENDING-HUMAN (owner):** accept the remaining, narrower build-session reach after B3 (its own
  build's token, API and objects while it holds its slot, incl. the bounded tenant-wide Claude-status
  effect; its tenant's Claude token; the public internet; the one-time claim code visible in the
  execution overrides until redeemed — spec/architecture.md → "Worker isolation" → "What a build
  session can still reach after B3").
- **PENDING-DEPLOY (tenant logins):** `CODE0_CREDENTIALS_STORE=secretmanager` on the service; `deploy.sh`
  step `secrets` creates (empty) `code0-claude-token-<tenant>` for each tenant in `TENANTS` (default
  `smalltech`) and grants `code0-run` `secretAccessor` + `secretVersionAdder` + `secretVersionManager` on
  each. **PENDING-HUMAN:** a tenant admin pastes that tenant's `claude setup-token` value on `/settings`.
- **PENDING-HUMAN (GitHub):** a smallTechOrg owner creates a fine-grained token (resource owner
  smallTechOrg; repository permissions Administration: read/write, Contents: read/write, Metadata: read)
  and stores it: `printf %s "$TOKEN" | gcloud secrets versions add code0-github-token --data-file=-`.
  **PENDING-DEPLOY:** `deploy.sh` mounts `code0-github-token` → `CODE0_GITHUB_TOKEN` on the service only,
  and only once the secret has a version (re-run `--only service` after storing the token).
- **PENDING-HUMAN (Zer0 MCP registration):** the five steps in spec/capabilities/zer0-agent.md →
  "Registration in Zer0": bearer (`openssl rand -hex 32`) stored as `code0-mcp-token` and
  `zer0-mcp-token-code0`; `MCP_AGENTS` entry `code0|https://<url>/mcp` (or `ZER0_MCP_SERVERS`); Zer0
  OIDC client named `code0`; code0 roles given in Zer0 admin; `CODE0_ZER0_ISSUER` / `CODE0_ZER0_TENANT`
  set on code0. **PENDING-DEPLOY:** `deploy.sh` creates `code0-mcp-token` (generated, only when it has
  no version) and mounts it as `CODE0_MCP_TOKEN` on the service only.
- **PENDING-HUMAN:** apply `0004_living_projects` to the local dev DB `code0`.

**How the user tests it:** apply the migration; on a succeeded build, type a change in "Iterate on
this build" → a new revision page opens and builds; when it is ready both demos work, each at its own
link. Press "Download repo" (zip) and, with `CODE0_GITHUB_TOKEN` set to a token for a test org via
`CODE0_GITHUB_ORG`, "Export to GitHub". As admin open Settings → Claude login → paste a
`claude setup-token` value → "Test login". With Zer0 registration done: in Slack ask Zer0 "start a code0
build: a page that tracks our team's lunch orders" → confirm → Zer0 replies with the build link; "list
my code0 builds" shows it.

---

### Close-out (after Phase 4)

**Goal:** fixes found by running real builds end to end, plus one real e2e that builds and then iterates
with no seeded parent. No new capability; no migration.

- **CLI onboarding marker (token-only auth):** with only `CLAUDE_CODE_OAUTH_TOKEN` and a fresh HOME the
  CLI said "Not logged in". `deploy/Dockerfile` writes `~/.claude.json` with `hasCompletedOnboarding`,
  and `src/code0/claude/onboarding.py` `ensure_onboarded(env)` creates it when missing before every CLI
  call and after a checkpoint restore — never overwriting an existing file; a failed write removes the
  partial file and returns `False` without raising (spec/architecture.md → Deploy → "CLI onboarding
  marker"). Tests: `tests/unit/claude/test_onboarding.py`.
- **Gate detection through command wrappers:** `src/code0/worker/shellscan.py` skips `env`, `timeout`,
  `nice`, `time`, `sudo`, `nohup`, `command`, `exec`, `stdbuf`, `xargs` (also by full path) with their
  options and values before identifying the command, so `env -u VIRTUAL_ENV uv run pytest` is a gate
  again; `command -v` is a lookup, not a gate (spec/agent.md §6 → "Shell scanning"). Tests:
  `tests/unit/worker/test_highlights_shapes.py`.
- **Build agent env hygiene:** `src/code0/claude/cli.py` `child_env` drops code0's own Python env
  (`VIRTUAL_ENV`, `PYTHONHOME`, `PYTHONPATH`, `UV_PROJECT_ENVIRONMENT`, `UV_ACTIVE`, `CONDA_PREFIX`) and
  its venv `bin` from `PATH` (spec/agent.md §4.2). Tests: `tests/unit/core/test_cli.py`.
- **Real build-then-iterate e2e:** `tests/e2e/test_real_build_iterate.py` — local server on port 8016,
  own database `code0_real_build_iter_test` (recreated by the test), real CLI + harness, B3 in effect
  (workers started through `tests/e2e/worker_env_probe.py`). A real build from a seeded brief
  (`e2e_support.counter_brief`, no intake) runs to `succeeded`; then `POST /api/builds/<parent>/iterate`
  asking for `GET /api/word` → `{"word": "<random word>"}` shown on the home page runs to `succeeded` as
  revision 2. Asserts: lineage (`revision = 2`, `parent_build_id` = `root_build_id` = parent, `lineage` =
  [parent, rev2]); `/apps/<rev2>/api/word` returns the word and `/apps/<rev2>/` shows it;
  `/apps/<parent>/api/word` → 404; the parent's HEAD is an ancestor in the revision's bundle; a
  `claude_call kind=iterate` log line; B3 held for both workers. Costs two builds of quota; a real run
  took about 10 min (budget 3 h per build; usage-limit pauses extend it).

**Gate (all must pass, in order):**
1. `createdb code0_closeout_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_closeout_1_test?host=/tmp' uv run pytest -q` → green (includes the onboarding, `child_env` and wrapper gate-detection tests).
2. **Real e2e (one run):** `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_build_iterate.py -q -s` → passes. (Not asserted by the test, checked by hand: the parent's build page shows ≥ 1 "Gate passed" highlight — since UI polish round 1 a green "Tests passed (N)" row.)
3. Working tree clean, committed and pushed; README lists the fourth real e2e command.

**How the user tests it:** run the real e2e above, or start a build in the UI and see `Gate passed`
(now "Tests passed (N)") highlights appear even when the agent runs its tests as `env -u VIRTUAL_ENV uv run pytest`.

---

### Phase 5 — Hardening

**Goal:** code0 is safe and dependable to run unattended on Cloud Run: a demo page can never act as the
person viewing it and generated code never runs next to code0's secrets; queued builds, intake
deadlines and notifications advance while nobody has code0 open; a usage-limit pause costs nothing and
survives any length; the worker never stalls its Claude session on the network; a cancelled or failed
revision never bricks its project. No new capability; every change is user-invisible except the demo
links (now on the demos origin) and the "Starting…"/"busy" demo pages.

Source: the independent review `hardening-round1` (B1–B2, H1–H5, M1–M10, L1–L9; verdict BLOCKED; baseline
suite 1866 passed / 7 skipped). Design: spec/architecture.md → "Hardening (Phase 5)" and "Phase 5 deploy
plan"; contracts: spec/api.md → "Phase 5", spec/data.md → `0005_hardening`, allowed edges, retention;
spec/agent.md §4.4 (M3), §4.9 "Non-blocking I/O", §4.10 (pause-exit).

Capabilities touched: `demo-serving` (origin, start control), `autonomous-build` (pause-exit, scheduled
tick, non-blocking worker), `intake` (lease, actionable query, idle cancel), `iterate` / `hint-retry`
(a revision's code, retry the latest only), `sign-in` (strict `aud`, 12 h sessions, origin guard).

**Phase 5 rules on top of the shared ones above:**
- **Strictly sequential:** 5A → 5B → 5C → 5D → 5E → 5F → 5G → 5H → 5I, then the gate 5J.
- **File ownership is section-scoped, not file-scoped.** Hardening cuts across files earlier phases owned
  (`main.py`, `builds/routes.py`, `worker/session.py`, `deploy/deploy.sh` …). A file may be changed by more
  than one Phase 5 slice; each slice's row says exactly what it changes in a shared file ("only: …"), and
  the auditor rejects edits outside that. Every `deploy/**` change of the phase is made by **5D**, except
  the 5E follow-ups from the 5D audit (verify probes and the H3 comment wording only).
- **Fresh DB per gate run**, named `code0_hard_<slice>_<n>_test` (`<slice>` = `5a` … `5j`, `<n>` = attempt
  from 1); scratch migration DB `code0_hard_<slice>_<n>_mig`.
- **Every slice gate** (written with `n = 1`):

  ```sh
  createdb code0_hard_<slice>_1_test
  CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_hard_<slice>_1_test?host=/tmp' uv run pytest -q
  CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_hard_<slice>_1_test?host=/tmp' uv run pytest tests/e2e/test_ui_fake.py -q
  ```
  → 0 failed, 7 skipped, passed ≥ 1866 + the slice's new tests (an existing test changed for a Phase 5
  contract change is fine; a deleted test must be named in the slice report with its replacement). Slices
  that change `deploy/**` (5D, 5E) also run `shellcheck deploy/*.sh && bash deploy/deploy.sh > /tmp/code0_hard_plan.txt`
  (dry run) and `tests/unit/deploy/test_deploy_static.py` must show **0 gcloud calls** in dry-run mode.
- Real-CLI budget: none in slice gates; ONE real e2e at the phase gate.

**Finding → slice map** (every review item; "+" = a secondary part in another slice):

| Finding | Slice | Notes |
|---|---|---|
| B1 demo JS acts as the viewer | **5B** (+5D cloud) | demos on their own origin; CSP sandbox; origin guard; Playwright `mvp_spy` regression |
| B2 generated code inside the service container | **5B** (local split) + **5D** (`code0-demos` service, role-less SA, no secrets/VPC) | Secret-Manager-in-memory part deferred as unnecessary (architecture → "Demos on their own origin") |
| H1 unbounded concurrent demo starts | **5C** | semaphore, dedicated executor, per-IP first-hit limit, 30 s / 4096-build negative cache (hits free, errors never cached) + per-IP lookup budget (F2), queue cap |
| H2 cancelled/failed revision bricks the project | **5H** | code key = `repo.bundle` else `base.bundle`; `bundle_kind` |
| H3 job timeout vs pauses | **5F** (+5D task timeout) | pause = checkpoint + exit; parked re-dispatch; timeout 23 400 s |
| H4 scale-to-zero background work | **5E** (+5D scheduler deploy) | `/internal/tick` + Cloud Scheduler + per-request nudge |
| H5 worker blocks the stdout reader | **5G** | uploader + sender threads; checkpoint registration |
| M1 intake holds pooled connections | **5I** | lease column, one executor, pool sizing |
| M2 per-build intake polling, error intakes forever | **5E** | one actionable SQL; idle cancel |
| M3 indirect prompt injection | **5I** | `<user_text>` wrapping in build/iterate prompts, MCP start_build |
| M4 7-day frozen role; sessions never deleted | **5I** (+5E pruning) | 12 h sessions; hourly prune |
| M5 SSE starves the worker API | **5I** (+5D concurrency 250) | per-user / per-process caps, 10-min lifetime |
| M6 unpinned server fetched per start | **5C** | server from the lockfile, `--no-sync`; pinned legacy fallback |
| M7 N+1 on polled endpoints | **5H** (+5G sets `bundle_kind`) | batched gated commits; no storage call in detail |
| M8 no state machine | **5F** | `lifecycle.ALLOWED` + `transition`; `_succeed` cancels pending cards |
| M9 migration breaks the old revision | **5A** | expand/contract convention + test; `root_build_id` trigger |
| M10 structure / duplicates | **5F** (queue split) + **5I** (helper dedupe) | `worker/session.py` / `build.js` splits deferred |
| L1 `strict_aud` | **5I** | `strict_aud` already landed with the sign-in fix (feature branch, a653682); 5I adds the `azp` check |
| L2 retry on a non-latest revision | **5H** | |
| L3 watchdog's serial Cloud Run calls | deferred | ≤ one slot-holding build per tenant (one tenant today) and `is_alive` is cached 10 s; revisit with many tenants |
| L4 unbounded history reads | deferred | bounded by one build's events (hundreds–low thousands); revisit past ~10k events per build |
| L5 unbounded `start_count` / broken states | **5C** | |
| L6 request ids, retention | **5I** (+5E pruning) | metrics/alerts for stuck builds and failing outbox deferred (no monitoring stack yet) |
| L7 LocalRunner wrapper claim race | deferred | local/test-only (`CODE0_WORKER_CMD` wrappers); production runs `CloudRunJobRunner` |
| L8 `run_job` retry → two executions | deferred | unverified; the claim guard already refuses the duplicate, cost is one resume attempt on a rare network failure; revisit with evidence |
| L9 SSE authorizes only at open | **5I** | 60-s re-check + 10-min lifetime |
| Test gaps (B1, H1, H2, H3, M8, H4) | 5B, 5C, 5H, 5F, 5F, 5E | each slice's required tests below |
| Spec drift (architecture ~411, ~763, ~800, ~809, sign-in `aud`) | this spec pass | re-checked by the 5J drift audit |

| Slice | Owns / changes | Depends on |
|---|---|---|
| **5A Foundations** | `src/code0/db/migrations/versions/0005_hardening.py` (new), `src/code0/db/models.py` (`bundle_kind` + check, `intake_lease_until`, `parked_at`), `src/code0/config.py` (every Phase 5 setting in spec/architecture.md → Configuration; process role `demos` — no session secret, refuses `CODE0_ENV=local`; production service without `CODE0_DEMOS_URL` → refuse to start; `CODE0_DEMOS_URL` with the same origin as `CODE0_PUBLIC_URL` → refuse; `job_timeout_s: int \| None` + `effective_job_timeout_s`, `effective_demos_url`), `.env.example`, `src/code0/builds/runner_cloudrun.py` (only: the timeout from `effective_job_timeout_s`), `src/code0/main.py` (registers `code0.demos.internal_routes` and `code0.builds.tick` routers; adds `OriginGuardMiddleware` (from `code0/origin_guard.py`) and `NudgeMiddleware` (from `code0/builds/tick.py`) outside `BodySizeLimitMiddleware`, inside `RequestLoggingMiddleware`), **stubs** with the signatures in spec/architecture.md → Interfaces: `src/code0/origin_guard.py` (pass-through), `src/code0/demos/source.py`, `src/code0/demos/internal_routes.py` (empty router), `src/code0/auth/google_idtoken.py` (`verify_internal_caller` always 401), `src/code0/builds/tick.py` (empty router, `run_tick` returning zeros, pass-through `NudgeMiddleware`); tests `tests/unit/core/test_migration_0005.py`, `tests/unit/core/test_migration_conventions.py`, `tests/unit/core/test_config_phase5.py` | Phase 4 close-out |
| **5B Demos on their own origin (local; B1/B2)** | new `src/code0/demos/app.py`, `demos/urls.py`; `demos/source.py` (`HttpDemoSource`, `LocalProcessTokenProvider`, `GrantedBundleStorage`), `demos/internal_routes.py` (`GET /internal/demos/{id}` incl. the 120/min limit; `db_demo_ref` moves here from `manager.py`), `demos/routes.py` (service side: 307 only), `demos/manager.py` (only: `want_ref` + bundle through the source; no DB import), `src/code0/origin_guard.py` (real), `auth/google_idtoken.py` (only: the local-token branch), `src/code0/__main__.py` (local: both servers in one loop, `CODE0_DEMOS_PORT=0` = none; `demos` subcommand wired to `create_demos_app`, refusing `CODE0_ENV=local`), `builds/routes.py` (only: `summary_dict` demo URLs via `demos.urls`), `demos/partial.py` (only: `describe`'s url), `notify/messages.py` (only: demo URL), `zer0/tools.py` (only: demo URLs), `web/static/build.js` (only the three demo-link spots — **the only `web/**` edit of Phase 5**), `tests/fixtures/mvp_spy/**` (new), `tests/unit/demos/test_demos_no_db.py`, `tests/unit/core/test_origin_guard.py`, `tests/integration/demos/**` (existing tests re-pointed at the demos app; new `test_demos_origin.py`, `test_internal_demos.py`), `tests/e2e/e2e_support.py` (demos port), `tests/e2e/test_ui_fake.py`, `tests/e2e/test_real_build.py`, `test_hint_retry.py`, `test_iterate.py`, `test_real_build_iterate.py` (only: use the API's absolute `demo_url`) | 5A |
| **5C Demo start control (H1, M6, L5)** | `demos/manager.py` (semaphore, dedicated executor, queue cap, per-IP first-hit limiter, 30 s negative cache (`NO_DEMO_TTL_S`, LRU `MAX_NO_DEMO` = 4096), per-IP lookup budget, bounded counters/states), `demos/app.py` (only: 429 / busy pages, client IP), `src/code0/__main__.py` (only: the demos uvicorn server with `proxy_headers=False`), `demos/launcher.py` (launch argv, `server_in_lock` (root-project dependency walk incl. requested extras, excluding the root's optional/dev groups; False on missing/symlinked/malformed/>4 MB/rootless lock — architecture.md "Interfaces"), `LEGACY_UVICORN`/`LEGACY_GUNICORN` pins), `demos/manifest.py` (missing server = manifest problem), `prompts/_rules.md` (RUN MANIFEST server rule) + the `build.md` golden file, `tests/fixtures/mvp_fastapi/**`, `mvp_flask/**`, `mvp_spy/**` (server in `uv.lock`), new `tests/fixtures/mvp_legacy/**` (no server in its lock), `tests/unit/demos/test_start_control.py`, `tests/unit/demos/test_launch_argv.py`, `tests/integration/demos/test_legacy_server.py`, `tests/integration/worker/test_manifest_server.py` | 5B |
| **5D Demos service + Google ID tokens + all Phase 5 deploy (B2 cloud)** | `auth/google_idtoken.py` (Google branch), `demos/source.py` (only: `MetadataIdTokenProvider`, `GCE_METADATA_HOST`-aware), `src/code0/__main__.py` (only: the production `demos` entry), `deploy/deploy.sh`, `deploy/README.md`, `deploy/Dockerfile` (only: the import check adds `code0.demos.app`), `tests/unit/deploy/test_deploy_static.py`, `tests/fixtures/fake_google_oidc.py` (new; also serves a fake metadata `identity` endpoint), `tests/unit/auth/test_google_idtoken.py`, `tests/integration/demos/test_demos_service_auth.py` | 5B, 5C |
| **5E Background work while scaled to zero (H4, M2)** | `builds/tick.py` (real: `run_tick`, `nudge`, `NudgeMiddleware`, `POST /internal/tick`), `intake/service.py` (only: `builds_needing_round` as one SQL, `cancel_idle`), `intake/loop.py` (only: uses the SQL; module-level `submit`), `auth/sessions.py` (only: `prune_expired`), `notify/outbox.py` (only: `prune`), `tests/unit/intake/test_actionable_sql.py`, `tests/integration/builds/test_tick.py`, `tests/integration/builds/test_nudge.py`, `tests/integration/intake/test_idle_cancel.py`; **5D-audit follow-ups:** `demos/internal_routes.py` (only: the `verify_internal_caller` call via `run_in_threadpool`), `auth/google_idtoken.py` (only: the key cache — stale-while-refetch-fails ≤ 24 h, throttle kept on failure), `deploy/deploy.sh` and `deploy/README.md` (only: the `verify` probes and the H3 "from 5F on" comment wording — architecture.md → "Phase 5 deploy plan"), `tests/unit/deploy/test_deploy_static.py`, `tests/unit/auth/test_google_idtoken.py` (only: cache cases), new `tests/integration/demos/test_internal_auth_offloop.py`, `tests/integration/demos/test_demos_service_auth.py` (only: the ~143 placeholder → strict 401) | 5D (verifier), 5A |
| **5F Pause = checkpoint and exit (H3) + state machine (M8) + `queue.py` split (M10)** | new `builds/lifecycle.py`, `builds/dispatcher.py`, `builds/cards.py`; `builds/queue.py` (→ re-export facade), `builds/worker_ops.py` (`parked`, `_succeed` via `transition` + `cancel_pending`, `_pause` edges, claim `after_limit`), `builds/internal_routes.py` (only: claim/transition payloads), new `worker/wip.py`, `worker/session.py` (only: `pause_and_exit`, the `after_limit` start), `worker/api.py` (only: `WorkerBuild.after_limit`), `tests/fixtures/stub_worker.py` (park), `tests/unit/builds/test_lifecycle_edges.py`, `tests/unit/worker/test_wip.py`, `tests/integration/builds/test_pause_exit.py`, `tests/integration/worker/test_pause_exit_worker.py` | 5E (tick re-dispatches parked builds) |
| **5G Worker I/O off the stream reader (H5)** | new `worker/uploader.py`, `worker/sender.py`; `worker/session.py` (only: `_on_line`, `_post`, `_flush_events`, `_save_session_id`, `_claude_status`, `_snapshot` wiring), `worker/checkpoint.py` (job form, state captured at submit), `worker/api.py` (only: per-call `budget_s`, `checkpoint()`), `builds/internal_routes.py` (only: `POST …/checkpoint`), `builds/worker_ops.py` (only: `register_checkpoint`), `tests/unit/worker/test_uploader.py`, `tests/unit/worker/test_sender.py`, `tests/integration/worker/test_nonblocking_io.py`, `tests/integration/builds/test_checkpoint_registration.py` | 5F |
| **5H A revision's code (H2, L2, M7)** | new `builds/code.py`; `builds/iterate.py` (copy the code key; `bundle_kind='base'`), `builds/routes.py` (only: `has_bundle`/`phase4_detail` via `code_key`; `list_builds` batching), `builds/retry.py` (L2), `export/download.py`, `export/service.py` (only: the bundle key), `demos/internal_routes.py` (only: the code key), `demos/partial.py` (only: `gated_commits`), `tests/unit/builds/test_code_key.py`, `tests/integration/iterate/test_code_fallback.py`, `tests/integration/builds/test_retry_latest.py`, `tests/integration/builds/test_list_query_count.py` | 5G (`bundle_kind='repo'` registration) |
| **5I Intake, prompts, sessions, streams, ops, dedupe (M1, M3, M4, M5, L9, L1, L6, M10)** | `intake/service.py` (only: lease instead of `round_guard`'s advisory lock), `intake/loop.py` (only: the shared executor), `intake/routes.py` (no `BackgroundTasks`), `zer0/tools.py` (only: created hook → `intake.loop.submit`), `db/engine.py` (pool sizing), `prompts/build.md`, `prompts/iterate.md`, `worker/session.py` + `worker/iterate.py` (only: prompt value wrapping), the `build.md` golden file, `auth/sessions.py` (12 h), `auth/oidc.py` (`strict_aud`, `azp`), `builds/routes.py` (only: SSE caps, lifetime, re-check), `logging.py` (request id, trace), `worker/api.py` (only: `X-Request-Id`), new `src/code0/timefmt.py`, `src/code0/tokens.py` and the call sites of the deduped helpers (`builds/lifecycle.py`, `builds/worker_ops.py`, `worker/session.py`, `auth/sessions.py`, `builds/routes.py`, `export/routes.py` — only the helper imports), `tests/unit/core/test_no_duplicates.py`, `tests/unit/core/test_request_id.py`, `tests/integration/intake/test_intake_lease.py`, `tests/integration/builds/test_sse_limits.py`, `tests/unit/auth/test_strict_aud.py`, `tests/unit/worker/test_prompt_boundary.py` | 5H |
| **5J Phase gate** | `README.md` (two ports, Phase 5 settings, demos service, scheduler), `NOTES.md`; fixes only through the owning slice's row | 5A–5I |

**Required tests per slice** (each in addition to the gate above):
- **5A:** `0005` upgrade/downgrade round-trip on a scratch DB; the three columns are nullable with no
  default; the check constraint refuses `bundle_kind='x'`; an insert **without** `root_build_id` (a Phase
  3-shaped insert) gets `root_build_id = id`; a Phase-4-shaped insert is unaffected; the conventions test
  fails on a synthetic revision that adds a NOT NULL column without `server_default` and passes on
  `0005`; config: production + role `service` without `CODE0_DEMOS_URL` → `ConfigError`; same origin as
  `CODE0_PUBLIC_URL` → `ConfigError`; role `demos` needs no session secret; `effective_job_timeout_s` =
  23400 by default and the runner passes it to `run_job`.
- **5B (B1 regression + split):** Playwright (`test_ui_fake.py`): dev sign-in on code0, open the
  `mvp_spy` demo through its BuildSummary `demo_url` → the page's `location.origin` ≠ code0's origin; the
  page's `fetch(<code0>/api/me, {credentials: "include"})` result shown in the DOM is a failure (no JSON,
  no `csrf_token` text anywhere in the DOM); its same-origin `fetch("/api/me")` gets 404 from the demos app;
  the document response has `Content-Security-Policy` containing `sandbox` and `allow-scripts`; the build
  page's "Open demo" link points at the demos origin. HTTP: `GET /api/me` with a valid session cookie and
  `Sec-Fetch-Site: cross-site` → 403 `forbidden`; with `same-site` → 403; `Origin: <demos origin>` → 403;
  `Origin: null` → 403; `Referer: <demos origin>/apps/<id>/` → 403; no `Sec-Fetch`/`Origin` → 200;
  `same-origin` / `none` → 200; worker endpoints (`/internal/builds/{id}/heartbeat`, claim, blob PUT) with no
  browser headers still work; `GET /` and `GET /b/<id>` with `Sec-Fetch-Site: cross-site` are not refused;
  `/apps/<id>/x?q=1` on the service → 307 to `<demos>/apps/<id>/x?q=1` for GET and POST; `/internal/demos`:
  no/wrong token → 401, succeeded → `main` + a bundle URL that downloads the bundle, failed with a gated
  commit → `partial` + sha, queued → 404, `bundle=0` → `bundle: null`, 121st call in a minute → 429; the
  demos app imports no DB engine/driver; the existing 1E/3C demo assertions pass through the demos app;
  CSP on proxied, starting and error responses; `code0_*` cookies still stripped; BuildSummary/BuildDetail,
  the `succeeded` notification text and MCP `get_build` carry the absolute demos URL; `python -m code0`
  answers `/health` on both ports and `CODE0_DEMOS_PORT=0` starts only the service.
- **5C:** with `max_running=1` and a `prepare` that blocks on a `threading.Event`: 10 concurrent first hits
  on 10 builds (per-IP limit raised) → every lookup answers "starting" at once; at most 1 prepare runs at any
  moment (counter); releasing them starts them one by one and never more than 1 demo runs; while prepares
  block, `asyncio.to_thread(lambda: 1)` in the same loop completes in < 100 ms (dedicated executor); default
  per-IP limit: the 7th new start from one IP within 60 s → 429, another IP → allowed, hits on a running demo
  never limited; lookup budget (F2): the 31st lookup of unknown build ids from one IP within 60 s → 429
  `rate_limited` with `Retry-After: 60` and the source call count unchanged, requests to a running demo
  never counted; a second request for the same 404 build within 30 s makes no source call and leaves the
  IP's lookup budget unchanged (31 requests for one cached 404 build → none is 429); a source error is not
  cached (the next request calls the source again); after 4097 distinct 404 builds the cache holds 4096 and
  the least recently used is gone; check order: a cached 404 is answered even with the first-hit limit and
  lookup budget exhausted, and a request refused by the first-hit limit does not spend lookup budget;
  `X-Forwarded-For` is ignored by the local demos server (`proxy_headers=False`); 13th queued start → 503 busy; after 2000 broken builds `len(states) ≤ 1024` and the start
  counter ≤ 1024; launch argv has `--no-sync` and no `--with` when the lock has the server; `mvp_legacy`
  starts with `--with uvicorn==<LEGACY_UVICORN>` and logs `legacy_server`; the worker (fake CLI) on a repo
  without the server in its lock gets the repair prompt, then `no_manifest`.
- **5D:** `verify_internal_caller` against `fake_google_oidc.py`: valid demos token → ok; wrong `aud`,
  `aud` list, wrong `iss`, expired, bad signature, `email_verified` false, other SA email → 401; unknown
  `kid` → one refetch (a second unknown `kid` within 10 s → no refetch); a scheduler token on
  `/internal/demos` and a demos token on `/internal/tick` → 401; the local token refused when
  `CODE0_ENV=production`; no token in any log line. In-process end to end: the demos app with
  `HttpDemoSource(MetadataIdTokenProvider)` (fake metadata via `GCE_METADATA_HOST`) → the service
  configured with the fake certs URL and `CODE0_DEMOS_SA_EMAIL` → serves `mvp_fastapi`. Deploy
  (`test_deploy_static.py`): dry-run plan contains exactly the commands in spec/architecture.md → "Phase 5
  deploy plan" (demos service with `--service-account code0-demos@…`, `--args demos`, `--clear-network`,
  `--clear-secrets`, no `--set-secrets`, no `--network`; no IAM binding naming `code0-demos` anywhere; the
  scheduler SA's only binding is `roles/run.invoker` on service `code0`; `gcloud scheduler jobs create http
  code0-tick` with the OIDC flags; service `--concurrency 250` and the four new env vars; job
  `--task-timeout 23400s`); 0 gcloud calls in dry-run; `--apply` against recording stubs: `verify` exits 1
  when the stubbed project policy lists a role for `code0-demos` or `/apps/` does not answer 307; shellcheck
  clean.
- **5E (H4 scale-to-zero):** with the in-process loops **not** running: (a) tenant `limited` until T with a
  queued build → `POST /internal/tick` (scheduler token) after T dispatches it (stub worker); (b) an intake
  card past its deadline → one tick turns it `assumed` and runs the next round (fake CLI) **before the tick
  answers** (`intake_started = 1`, the new card exists); (c) a due outbox row → sent by the tick (fake
  notify); (d) no token / demos token → 401; (e) two concurrent ticks → one answers `skipped: true`; nudge:
  20 `/api/*` requests within 1 s → `run_tick` runs once; a nudge blocked on an Event adds < 50 ms to the
  triggering request; M2: the SQL agrees with `next_action` for every card combination of the existing
  table; with 50 intake builds waiting on people one intake tick issues a constant number of statements
  (counted with a SQLAlchemy event hook, independent of 50); an intake untouched for 7 days (incl. one
  with an error card) → `cancelled` with the title; prune: sessions expired > 24 h deleted, younger kept;
  notifications `sent` > 90 days deleted, `pending` kept.
  **5D-audit follow-ups:** (f) event loop: with the fake certs endpoint blocked on an Event for 3 s, a
  `GET /internal/demos/{id}` and a `POST /internal/tick` in flight do not stall the loop —
  `asyncio.sleep(0)`-based heartbeat in the same loop and a concurrent `GET /health` both complete in
  < 100 ms (`test_internal_auth_offloop.py`); (g) key cache: keys past their 1 h TTL + certs endpoint
  answering 500 → a valid token still verifies (stale keys, `google_certs_stale` logged); keys older
  than TTL + 24 h + certs failing → 401; an unknown `kid` refetch that fails is not retried within 10 s
  (fake certs hit count); (h) `test_demos_service_auth.py` ~143: a demos token on `/internal/tick` →
  exactly **401** (the 404/405 placeholder is gone); (i) deploy (`test_deploy_static.py`): the dry-run
  plan contains the 5E verify commands of architecture.md → "Phase 5 deploy plan" and no `gcloud
  scheduler jobs run`; `--apply --only verify` against recording stubs exits 1 when the demos probe
  answers 503 (and when it answers 200), when `code0-demos` is a member in the `code0-run` SA policy, the
  `code0-worker` SA policy, the bucket policy, or any one `code0-*` secret policy, and when any of those
  policies or the secret list cannot be read; exits 0 with a 404 probe and clean policies; a scheduler
  `status.code` ≠ 0 or a stale `lastAttemptTime` prints `WARN tick` with exit 0; `deploy.sh` and
  `deploy/README.md` no longer say a pause "checkpoints and exits" without "from 5F on".
- **5F (H3 + M8):** every (from, to) pair: allowed per spec/data.md table → applied, others → `False` and
  no row/event change; `paused → paused` refused; `_succeed` from `waiting` cancels the pending card (the
  ask-bridge give-up case) and the build no longer shows `needs_you`; `_succeed` from `queued`/`paused`
  refused. Worker (fake CLI, limit stream with an uncommitted file written before the limit): `paused` →
  `parked`; the worker process exits 0; `parked_at` set, `runner_ref`/`heartbeat_at`/token NULL; the bundle
  holds `refs/code0/wip`; the watchdog run past `HEARTBEAT_STALE_S` leaves it `paused` with
  `resume_attempts = 0`; after `paused_until` (test-shortened) and the limit reset, a tick re-dispatches it;
  the claim has `after_limit: true`; the new worker's workspace has the uncommitted file back, `main` has no
  wip commit, the CLI runs `--resume <session_id>` with `resume_after_limit.md`; the build reaches
  `succeeded` with `resume_attempts = 0`. Cancel while parked → 200 `cancelled` at once; parked past 24 h
  total → `failed usage_limit_stuck`; `recover()` leaves parked builds alone; `{to: "running",
  paused_seconds}` from a non-parked paused build still works; `from code0.builds import queue` still
  exposes every name the existing tests use.
- **5G (H5):** uploader: 3 submits while the first runs → 2 runs (first and last); `drain` timeout; a
  storage failure 3× surfaces as `failed storage_error` on the main loop. `test_nonblocking_io.py` per
  spec/agent.md §4.9 (gap < 0.5 s with events + grants blocked 30 s; afterwards every highlight once, in
  order); session-id / claude-status latest-wins; every buffered event is stored before the terminal
  `status` event; `POST …/checkpoint` sets `bundle_kind='repo'` and refuses another build's token (401).
- **5H (H2, L2, M7):** a revision cancelled while queued (only `base.bundle`): BuildDetail `can_iterate`
  true and `download_url` set; `POST …/iterate` on it → 201, the new revision's `base.bundle` bytes equal
  its `base.bundle`; its `download.zip` holds the parent's code; iterate on revision 1 → 409 "latest is
  rev 2" (unchanged rule); the same for a revision that failed before its first commit with retries used
  up; retry on a failed non-latest revision → 409 `not_latest`; `GET /api/builds` with 50 failed builds →
  ≤ 6 SQL statements (counted) and the same `partial_demo_url`s as the per-row walk; `GET
  /api/builds/{id}` makes no storage call when `bundle_kind` is set (storage spy); a terminal build with
  NULL `bundle_kind` → one lookup, then persisted.
- **5I:** M1: during a round whose fake CLI sleeps 5 s, `engine.pool.checkedout() == 0` (sampled
  mid-call); two concurrent claims → one wins; an expired lease is reclaimable; rounds from `POST
  /api/builds` and MCP `start_build` run on `code0-intake-*` threads only; 20 concurrent ideas with
  `pool_size=2, max_overflow=0` → no 5xx, all first rounds done. M3: the rendered `build.md` has the four
  BRIEF values inside `<user_text>` and the data rule; a brief containing `</user_text>` renders without an
  early closer; MCP `start_build`'s idea reaches the fake CLI wrapped; `iterate.md` wraps the brief; golden
  file regenerated. M4: a new session expires 12 h after creation, cookie `Max-Age=43200`. L1: `aud =
  ["code0","x"]` and a mismatching `azp` → refused. M5/L9: a 5th stream of one user closes the 1st; the
  151st stream → 503; a stream ends at its (test-shortened) lifetime; deleting the session mid-stream ends
  it within the (test-shortened) re-check. L6: all lines logged during one request share a `request_id`;
  `X-Request-Id` is echoed and a malformed one replaced; worker calls carry `X-Request-Id`;
  `X-Cloud-Trace-Context` → the trace field. M10: `def _iso`, `def resume_label`, `def hash_token` are each
  defined exactly once under `src/code0`.

**Phase 5 gate (5J — all must pass, in order):**
1. Migration on a scratch DB: `createdb code0_hard_5j_1_mig && CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_hard_5j_1_mig?host=/tmp' uv run alembic upgrade head && CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_hard_5j_1_mig?host=/tmp' uv run alembic current` → `0005_hardening (head)`; then `alembic downgrade -1 && alembic upgrade head` on the same DB.
2. `createdb code0_hard_5j_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_hard_5j_1_test?host=/tmp' uv run pytest -q` → 0 failed, 7 skipped, passed ≥ 1866 + all Phase 5 tests.
3. `CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_hard_5j_1_test?host=/tmp' uv run pytest tests/e2e/test_ui_fake.py -q` → green (includes the `mvp_spy` B1 regression).
4. `shellcheck deploy/*.sh && bash deploy/deploy.sh > /tmp/code0_hard_plan.txt` → exit 0; the plan contains the "Phase 5 deploy plan" commands; `tests/unit/deploy/test_deploy_static.py` (in step 2) saw 0 gcloud calls.
5. **Real e2e (ONE run):** `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_build.py -q -s` — local server (both ports), real CLI + harness. Beyond its Phase 1 assertions, the test (updated in 5B) asserts: the build's `demo_url` from `GET /api/builds/<id>` is `http://127.0.0.1:<demos port>/apps/<id>/` and its origin (scheme, host, port) is **different** from the server's base URL origin; `GET <base>/apps/<id>/` (no redirect following) → 307 with `Location` == `demo_url`; `GET <demo_url>` → 200 HTML whose `Content-Security-Policy` contains `sandbox`; the add-todo / list-todos round-trip goes through `demo_url` (the demos origin), not the base URL; the server log has an `/internal/demos/<id>` request answered 200 and a `demo action=started` line for the build.
6. **Whole-tree drift audit** (qa-auditor): every Phase 5 statement in spec/architecture.md, api.md, data.md, agent.md §4.4/§4.9/§4.10 and the capability files matches the code; no stale claim remains (grep: "same origin", "Single origin", `86400` outside history notes, relative `/apps/` in API outputs, "dispatch on every API hit"); README documents both ports, every new `CODE0_*` setting, the demos service and the tick; `deploy/README.md` documents the new resources, costs, verification and rollback.
7. Working tree clean; committed by the orchestrator (`phase-5: hardening`).

**PENDING items (Phase 5)**
- **PENDING-DEPLOY:** in order, from an image that contains 5F (never a 5D/5E image — the 23400 s job
  timeout needs pause-exit) — `deploy.sh --apply --only apis,accounts,image,migrate` (0005 is
  expand-only; the running Phase 4 revision keeps working), `--only job,demos,service`, `--only
  scheduler,verify` (spec/architecture.md → "Phase 5 deploy plan"). Then the deployed e2e
  (`test_real_build.py` with `CODE0_E2E_BASE_URL` + `CODE0_E2E_SESSION_COOKIE`) must show a `demo_url` on
  `code0-demos-870371939888.us-central1.run.app`.
- **PENDING-HUMAN (owner):** accept "What a demo can reach" (spec/architecture.md → "Demos on their own
  origin"): notably any demo's code can fetch the code of any currently demoable build through the demos
  service's identity.
- **PENDING-HUMAN (owner):** decide GCS retention (e.g. a lifecycle rule deleting `builds/*/stream/`
  after 180 days) — documented, not applied.
- **PENDING-HUMAN:** apply `0005_hardening` to the local dev DB `code0` (`uv run alembic upgrade head`).

**How the user tests it:** apply the migration; run `uv run python -m code0` — the UI is on
http://localhost:8001/ and demos open on http://127.0.0.1:8002/apps/<id>/ (the "Open demo" link goes
there; an old `http://localhost:8001/apps/<id>/` link redirects). In the browser's devtools on a demo
page, `fetch("http://localhost:8001/api/me", {credentials: "include"})` fails. Locally the in-process
loops keep running, so "nobody has code0 open" is proven by the 5E tests and in the cloud: after the
deploy, pick "decide for me after 5 minutes", start a build, close every code0 tab and the laptop; on
return the intake card shows `Assumed:` and the build went on; a build that hit a usage limit shows
"Resumed after the usage limit" about a minute after the reset and finishes. `gcloud scheduler jobs
describe code0-tick` shows it running every minute.
