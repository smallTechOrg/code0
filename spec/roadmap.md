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
| any visitor (Round 2 R1) | none | read the public product page at `https://code0.smalltech.in/` and start "Sign in with Zer0" |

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
- [ ] (Round 2 R1) code0 answers at `https://code0.smalltech.in`; a signed-out visitor at `/` sees the product page with "Sign in with Zer0"; a signed-in person at `/` sees the app as before (dark theme).
- [ ] (Round 2 R1) A code0 revision that serves no traffic never claims an intake round or starts a build.
- [ ] (Round 2 R1) Every code0 GCP resource is declared in `smallTechOrg/infra` (`product_code0.tf`); `deploy/deploy.sh` only builds and rolls out the image.

## Out of Scope (whole product, until a phase below adds it)

- Streaming the full agent transcript or thinking to the UI (raw log is kept in storage only).
- MVP stacks other than a Python web app (FastAPI or Flask) with SQLite; MVPs needing other databases, Node frontends with a build step, or external paid API keys.
- Running more than one build at a time per tenant.
- Persisting demo data (demo SQLite data is ephemeral; it resets when the demo restarts).
- Billing, per-user quotas, API-key–based Claude usage.
- Answering question cards from inside Slack (notifications link to the build page; answers happen there).
- Importing an arbitrary existing repository (Phase 4 iterates only on code0's own builds; see Phase 4 → "Scope decision"). Round 2 R3 adds "change an existing repo → pull request" (no demo, never merged); importing a repo as a code0 build stays out.
- Signing in people from more than one Zer0 tenant per deployment (data and Claude logins are keyed by tenant so this can come later). **Removed when Round 2 R2 lands** (R2's last slice deletes this line).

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
- **Strictly sequential:** 5A → 5B → 5C → 5D → 5E → 5F → 5G → 5H → 5I, then the gate 5J. 5A–5E were built
  on `hardening/round1` and merged into the feature branch (df46054). **5F–5J are built in Round 2 R1**
  (below → "R1"), in the order 5F → 5G → 5H → 5I → R1-S → 5J, with R1's DB names and baseline.
- **File ownership is section-scoped, not file-scoped.** Hardening cuts across files earlier phases owned
  (`main.py`, `builds/routes.py`, `worker/session.py`, `deploy/deploy.sh` …). A file may be changed by more
  than one Phase 5 slice; each slice's row says exactly what it changes in a shared file ("only: …"), and
  the auditor rejects edits outside that. Every `deploy/**` change of the phase is made by **5D**, except
  the 5E follow-ups from the 5D audit (verify probes and the H3 comment wording only).
- **Fresh DB per gate run**, named `code0_hard_<slice>_<n>_test` for 5A–5E (`<n>` = attempt from 1; scratch
  migration DB `code0_hard_<slice>_<n>_mig`). **5F–5J use the R1 names** `code0_r2p1_<slice>_<n>_test` /
  `code0_r2p1_<slice>_<n>_mig` (`<slice>` = `5f` … `5j`; Round 2 → "Rules for every Round 2 phase").
- **Every slice gate** (written with `n = 1`; 5F shown):

  ```sh
  createdb code0_r2p1_5f_1_test
  CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_5f_1_test?host=/tmp' uv run pytest -q
  CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_5f_1_test?host=/tmp' uv run pytest tests/e2e/test_ui_fake.py -q
  ```
  → 0 failed, 7 skipped, passed ≥ the baseline + the slice's new tests (baseline for 5F–5J: **2276 passed /
  7 skipped** full suite and **17 passed** `test_ui_fake.py`, measured at df46054 after the hardening merge;
  5A–5E used 1866). An existing test changed for a Phase 5 contract change is fine; a deleted test must be
  named in the slice report with its replacement. Slices that change `deploy/**` (5D, 5E) also ran
  `shellcheck deploy/*.sh && bash deploy/deploy.sh > /tmp/code0_hard_plan.txt` (dry run) and
  `tests/unit/deploy/test_deploy_static.py` must show **0 gcloud calls** in dry-run mode.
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
| **5F Pause = checkpoint and exit (H3) + state machine (M8) + `queue.py` split (M10)** | new `builds/lifecycle.py`, `builds/dispatcher.py`, `builds/cards.py`; `builds/queue.py` (→ re-export facade), `builds/worker_ops.py` (`parked`, `_succeed` via `transition` + `cancel_pending` and setting `bundle_kind='repo'` (the final snapshot stored `repo.bundle`), `_pause` edges, claim `after_limit`), `builds/internal_routes.py` (only: claim/transition payloads), new `worker/wip.py`; `parked_at` is cleared by the claim and by `finish()` (any terminal end) — **not** by the interruption requeue (a re-dispatched parked build whose worker died before claiming still resumes `after_limit`); the watchdog, `recover()` and the requeue re-check parked and the expected `runner_ref` on the locked row (a build that parked or was re-dispatched since the snapshot is left alone); `worker/session.py` (only: `pause_and_exit`, the `after_limit` start), `worker/api.py` (only: `WorkerBuild.after_limit`), `tests/fixtures/stub_worker.py` (park), `tests/unit/builds/test_lifecycle_edges.py`, `tests/unit/worker/test_wip.py`, `tests/integration/builds/test_pause_exit.py`, `tests/integration/worker/test_pause_exit_worker.py` | 5E (tick re-dispatches parked builds) |
| **5G Worker I/O off the stream reader (H5)** | new `worker/uploader.py`, `worker/sender.py`; `worker/session.py` (only: `_on_line`, `_post`, `_flush_events`, `_save_session_id`, `_claude_status`, `_snapshot` wiring, plus the uploader/sender wiring in `run()`'s `finally`, `_transition`, `pause_and_exit`, `_final_snapshot` (the cancel path drains at most `CANCEL_DRAIN_S` = 30 s) and `_after_limit_start`), `storage/chunklog.py` (`append_log` only buffers; uploads run on the flusher thread, woken by an `Event` when a chunk is due), `worker/checkpoint.py` (job form, state captured at submit; `restore_repo(with_wip=…)` fetches `refs/code0/wip` only for an after-limit start), the 5F audit follow-ups in `builds/dispatcher.py` (parked / expected-`runner_ref` re-checks on the locked row) and `worker/wip.py` (the temporary index seeded from a copy of `.git/index`, else HEAD), `worker/api.py` (only: per-call `budget_s`, `checkpoint()`), `builds/internal_routes.py` (only: `POST …/checkpoint`), `builds/worker_ops.py` (only: `register_checkpoint`), `tests/unit/worker/test_uploader.py`, `tests/unit/worker/test_sender.py`, `tests/integration/worker/test_nonblocking_io.py`, `tests/integration/builds/test_checkpoint_registration.py` | 5F |
| **5H A revision's code (H2, L2, M7)** | new `builds/code.py`; `builds/iterate.py` (copy the code key; `bundle_kind='base'`), `builds/routes.py` (only: `has_bundle`/`phase4_detail` via `code_key`; `list_builds` batching), `builds/retry.py` (L2), `export/download.py`, `export/service.py` (only: the bundle key), `demos/internal_routes.py` (only: the code key), `demos/partial.py` (only: `gated_commits`), `tests/unit/builds/test_code_key.py`, `tests/integration/iterate/test_code_fallback.py`, `tests/integration/builds/test_retry_latest.py`, `tests/integration/builds/test_list_query_count.py`, `tests/integration/builds/test_phase3_fields.py` (only: adjusted to the 5H contract) | 5G (`bundle_kind='repo'` registration) |
| **5I Intake, prompts, sessions, streams, ops, dedupe (M1, M3, M4, M5, L9, L1, L6, M10)** | `intake/service.py` (only: lease instead of `round_guard`'s advisory lock), `intake/loop.py` (only: the shared executor), `intake/routes.py` (no `BackgroundTasks`), `zer0/tools.py` (only: created hook → `intake.loop.submit`), `db/engine.py` (pool sizing), `prompts/build.md`, `prompts/iterate.md`, `worker/session.py` + `worker/iterate.py` (only: prompt value wrapping), the `build.md` golden file, `auth/sessions.py` (12 h), `auth/oidc.py` (`strict_aud`, `azp`), `builds/routes.py` (only: SSE caps, lifetime, re-check), `logging.py` (request id, trace), `worker/api.py` (only: `X-Request-Id`), new `src/code0/timefmt.py`, `src/code0/tokens.py` and the call sites of the deduped helpers — re-checked at df46054: `_iso` is defined **four** times (`builds/routes.py`, `builds/timers.py`, `tenants/service.py`, `worker/session.py`; `export/routes.py` imports the `builds/routes.py` one), `resume_label` twice (`builds/worker_ops.py`, `worker/session.py`), `hash_token` twice (`auth/sessions.py`, `builds/queue.py`) plus `queue.new_bridge_token` (used by `builds/worker_ops.py`; `builds/internal_routes.py` calls `queue.hash_token`) — so the call-site files are `builds/lifecycle.py`, `builds/worker_ops.py`, `builds/internal_routes.py`, `builds/timers.py`, `builds/routes.py`, `tenants/service.py`, `worker/session.py`, `auth/sessions.py`, `export/routes.py` (only the helper imports/calls; `notify/zer0.py`'s `_iso_z` — a `Z`-suffixed wire format — stays), `tests/unit/core/test_no_duplicates.py`, `tests/unit/core/test_request_id.py`, `tests/integration/intake/test_intake_lease.py`, `tests/integration/builds/test_sse_limits.py`, `tests/unit/auth/test_strict_aud.py`, `tests/unit/worker/test_prompt_boundary.py`; the `build.md` golden file is `tests/unit/iterate/golden/build_rendered.txt` | 5H |
| **R1-S Background loops only on the serving revision** (Round 2 R1 addition, built between 5I and 5J) | see Round 2 → R1 → "R1-S" | 5I |
| **5J Phase gate** | `README.md` (two ports, Phase 5 settings, demos service, scheduler, and R1-S: production runs no in-process loops), `NOTES.md`; fixes only through the owning slice's row | 5A–5I, R1-S |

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
  `X-Cloud-Trace-Context` → the trace field. M10 (scanning every `.py` under `src/code0`): no `def _iso`
  is left; `def iso`, `def resume_label`, `def hash_token` and `def new_token` are each defined exactly
  once (`timefmt.py` / `tokens.py`); no `def new_bridge_token` is left.

**Phase 5 gate (5J — all must pass, in order; built in Round 2 R1, so steps 5 and 6 run once, at the R1
gate, after R1-T/R1-D/R1-L — one real e2e and one drift audit cover Phase 5 and R1 together):**
1. Migration on a scratch DB: `createdb code0_r2p1_5j_1_mig && CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_5j_1_mig?host=/tmp' uv run alembic upgrade head && CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_5j_1_mig?host=/tmp' uv run alembic current` → `0005_hardening (head)`; then `alembic downgrade -1 && alembic upgrade head` on the same DB.
2. `createdb code0_r2p1_5j_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_5j_1_test?host=/tmp' uv run pytest -q` → 0 failed, 7 skipped, passed ≥ 2276 + all tests added by 5F–5I and R1-S.
3. `CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_5j_1_test?host=/tmp' uv run pytest tests/e2e/test_ui_fake.py -q` → green, ≥ 17 passed (includes the `mvp_spy` B1 regression).
4. `shellcheck deploy/*.sh && bash deploy/deploy.sh > /tmp/code0_r2p1_5j_plan.txt` → exit 0; the plan contains the "Phase 5 deploy plan" commands (R1-D replaces them afterwards); `tests/unit/deploy/test_deploy_static.py` (in step 2) saw 0 gcloud calls.
5. **Real e2e (ONE run — at the R1 gate, step 5):** `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_build.py -q -s` — local server (both ports), real CLI + harness. Beyond its Phase 1 assertions, the test (updated in 5B) asserts: the build's `demo_url` from `GET /api/builds/<id>` is `http://127.0.0.1:<demos port>/apps/<id>/` and its origin (scheme, host, port) is **different** from the server's base URL origin; `GET <base>/apps/<id>/` (no redirect following) → 307 with `Location` == `demo_url`; `GET <demo_url>` → 200 HTML whose `Content-Security-Policy` contains `sandbox`; the add-todo / list-todos round-trip goes through `demo_url` (the demos origin), not the base URL; the server log has an `/internal/demos/<id>` request answered 200 and a `demo action=started` line for the build.
6. **Whole-tree drift audit** (qa-auditor; at the R1 gate, step 6, together with R1's statements): every Phase 5 statement in spec/architecture.md, api.md, data.md, agent.md §4.4/§4.9/§4.10 and the capability files matches the code; no stale claim remains (grep: "same origin", "Single origin", `86400` outside history notes, relative `/apps/` in API outputs, "dispatch on every API hit"); README documents both ports, every new `CODE0_*` setting, the demos service and the tick; `deploy/README.md` documents the new resources, costs, verification and rollback.
7. Working tree clean; committed by the orchestrator (`phase-5: hardening`).

**PENDING items (Phase 5)** — the deploy item below is **superseded by Round 2 R1's PENDING items** (the
infra PR creates the new resources; `deploy.sh` only rolls out the image); kept as the record of what
Phase 5 needs.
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

---

## Round 2 — code0 joins the Zer0 line at code0.smalltech.in

Source: the round-2 brief (2026-12-20; Linear P-SMA-16: SMA-250, SMA-251, SMA-252). code0 becomes a
multi-tenant agent of the Zer0 line, served at `https://code0.smalltech.in`, with all its GCP resources in
Terraform. Four phases in the owner's order: **R1** hardening close-out + Terraform + domain + landing;
**R2** multi-tenant; **R3** GitHub via Zer0; **R4** Zer0 MCP. R1 is fully specified below and buildable
now. R2–R4 carry goal, slices, gates and design seams (spec/architecture.md → "Round 2 design seams");
their detailed contracts are **to be detailed when the phase starts** (one spec pass before the phase's
first slice, like this one).

**Rules for every Round 2 phase** (on top of "Rules for Phases 3, 4 and 5" above):
- **Strictly sequential**, one slice at a time, in the listed build order: sub-agents run one at a time on
  a shared Claude quota.
- **Fresh DB per gate run**, named `code0_r2p<phase>_<slice>_<n>_test` (must end in `_test`;
  `<phase>` = 1–4, `<slice>` = the slice id in lower case without the dash, e.g. `5f`, `r1s`, `r1l`, `r1g`
  for the R1 gate; `<n>` = attempt from 1), with
  `CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_<slice>_<n>_test?host=/tmp'`. A scratch
  migration DB is `code0_r2p<phase>_<slice>_<n>_mig`. **Never** the dev DB `code0`, never port 8001 (no
  gate starts the dev server; e2e servers use their own ports).
- **Every R1 code slice gate** (written with `n = 1`):

  ```sh
  createdb code0_r2p1_<slice>_1_test
  CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_<slice>_1_test?host=/tmp' uv run pytest -q
  CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_<slice>_1_test?host=/tmp' uv run pytest tests/e2e/test_ui_fake.py -q
  ```
  → 0 failed, 7 skipped, passed ≥ 2276 (the df46054 baseline) + every test added by earlier R1 slices + the
  slice's new tests; `test_ui_fake.py` ≥ 17 passed. A deleted test is named in the slice report with its
  replacement.
- **Real-CLI budget:** none in slice gates; ONE real e2e per phase gate.
- **External repositories** (`smallTechOrg/infra`, `smallTechOrg/zer0`): a phase opens a pull request on a
  new branch and **never merges it**; merging (which applies infra) is a root PENDING item. This relaxes
  the shared rule "nothing in a build creates resources in … GitHub" for those pull requests only (the
  owner authorised them in the round-2 brief); still nothing is created in GCP, Zer0 or Slack. Read-only
  `gcloud … describe/list/get-iam-policy` calls are allowed for inventories; no `gcloud` write, no
  Terraform apply.
- **Drift audit:** every phase gate ends with a whole-tree drift audit (qa-auditor) that must be CLEAN.

### R1 — Hardening close-out, Terraform, custom domain, landing page

**Goal:** code0 is finished hardening (5F–5J), safe against stale revisions (R1-S), fully described in
Terraform (R1-T), deployed by an image-only `deploy.sh` at `https://code0.smalltech.in` (R1-D), and greets
signed-out visitors with a dark product page in the Zer0 visual family (R1-L).

Capabilities touched: `autonomous-build`, `intake`, `iterate`, `hint-retry`, `demo-serving` (the rest of
Phase 5), `sign-in` (landing, custom domain, canonical host). No new capability, **no migration**
(`0005_hardening` stays head). Contracts: Phase 5 above for 5F–5J; spec/architecture.md → "Background
loops run only on the serving revision", "Custom domain and canonical host", "Infrastructure ownership
(Round 2 R1)", "R1 deploy plan"; spec/api.md → "Pages", "Canonical host"; spec/ui.md → "Screen 1 — Landing
and sign-in", "Design system".

**Build order (strictly sequential):** 5F → 5G → 5H → 5I → R1-S → 5J → R1-T → R1-D → R1-L → R1 gate.

| Slice | Owns / changes | Depends on | Gate |
|---|---|---|---|
| **5F** | Phase 5 table row 5F (incl. what the audit accepted) | 5E (merged) | slice gate, `code0_r2p1_5f_1_test` + required tests 5F |
| **5G** | Phase 5 table row 5G (incl. the audit follow-ups it owns) | 5F | slice gate, `code0_r2p1_5g_1_test` + required tests 5G |
| **5H** | Phase 5 table row 5H (incl. what the audit accepted) | 5G | slice gate, `code0_r2p1_5h_1_test` + required tests 5H |
| **5I** | Phase 5 table row 5I (call-site list corrected at df46054) | 5H | slice gate, `code0_r2p1_5i_1_test` + required tests 5I |
| **R1-S** | below | 5I | slice gate, `code0_r2p1_r1s_1_test` + required tests R1-S |
| **5J** | Phase 5 table row 5J | 5A–5I, R1-S | Phase 5 gate steps 1–4 (`code0_r2p1_5j_1_*`) |
| **R1-T** | `smallTechOrg/infra` only (no code0 file) | 5J | `tofu fmt -check`, `tofu validate`, read-only `tofu plan` (below) |
| **R1-D** | below | R1-T (names the resources it now relies on) | slice gate, `code0_r2p1_r1d_1_test` + shellcheck + dry run + required tests R1-D |
| **R1-L** | below | R1-D (`/` and `/login` behaviour under the canonical host) | slice gate, `code0_r2p1_r1l_1_test` + `tests/e2e/test_landing.py` |
| **R1 gate** | `README.md`, `NOTES.md` (fixes only through the owning slice's row) | all | "R1 gate" below |

Re-check of the 5F–5I rows against the code after the hardening merge (df46054; UI polish rounds 1 + 2
changed `web/static/build.js`, the highlight titles and the timeline): no 5F–5I row owns a `web/**` file or
`worker/highlights.py`, and every file and function they name exists as named (`worker/session.py`
`_on_line`, `_post`, `_flush_events`, `_save_session_id`, `_claude_status`, `_snapshot`, `_pause`,
`_succeed`; `builds/worker_ops.py` `_pause`, `_succeed`; `builds/routes.py` `has_bundle`,
`phase4_detail`, `list_builds`; `intake/service.py` `round_guard`, `builds_needing_round`). The one stale
item was 5I's dedupe call-site list and its M10 test, corrected in the Phase 5 table above.

#### R1-S — background loops only on the serving revision

**Incident (2026-12-06, recorded in `deploy/deploy.sh` at the revision-cleanup step):** a code0 revision
that no longer served traffic kept a live instance whose in-process loops claimed intake rounds with that
revision's own env — an exhausted Claude token — so every other intake round failed. Today
`main.py`'s lifespan starts, in **every** environment: `builds.routes.start` → `Dispatcher.start()` (a
`recover()` pass at boot, then the 2 s dispatch + watchdog loop); `intake.routes.start` → `IntakeLoop`
(1 s: card expiry + next rounds); `notify.routes.start` → `notify.loop` (5 s outbox sweep);
`builds.tick.start` arms the nudge (request-triggered only). `export.routes.start` only cleans temp dirs
and expires stale exports once at boot (no claim). The service starts no demo manager or reaper (5B).
The deploy's revision cleanup (delete every non-serving revision) narrows the window but is not a
guarantee (a failed or skipped cleanup, a rollback, a manual deploy).

**Rule** (design and reasoning: spec/architecture.md → "Background loops run only on the serving
revision"): with `CODE0_ENV=production` the service starts **no autonomous loop** — no dispatcher loop,
no boot-time `recover()`, no intake loop, no outbox loop. Every claim or advance runs only while this
instance is handling a request that Cloud Run routed to it, and Cloud Run routes the service URL and the
domain mapping only to revisions that serve traffic: `POST /internal/tick` (Cloud Scheduler), the
per-request nudge (`/api/*`), `POST /internal/builds/{id}/finished` (dispatch-next + bounded outbox
sweep), `POST /api/builds` and `POST /api/builds/{id}/intake/retry` (that build's round), an intake-card
answer (that build's next round, new below), MCP `start_build`, and — new — the round that queues a build
asks for a prompt dispatch. `CODE0_ENV=local` keeps every in-process loop (dev and the existing test
suite are unchanged).

**Owns / changes** (section-scoped, like Phase 5):
- `src/code0/config.py` (only: a read-only property `Settings.in_process_loops` = `env == "local"` — no
  new env var, so the incident can't be re-enabled by configuration);
- `src/code0/builds/routes.py` (only: `start` always creates the `Dispatcher` and sets
  `app.state.dispatcher`, and calls `await dispatcher.start()` only when `in_process_loops`; `stop`
  copes with a dispatcher that was never started; `answer` — after its transaction commits, an
  answered or "let code0 decide" **intake** card calls `intake.loop.submit(build_id)`);
- `src/code0/intake/routes.py` (only: `start` always registers the created hook and starts `IntakeLoop`
  only when `in_process_loops`; `stop` always calls `intake.loop.shutdown()`, since `submit` may have
  created the executor lazily);
- `src/code0/notify/routes.py` (only: `start` starts `notify.loop` only when `in_process_loops`);
- `src/code0/builds/tick.py` (only: new `dispatch_soon()` — the nudge without its 5 s spacing, still
  single-flight and never blocking, a no-op until armed; the module docstring states the rule). Because it
  is single-flight, a `dispatch_soon()` that lands while a nudge is in flight is dropped; a queued build it
  missed is picked up by the next nudge or tick (≤ 60 s);
- `src/code0/intake/service.py` (only: right after the transaction in which a round moves the build to
  `queued` commits, call `code0.builds.tick.dispatch_soon()`, imported inside the function; plus the
  intake follow-ups: `apply_create_options` locks the user row `FOR NO KEY UPDATE` (fixes the same-user
  create deadlock), `round_guard` answers busy when the lease claim fails on a build still in intake (never
  runs without a lease), and the lease is released only if it still holds the value this claim set);
- `src/code0/intake/loop.py` (only: `submit(build_id, retry=True)` for a build whose round is already
  pending upgrades that pending round to `retry=True`);
- `src/code0/main.py` (only: the `startup` log line gains `background_loops`: `"in_process"` |
  `"requests_only"`);
- new `tests/integration/builds/test_serving_revision_only.py`, new `tests/unit/core/test_config_loops.py`.

**Required tests R1-S** (production-configured app = `CODE0_ENV=production` with the settings production
requires — `CODE0_SESSION_SECRET` ≥ 32 chars, `CODE0_DEMOS_URL` on another origin,
`CODE0_SCHEDULER_SA_EMAIL`, `CODE0_GOOGLE_CERTS_URL` → `tests/fixtures/fake_google_oidc.py`,
`CODE0_NOTIFIER=log` (a due row turns `sent`) — the
runner monkeypatched to the `stub_worker.py` runner, `CODE0_CLAUDE_BIN` = the fake CLI with
`FAKE_CLAUDE_RECORD`; the lifespan **entered**):
1. Seeded: one `intake` build with no card (needs round 1), one `queued` build with a brief (dispatchable),
   one due outbox row, and — in a **second tenant**, so it doesn't hold the first tenant's slot — one
   `running` build whose `runner_ref` the stub runner reports dead. Wait 7 s (longer
   than the 1/2/5 s loop periods) with **no request**: the fake CLI record is empty; the queued build is
   still `queued` with `runner_ref` NULL and the stub runner's `start` was never called; the outbox row is
   still pending; the "dead" running build is still `running` (no boot `recover()`);
   `app.state.dispatcher` exists and has no task; `asyncio.all_tasks()` contains no task named
   `code0-dispatcher`, `code0-intake-loop` or `code0-notify-sweep`; the `startup` line says
   `background_loops: "requests_only"`.
2. Then `POST /internal/tick` with a scheduler ID token minted by `fake_google_oidc.py` → 200 with
   `dispatched ≥ 1`, `intake_started = 1`, `sent = 1`; the intake build has its round-1 card; the queued
   build is `running` via the stub runner; the dead-runner build was handled by the watchdog (re-queued
   or failed `interrupted`, per its checkpoint).
3. Fresh production app, lifespan entered, a queued build seeded: one `GET /api/me` (valid session) → within
   3 s the build is dispatched (the nudge path), and nothing else ran before that request.
4. Production app: answering an intake card with `let_code0_decide: true` → that build's next round runs
   (fake CLI called once more) without any tick; a round whose reply is a brief moves the build to `queued`
   and `dispatch_soon()` dispatches it within 3 s without a tick.
5. Local app (`CODE0_ENV=local`), lifespan entered, the same intake build seeded: its round-1 card appears
   within 5 s with no request (the in-process loops still run locally).
6. Unit: `Settings(env="production", …).in_process_loops is False`; `Settings(env="local").in_process_loops
   is True`; there is no `CODE0_*` variable that changes it.

#### R1-T — Terraform in smallTechOrg/infra

**Deliverable:** a pull request on `smallTechOrg/infra` from a new branch
`code0-terraform-<YYYYMMDD-HHMM>` (UTC time the branch is cut, e.g. `code0-terraform-20261221-0930`), based
on `origin/main`, **never merged by the build**. Local checkout: `/Users/sai/workspace/code/infra`; root
`gcp/ai-agent-boilerplate0/`. Conventions to follow (read-only references): `README.md` (ownership table,
"Not in code"), `product_inbox0.tf` (service shell + `lifecycle.ignore_changes`, domain mapping, secret
containers), `product_cloud0.tf` (adopted service + job, product-owned SA), `product_scraper0.tf`
(import blocks, scheduler job), `platform_sql.tf` (product databases and users), `platform_ci.tf` (WIF).

**Step 0 — read-only inventory** (saved into the PR body): `gcloud run services describe code0` /
`code0-demos`, `gcloud run jobs describe code0-worker` / `code0-migrate`, `gcloud storage buckets
describe gs://code0-builds-ai-agent-boilerplate0`, `gcloud artifacts repositories describe code0
--location us-central1`, `gcloud iam service-accounts list --filter='email~^code0-'`, `gcloud secrets
list --filter='name~/secrets/code0-'`, and `get-iam-policy` of the bucket, every `code0-*` secret, the
`code0-run` / `code0-worker` SAs, service `code0` and job `code0-worker`; `gcloud scheduler jobs describe
code0-tick`; `gcloud beta run domain-mappings describe --domain code0.smalltech.in --region us-central1`;
`gcloud sql databases describe code0 --instance ai-agent-db` and `gcloud sql users list --instance
ai-agent-db`. Every resource or binding below that **exists** gets an import block; one that does not
exist is created (listed as "added" in the PR body). Bindings that exist but are not in the desired state
(e.g. B3 leftovers: `code0-worker` with `roles/storage.objectAdmin` on the bucket or `secretAccessor` on
`code0-database-url` / `code0-claude-oauth-token`) are **not** imported; the PR body lists them as a
PENDING-HUMAN removal (Terraform's `*_iam_member` resources are additive and can't express their absence).

**New file `product_code0.tf`** — header comment in the inbox0 style: what the product is (smallTechOrg/code0;
service `code0` + build job `code0-worker` + migrate job `code0-migrate` + demos service `code0-demos`, one
image), who rolls out revisions (`deploy/deploy.sh` in smallTechOrg/code0, run by the owner — image, env,
flags; Terraform ignores them), DNS note (CNAME `code0` → `ghs.googlehosted.com.` at GoDaddy, live).
`locals { code0_service_url = "https://code0-${local.project_number}.${local.region}.run.app" }` (the
deterministic URL; `CODE0_INTERNAL_URL`, the tick URI and audience). Labels on every labelable resource:
`product = "code0"`, `env = "production"`.

| Resource (Terraform address) | Real name | Import or new | Notes |
|---|---|---|---|
| `google_cloud_run_v2_service.code0` | `code0` | import | `ingress = INGRESS_TRAFFIC_ALL`, `deletion_protection = true`, **run.app URL kept** (no `default_uri_disabled`: the worker, the tick, the demos service's token audience and the transition all use it); `template { service_account = code0-run; containers { image = placeholder } }`; `lifecycle { ignore_changes = [client, client_version, template, scaling, build_config, traffic] }` (as inbox0) |
| `google_cloud_run_v2_job.code0_worker` | `code0-worker` | import | `deletion_protection = true`; `ignore_changes = [client, client_version, template]` (as cloud0-migrate) |
| `google_cloud_run_v2_job.code0_migrate` | `code0-migrate` | import | same |
| `google_cloud_run_v2_service.code0_demos` | `code0-demos` | **new** (import if the inventory finds it) | service shell like inbox0: SA `code0-demos`, placeholder image `us-docker.pkg.dev/cloudrun/container/hello` until `deploy.sh` rolls out, run.app URL kept (it **is** the demos origin), same `ignore_changes` |
| `google_storage_bucket.code0_builds` | `code0-builds-ai-agent-boilerplate0` | import | `location = US-CENTRAL1`, uniform bucket-level access, `public_access_prevention = "enforced"`, `STANDARD`; no lifecycle rule (retention is a PENDING-HUMAN decision, Phase 5) |
| `google_artifact_registry_repository.code0` | `code0` (us-central1, DOCKER) | import | |
| `google_service_account.code0_run` / `code0_worker` | `code0-run`, `code0-worker` | import | kept in the product file, like `cloud0_reader` |
| `google_service_account.code0_demos` | `code0-demos` | **new** (or import) | description "code0 demos (Cloud Run; no roles)"; **no binding anywhere** |
| `google_service_account.code0_scheduler` | `code0-scheduler` | **new** (or import) | "code0 tick (Cloud Scheduler invoker)" |
| `google_secret_manager_secret.code0[each]` (for_each) | `code0-claude-oauth-token`, `code0-claude-token-smalltech`, `code0-database-url`, `code0-db-password`, `code0-github-token`, `code0-mcp-token`, `code0-session-secret`, `code0-zer0-client-secret` | import | containers only, `replication { auto {} }`, `deletion_protection = false` (convention); **never** a `google_secret_manager_secret_version` |
| `google_cloud_run_v2_service_iam_member.code0_public` | `allUsers` → `roles/run.invoker` on `code0` | import | |
| `google_cloud_run_v2_service_iam_member.code0_demos_public` | `allUsers` → `roles/run.invoker` on `code0-demos` | new | public demos |
| `google_cloud_run_v2_service_iam_member.code0_tick_invoker` | `code0-scheduler` → `roles/run.invoker` on `code0` | new | its only binding |
| `google_storage_bucket_iam_member.code0_run_builds` | `code0-run` → `roles/storage.objectAdmin` on the bucket | import | |
| `google_secret_manager_secret_iam_member.code0_run_read[each]` | `code0-run` → `secretAccessor` on `code0-claude-oauth-token`, `code0-zer0-client-secret`, `code0-session-secret`, `code0-database-url`, `code0-github-token`, `code0-mcp-token` | import | |
| `google_secret_manager_secret_iam_member.code0_run_tenant_token[each]` | `code0-run` → `secretAccessor`, `secretVersionAdder`, `secretVersionManager` on `code0-claude-token-smalltech` | import | |
| `google_service_account_iam_member.code0_run_signs_as_itself` | `code0-run` → `roles/iam.serviceAccountTokenCreator` on `code0-run` | import | V4 signed URLs |
| `google_service_account_iam_member.code0_run_acts_as_worker` | `code0-run` → `roles/iam.serviceAccountUser` on `code0-worker` | import | |
| `google_cloud_run_v2_job_iam_member.code0_run_worker[each]` | `code0-run` → `roles/run.jobsExecutorWithOverrides`, `roles/run.viewer` on job `code0-worker` | import | |
| `google_cloud_scheduler_job.code0_tick` | `code0-tick` | **new** (or import) | `schedule = "* * * * *"`, `time_zone = "Etc/UTC"`, `attempt_deadline = "300s"`, `retry_config { retry_count = 0 }`, `http_target { http_method = "POST", uri = "${local.code0_service_url}/internal/tick", oidc_token { service_account_email = code0-scheduler, audience = local.code0_service_url } }` |
| `google_cloud_run_domain_mapping.code0_smalltech_in` | `code0.smalltech.in` → `code0` | **new** | exactly the inbox0 block (`metadata.namespace = "ai-agent-boilerplate0"`, `force_override = false`, `ignore_changes = [spec[0].certificate_mode]`) |

**`platform_sql.tf`** (the convention puts each product's database and user there): `google_sql_database.ai_agent_db_code0`
(`code0`, UTF8, `en_US.UTF8`, `deletion_policy = "DELETE"` like its neighbours) and
`google_sql_user.ai_agent_db_code0` (`code0`, no password in code — set by hand, the value is in
`code0-db-password`), each with an import block next to it. `platform_apis.tf` already lists
`cloudscheduler.googleapis.com` and Cloud Run — no change.

> **Assumed:** import IDs follow the provider's documented formats (e.g.
> `projects/ai-agent-boilerplate0/locations/us-central1/services/code0`,
> `projects/ai-agent-boilerplate0/secrets/<name>`, IAM members as `"<resource id> <role> <member>"`); the
> builder confirms each against the provider docs for the version pinned in `versions.tf` (`~> 6.0`).
> **Assumed:** on imported resources the only in-place changes allowed in the plan are added `labels`
> (`product`, `env`) and Terraform-only fields (`deletion_protection`); each is listed in the PR body;
> any other change is a mismatch to fix in HCL before the PR is opened. **Assumed:** the uptime check
> (`local.public_hosts`, monitoring) is **not** added in this PR — like inbox0, it follows once the managed
> certificate is issued, so the "Public endpoint down" alert can't fire during issuance; and no
> keep-warm (code0 scales to zero by design).

**GitHub Actions deploy via WIF — decision: OUT for R1.** > **Assumed:** the owner-run, image-only
`deploy.sh` is the R1 deploy path. A workflow needs a WIF provider for `smallTechOrg/code0`, membership in
the `zer0` deployer group (`platform_deployers.tf`: `roles/run.admin` on two services and two jobs, actAs
`code0-run` / `code0-worker` / `code0-demos`, Cloud Build submit rights, `secretmanager.viewer` on `code0-*`,
`compute.networkUser` on the default subnet for the VPC-attached service and migrate job) and a CI-held
image build — a separate, reviewable infra change with no R1 user value. `deploy.sh`'s rollout steps are
written as the exact commands such a workflow would run, so adding it later is mechanical. Recorded in
spec/architecture.md → "Infrastructure ownership (Round 2 R1)".

**PR body:** what the PR adopts and creates; the step-0 inventory; the plan summary line; the merge
consequences in order — `code0-demos` appears serving the placeholder "hello" page until `deploy.sh`
rolls out (public, harmless); `code0-tick` starts calling `/internal/tick` every minute (a pre-Phase-5
image answers 404 until the R1 image is deployed — noisy, harmless); the domain mapping's certificate is
issued asynchronously (minutes to about an hour; DNS is already live); leftover bindings to remove by
hand; the fallback if creating the domain mapping fails for lack of a verified domain owner on the apply
identity (the root creates it with `gcloud beta run domain-mappings create --service code0 --domain
code0.smalltech.in --region us-central1` and the mapping becomes an import in a follow-up commit, as
`product_scraper0.tf` did).

**Gate R1-T** (from `/Users/sai/workspace/code/infra/gcp/ai-agent-boilerplate0`):
1. `tofu fmt -check` → exit 0 (CI keeps `main` formatted, so a failure is in the PR's own files).
2. `tofu init -backend=false -input=false && tofu validate` → "Success! The configuration is valid."
3. If credentials work: `export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token) && tofu init
   -input=false -reconfigure && tofu plan -lock=false -input=false -no-color > /tmp/code0_r1t_plan.txt` →
   its `Plan:` line reads `Plan: <I> to import, <A> to add, <C> to change, 0 to destroy.` where `<A>` is the
   new resources above (seven when none of them exists yet: `code0-demos` service, its public binding, the
   tick invoker binding, two SAs, the scheduler job, the domain mapping) plus any desired binding the
   inventory found missing (each named in the PR body), `<C>` only the label/Terraform-only changes
   allowed above, and every resource address in the plan is a `code0` one (`grep -E '^  # ' … | grep -v code0`
   prints nothing — or, if `main` itself already drifts, exactly the lines a plan of an untouched
   `origin/main` checkout also prints; the PR body says so). Read-only: `-lock=false`, no apply. If credentials don't work, step 3 is replaced by the
   PR's CI plan comment, which must satisfy the same checks before the root merges.
4. The branch is committed, pushed and the PR opened — by the orchestrator, which owns git — and never
   merged; its URL goes into the R1 gate report.

**R1-T status: done.** `smallTechOrg/infra` PR **#94** is open and **not merged**. Its CI plan reads
`Plan: 32 to import, 7 to add, 13 to change, 0 to destroy.` — the 13 changes are labels only (`product`,
`env`). The `code0-tick` scheduler job's OIDC `audience` (and `uri`) is the run.app URL
(`local.code0_service_url`), not the custom domain. Merging it is the root's PENDING item below.

#### R1-D — `deploy.sh` shrinks to image rollout + the custom domain

**Owns / changes:** `deploy/deploy.sh`, `deploy/README.md`, `deploy/cloudbuild.yaml` (only if a step needs
it), `tests/unit/deploy/test_deploy_static.py`, new `src/code0/canonical_host.py`, `src/code0/main.py`
(only: add `CanonicalHostMiddleware` between `RequestLoggingMiddleware` and `OriginGuardMiddleware`),
`src/code0/origin_guard.py` (only: the allowed-origin set adds the origin of `effective_internal_url`),
`tests/unit/core/test_canonical_host.py` (new), `tests/unit/core/test_origin_guard.py` (additions),
`tests/unit/core/test_config_phase5.py` (only: the middleware-order test now expects log → canonical host
→ origin guard → nudge → body cap), `tests/unit/auth/test_redirect_uri_public_url.py` (new), `README.md`
(only: the Deploy section).

**`deploy/deploy.sh` after R1-D** (spec/architecture.md → "R1 deploy plan" is the exact command list):
- Steps become `image migrate job demos service verify`. `image`: `gcloud builds submit` (unchanged).
  `migrate`: `gcloud run jobs update code0-migrate --image …` (same flags as today) then `gcloud run jobs
  execute code0-migrate --wait`. `job`: `gcloud run jobs update code0-worker …`. `demos`: `gcloud run
  services update code0-demos …`. `service`: `gcloud run services update code0 …`, then the revision cleanup
  (kept exactly). `verify`: read-only.
- **Rollout only, never create:** every rollout uses `update` (which fails on a missing resource) — never
  `gcloud run deploy`, `jobs deploy`, `create`, `services enable`, `add-/remove-iam-policy-binding`,
  `secrets create`, `versions add|access`, `sql …`, `scheduler …`, `domain-mappings create`. In `--apply`
  mode each step first checks (read-only `describe`) that its target exists, else exits 1 with "<name> does
  not exist — it is created by smallTechOrg/infra (gcp/ai-agent-boilerplate0/product_code0.tf); merge that
  PR first". `--allow-unauthenticated` is dropped (the `allUsers` invoker bindings are Terraform's).
- Removed steps `apis registry bucket accounts secrets database iam scheduler`: `--only` naming one exits 2
  with "step <s> is owned by smallTechOrg/infra (product_code0.tf); deploy.sh only rolls out images". The
  `B3` and `TENANTS` knobs and every secret-value helper (`add_secret_value`, `random_*`, `secret_value`,
  `db_url_value`, `create_sql_user`, the SQL Admin `curl`) are deleted; deploy.sh then handles **no secret
  value at all**. Kept read-only: `secret_has_version` (Cloud Run refuses a reference to a versionless
  secret: the Claude-token gate and the conditional `CODE0_GITHUB_TOKEN` mount stay).
- `PUBLIC_URL` defaults to `https://code0.smalltech.in` (so `CODE0_PUBLIC_URL` in the service env is the
  custom domain); `INTERNAL_URL` stays `SERVICE_URL` (the run.app URL). The top comment and `usage` describe
  the ownership split; the stale `SERVICE_MAX_INSTANCES` comment ("demos + background loops stay coherent")
  becomes "one instance: the SSE caps and the per-process tick lock assume one".
- `verify` keeps every Phase 5 and B3 read-only check and adds: `curl -sS -o /dev/null -w '%{http_code}
  %{redirect_url}' ${SERVICE_URL}/login` must be `302 ${PUBLIC_URL}/login` (fail closed); `curl -fsS
  ${PUBLIC_URL}/health` and the domain mapping's `Ready` condition (`gcloud beta run domain-mappings
  describe --domain <host> --region <region> --format=…`) are **warn only** (`WARN domain: …`: the managed
  certificate is issued asynchronously).
- Dry run stays the default, makes **0 gcloud calls**, prints every command — before each rollout a
  `# requires <name> (checked with: gcloud run … describe …)` comment line naming the target `--apply`
  checks; `shellcheck` clean.

**Run.app URL during the transition — decision** (spec/architecture.md → "Custom domain and canonical
host"): > **Assumed:** in production, a browser **page** request (GET/HEAD) that arrives on any host other
than `CODE0_PUBLIC_URL`'s gets **302** to the same path and query on `CODE0_PUBLIC_URL`; everything a
machine calls keeps working on the run.app host and is never redirected (`/api/`, `/internal/`, `/mcp`,
`/health`, `/healthz`, `/static/`, `/apps/`, `/favicon.ico`, and `/auth/zer0/callback` so a sign-in
started before the switch can finish where it began). 302, not 301/308: nothing is cached permanently, so
the domain can be rolled back. The OIDC `redirect_uri` is always `CODE0_PUBLIC_URL/auth/zer0/callback`;
the session cookie is host-only, so a person signed in on the run.app host signs in once more on the
custom domain. The origin guard also accepts the origin of `CODE0_INTERNAL_URL` (code0's own run.app
origin), so an already-open run.app tab's API calls keep working instead of getting 403. Demos stay on
the `code0-demos` run.app origin, cross-site to `code0.smalltech.in`.

**Required tests R1-D:**
- `test_canonical_host.py`: production settings with `CODE0_PUBLIC_URL=https://code0.smalltech.in`:
  `GET /` with `Host: code0-870371939888.us-central1.run.app` → 302 `Location: https://code0.smalltech.in/`,
  `Cache-Control: no-store`; `/b/b_aaaaaaaaaa?x=1` and `/login?next=/b/b_x` keep path and query; HEAD → 302;
  `POST /auth/logout` on the run.app host is not redirected; `/api/me`, `/internal/tick`,
  `/internal/demos/b_aaaaaaaaaa`, `/mcp`, `/health`, `/healthz`, `/static/app.css`, `/apps/b_aaaaaaaaaa/`,
  `/favicon.ico`, `/auth/zer0/callback?code=x&state=y` are not redirected; `Host: code0.smalltech.in` → no
  redirect; `CODE0_ENV=local` (Host `127.0.0.1:8011`, public URL `http://localhost:8001`) → never redirects.
- `test_origin_guard.py` additions (same production config, `CODE0_INTERNAL_URL` = the run.app URL):
  `Origin: https://code0.smalltech.in` → allowed; `Origin` = the run.app origin → allowed;
  `Origin: https://zer0.smalltech.in` → 403; `Sec-Fetch-Site: same-site` → 403 (another `*.smalltech.in`
  page); `Origin` = the demos run.app origin → 403.
- `test_redirect_uri_public_url.py`: the authorize URL's `redirect_uri` and the token exchange's
  `redirect_uri` are `https://code0.smalltech.in/auth/zer0/callback` under that config (fake issuer).
- `test_deploy_static.py` (rewritten for the new plan; each deleted test named in the report with its
  replacement): the default dry run prints steps `image migrate job demos service verify` in that order,
  0 gcloud calls; it contains `gcloud builds submit`, `gcloud run jobs update code0-migrate`, `gcloud run jobs
  execute code0-migrate … --wait`, `gcloud run jobs update code0-worker … --task-timeout 23400s`, `gcloud run
  services update code0-demos … --args demos … --clear-network --clear-secrets`, `gcloud run services update
  code0 …` with `CODE0_PUBLIC_URL=https://code0.smalltech.in` and
  `CODE0_INTERNAL_URL=https://code0-870371939888.us-central1.run.app`, and the revision-cleanup line; it
  contains **none** of: `services enable`, `artifacts repositories create`, `buckets create`,
  `service-accounts create`, `secrets create`, `versions add`, `versions access`, `add-iam-policy-binding`,
  `remove-iam-policy-binding`, `sql databases`, `sql users`, `scheduler jobs create`, `scheduler jobs
  update`, `domain-mappings create`, `gcloud run deploy`, `gcloud run jobs deploy`,
  `--allow-unauthenticated`; `--only iam` (and every other removed step) → exit 2 with the infra pointer;
  `--apply` against recording stubs where `describe` of `code0-demos` fails → exit 1 with the infra
  pointer and no `update` call recorded; with every target present → calls in the order image, migrate
  update, migrate execute, job, demos, service, revision cleanup, verify; verify exits 1 when
  `${SERVICE_URL}/login` is not `302 ${PUBLIC_URL}/login`, and only warns (exit 0) when the custom domain's
  `/health` fails or the mapping is not Ready; the text of `deploy/deploy.sh` contains neither `versions
  access` nor `versions add`; the existing Dockerfile/ignore-file tests stay; shellcheck clean.

**Gate R1-D:** the R1 code slice gate with `code0_r2p1_r1d_1_test`, plus `shellcheck deploy/*.sh && bash
deploy/deploy.sh > /tmp/code0_r2p1_r1d_plan.txt && ! grep -qE 'gcloud run (jobs )?deploy|iam-policy-binding|secrets create' /tmp/code0_r2p1_r1d_plan.txt` → exit 0.

#### R1-L — public landing page (dark)

**Decision** (spec/ui.md → "Screen 1 — Landing and sign-in"): `GET /` for a signed-out visitor answers
**200** with the landing page (no redirect); `GET /login` renders the **same** page (it stays the target of
`/b/<id>`, `/settings` and 401 redirects, `?next=` and `?error=`); the signed-in `/` is the app,
functionally unchanged. > **Assumed:** the whole app goes dark, not only the landing: every colour in
`app.css` is already a `:root` token (no hard-coded colour below `:root`), so the dark theme is a token
swap plus the `color-scheme` / `theme-color` meta tags — one consistent family.

**Owns / changes:** `src/code0/web/routes.py` (`/` signed-out → landing; `render_login()` renders
`landing.html`), `src/code0/web/pages.py` (only: `ERROR_SHELL`'s meta tags), new
`src/code0/web/static/landing.html`, `src/code0/web/static/login.html` (deleted), `static/login.js`
(drives the landing: flags, `next`, known error codes — same rules as today), `static/app.css` (dark tokens
+ landing section styles), `static/index.html`, `build.html`, `settings.html`, `forbidden.html`,
`notfound.html` (only: `color-scheme` and `theme-color` meta), `tests/e2e/test_landing.py` (new),
`tests/e2e/test_ui_fake.py` (only: `dev_login` no longer expects a redirect from `/`; the signed-out `/`
assertions (≈ lines 513, 542, 1038) expect the landing; the focus-ring contrast is measured against the
page background instead of white), `tests/unit/web/test_pages.py` (only: `landing.html` instead of
`login.html`, dark meta), new `tests/unit/web/test_landing_route.py`, `README.md` (only: the Run section —
landing and dark theme).

**Content and visual rules:** spec/ui.md → "Screen 1 — Landing and sign-in" (exact copy and test ids) and
"Design system" (dark tokens; the traits shared with zer0.smalltech.in). The builder studies
`https://zer0.smalltech.in` read-only with `curl` and the source in the git submodule
`/Users/sai/workspace/code/zer0/web` (`code/src/app/globals.css`, `code/src/app/components/zer0/zer0Home.tsx`)
— shares palette, typography and layout rhythm, copies no branding text, logo or script, and never presents
code0 as Zer0.

**Required tests R1-L:**
- `tests/unit/web/test_landing_route.py`: `GET /` with no session → 200, `Cache-Control: no-store`, body
  contains `data-testid="landing"` and not `data-testid="idea-form"`; with a valid session → the app shell
  (`idea-form`); `GET /login` → the landing; `GET /b/b_x` signed out → 302 `/login?next=/b/b_x`
  (unchanged); the landing's `data-zer0` / `data-dev` flags follow the settings.
- `tests/e2e/test_landing.py` (Playwright; own live server via `e2e_support.start_server` on port 8017,
  `CODE0_DEMOS_PORT=0`, `CODE0_DEV_LOGIN=1`, Zer0 configured with a `tests/fixtures/fake_issuer.py`
  instance so the CTA shows; screenshots to `$CODE0_SHOTS_DIR` when set, else the test's tmp dir):
  1. at 375×800 and 1280×900, signed out: `page.goto(base + "/")` stays on `/`; `landing-hero` visible
     with the h1 "Describe an idea. Get a working app."; `how-it-works` has 4 `how-step`; `coming-next`
     visible; `landing-footer` contains "smallTech"; `signin-zer0` visible with text "Sign in with Zer0",
     `href` starting `/auth/zer0/start`, bounding box ≥ 44 px tall and wide; `dev-login-form` visible;
     `document.documentElement.scrollWidth <= window.innerWidth`; the computed `color-scheme` contains
     `dark` and the body background's relative luminance ≤ 0.05; contrast ≥ 4.5 for the h1, the lead and
     the CTA label against their backgrounds; screenshots `landing-375.png`, `landing-1280.png`;
  2. keyboard: the first Tab focuses `skip-link`; `signin-zer0` is focused within 6 more Tabs and shows a
     2px solid outline whose colour has ≥ 3:1 contrast with the page background;
  3. signed in (dev form on the landing, role editor) at 375 and 1280: URL is `/`, `idea-form` visible, no
     `landing-hero`, no horizontal overflow at 375; screenshots `home-375.png`, `home-1280.png`;
  4. `/login?next=/b/b_x` → the landing, CTA `href` = `/auth/zer0/start?next=/b/b_x`, `dev-next` value
     `/b/b_x`; `/login?next=https://evil.example/` → CTA `href` = `/auth/zer0/start` (path-only `next`).
- `test_ui_fake.py` stays green with its edits; `test_contrast_tokens_and_focus_ring` keeps its thresholds
  (badge ≥ 4.5, field border ≥ 3, ring ≥ 3 — now against the dark background); `assert_visual_home`'s amber
  dot check still holds.

**Gate R1-L:** the R1 code slice gate with `code0_r2p1_r1l_1_test`, plus
`CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_r1l_1_test?host=/tmp' CODE0_SHOTS_DIR=/Users/sai/workspace/code/.code0-reviews/round2-p1-shots uv run pytest tests/e2e/test_landing.py -q`
→ green and the four screenshots exist in that directory.

#### R1 gate (all must pass, in order)
1. **Migration round-trip** on a scratch DB: `createdb code0_r2p1_r1g_1_mig && export CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_r1g_1_mig?host=/tmp' && uv run alembic upgrade head && uv run alembic current | grep -q '0005_hardening (head)' && uv run alembic downgrade -1 && uv run alembic upgrade head && unset CODE0_DATABASE_URL`.
2. **Full pytest:** `createdb code0_r2p1_r1g_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_r1g_1_test?host=/tmp' uv run pytest -q` → 0 failed, 7 skipped, passed ≥ 2276 + every test R1 added.
3. **Playwright:** `CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p1_r1g_1_test?host=/tmp' CODE0_SHOTS_DIR=/Users/sai/workspace/code/.code0-reviews/round2-p1-shots uv run pytest tests/e2e/test_ui_fake.py tests/e2e/test_landing.py -q` → green.
4. **Deploy script:** `shellcheck deploy/*.sh && bash deploy/deploy.sh > /tmp/code0_r2p1_r1g_plan.txt` → exit 0; the plan is exactly "R1 deploy plan"; `test_deploy_static.py` (in step 2) saw 0 gcloud calls.
5. **ONE real-CLI e2e:** `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_build.py -q -s` → passes with the Phase 5 assertions (Phase 5 gate step 5: absolute `demo_url` on the demos port, 307 from the service origin, CSP sandbox, the round-trip through `demo_url`, the `/internal/demos/<id>` 200 log line).
6. **Whole-tree drift audit** (qa-auditor) → CLEAN: Phase 5 gate step 6's list, plus: no spec or doc says the service runs its loops in production; architecture "R1 deploy plan" = `deploy.sh`'s dry run; `deploy/README.md` and README describe the infra ownership split, the custom domain and the image-only deploy; spec/ui.md's landing copy and test ids = `landing.html`; no `login.html` reference left outside history notes; no claim that the current theme is light (pre-R1 history notes excepted).
7. **Infra PR open** on `smallTechOrg/infra` (branch `code0-terraform-<YYYYMMDD-HHMM>`) with `tofu fmt -check` and `tofu validate` green (and the read-only plan, or CI's plan comment, meeting R1-T step 3); its URL in the gate report.
8. Working tree clean; committed by the orchestrator (`round2-r1: hardening close-out, terraform, domain, landing`).

**PENDING items (R1, for the root)**
- **PENDING-DEPLOY (root), in order:** merge infra PR #94 → image deploy → migrate → verify (the two items
  below spell each step out).
- **PENDING-HUMAN (root):** read the infra PR's plan (CI comment on #94: 32 to import, 7 to add, 13 to
  change — labels only, 0 to destroy), then merge it — CI applies (imports,
  `code0-demos` shell, `code0-demos` / `code0-scheduler` SAs, the tick, the domain mapping). If creating
  the domain mapping fails (no verified domain owner on the apply identity): `gcloud beta run
  domain-mappings create --service code0 --domain code0.smalltech.in --region us-central1` as the owner,
  then turn the mapping into an import in a follow-up infra commit.
- **PENDING-DEPLOY (root), after the merge:** `deploy/deploy.sh --apply` from the R1 commit (steps image →
  migrate (`0005_hardening`, expand-only) → job → demos → service → verify). Then the deployed e2e:
  `CODE0_REAL_E2E=1 CODE0_E2E_BASE_URL=https://code0.smalltech.in CODE0_E2E_SESSION_COOKIE='<code0_session
  value from a sign-in on code0.smalltech.in>' uv run pytest tests/e2e/test_real_build.py -q -s` → a
  `demo_url` on `code0-demos-870371939888.us-central1.run.app`.
- **PENDING-HUMAN (root):** remove any leftover `code0-worker` binding the infra PR body or `verify` lists
  (`gcloud storage buckets remove-iam-policy-binding …` / `gcloud secrets remove-iam-policy-binding …`).
- **PENDING-HUMAN (follow-up infra PR, after the certificate is issued):** add `code0.smalltech.in` to
  `local.public_hosts` (uptime check + "Public endpoint down" alert).
- Carried from Phase 5: owner accepts "What a demo can reach"; GCS retention decision; apply `0005_hardening`
  to the local dev DB `code0` (`uv run alembic upgrade head`).
- **Already done by the root/owner:** GoDaddy CNAME `code0` → `ghs.googlehosted.com` is live; Zer0 client
  `code0` has the redirect `https://code0.smalltech.in/auth/zer0/callback`.

**How the user tests R1:** locally, `uv run python -m code0` and open http://localhost:8001/ signed out:
the dark product page with "Sign in with Zer0" (and the dev sign-in box); sign in (dev) → the app, dark;
everything else works as before. After the root's merge + deploy: open `https://code0.smalltech.in/` →
landing → "Sign in with Zer0" → back on `code0.smalltech.in` signed in; the old
`https://code0-870371939888.us-central1.run.app/` redirects to the custom domain; demos still open on
`code0-demos-….run.app`. In the infra repo, `tofu plan` on `main` shows no code0 change.

### R2 — Multi-tenant (SMA-252)

**Goal:** any member of any Zer0 tenant who has a code0 role signs in at `code0.smalltech.in` and works in
their own tenant: builds, revisions, demos (still public by link), settings and Claude status are
isolated per tenant; a tenant with its own Claude login builds on it, every other tenant builds on the
owner's login, uncapped, through a policy seam that can later rate-limit it or hand Claude setup to Zer0.

Capabilities: `sign-in` (tenant from the ID token), `tenant-settings` (per-tenant login for any tenant),
`autonomous-build` / `intake` / `iterate` / `zer0-agent` (tenant-scoped everywhere), plus the Claude
login policy seam. Design seams: spec/architecture.md → "Round 2 design seams" → R2. **Detailed contracts
to be detailed when the phase starts.**

Decisions recorded now:
- > **Assumed:** the tenant is the ID token's `tenant` claim; the `tenant == CODE0_ZER0_TENANT` check and
  the `tenant=` authorize parameter go (Zer0 handles multi-membership and tenant choice);
  `CODE0_ZER0_TENANT` remains only as the **owner tenant** (whose owner login is the default).
- > **Assumed:** concurrency is **one build at a time per Claude login**, not per tenant and not global:
  a tenant with its own login has its own slot; all tenants on the owner login share one slot (the
  owner login is one Pro subscription; parallel builds on it would only reach its usage limit sooner and
  its limit state is shared). The queue shows the position in that slot's queue.
- > **Assumed:** per-tenant Claude logins keep the `secretmanager` store; secrets for new tenants are
  created by code0 under an IAM condition limited to the `code0-claude-token-` prefix (an infra PR), not
  pre-declared per tenant in Terraform (tenants appear at runtime).

Slices (sequential): **R2-A** foundations (settings, migration for the login-pool key on the slot /
Claude status if needed, `ClaudeLoginPolicy` stub, fake issuer minting tokens for two tenants);
**R2-B** sign-in for any tenant (+ dev login gains a tenant field locally); **R2-C** isolation pass — every
API, SSE, MCP tool, export, download and internal route scoped by tenant, with a cross-tenant test per
endpoint; **R2-D** `ClaudeLoginPolicy` + per-login slots + Claude status per login; **R2-E** tenant
settings for any tenant (secret creation under the prefix condition) + the infra PR; **R2-F** UI (tenant
name in the header, Settings, the owner-login note) + e2e; **R2 gate**; the last slice removes the "one
tenant per deployment" out-of-scope line.

Gate: R1's rules with `code0_r2p2_<slice>_<n>_test`; an isolation suite where tenant B's session, MCP
identity and build tokens get 404 / refused on every one of tenant A's resources; one real e2e: a build in
a second tenant on the owner login (fallback) runs to `succeeded`, and its demo opens by link signed out;
drift audit CLEAN. PENDING: Zer0 admin gives code0 roles to members of other tenants; infra PR for the
secret-creation condition.

### R3 — GitHub via Zer0 (SMA-250)

**Goal:** code0 reaches GitHub only with tokens borrowed from Zer0 (zer0 `spec/identity.md` C.1/C.5 token
exchange, `audience=github`): (1) a new MVP build exports into the **tenant's** GitHub org; (2) an editor
picks one of the tenant's repositories, describes a change, approves code0's plan, and gets a pull request
(draft until the repo's own tests pass) — never a push to the default branch, never a merge, never a cloud
resource for the tenant's repo, no `/apps` demo.

Capabilities: `export` (borrowed token, tenant org), new `repo-change` (plan → approve → branch → tests →
PR). Design seams: spec/architecture.md → "Round 2 design seams" → R3; spec/agent.md → "Round 2 seams".
**Detailed contracts to be detailed when the phase starts.**

Decisions recorded now:
- > **Assumed:** a Zer0 GitHub connection is required in production; without it the UI shows the plain
  sentence "Connect GitHub for your team in Zer0 first." `CODE0_GITHUB_TOKEN` stays only as a local/test
  path; the production `code0-github-token` mount is retired once R3's export is verified (infra
  follow-up).
- > **Assumed:** the **service** does all GitHub I/O with the borrowed token (clone → bundle, push the
  `code0/<id>` branch from the worker's bundle, open/update the PR, read check runs and deployments); the
  worker never holds a GitHub token (B3 stays intact), so a build session cannot push to the default
  branch even if a repo's content tries to make it.
- The zer0 PR (PENDING-HUMAN to merge): a code-write scope, e.g. `github:code.write` → `contents:write`
  (+ `workflows: read`, `deployments: read` for CI status and preview links). The Zer0 GitHub App
  `zer0-by-smalltech` already has `contents:write`, `administration:write`, `deployments:read`, accepted
  on smallTechOrg; other orgs accept it themselves (PENDING-HUMAN per org).

Slices (sequential): **R3-A** zer0 PR (scope) — external repo; **R3-B** token-exchange client + fake Zer0
exchange; **R3-C** export via the borrowed token into the tenant org; **R3-D** repo change: data model,
repo picker (list via the borrowed token), plan session (read-only) and the PLAN card (files, approach, a
design mock for UI changes); **R3-E** approval (editor) → working session on branch `code0/<id>` → the
repo's own tests (detected command) → results; **R3-F** PR open (draft until tests pass) with summary,
test results, risks, before/after screenshots when the app can run in the worker sandbox, and the repo's
preview-deploy link when its CI provides one; **R3-G** UI + e2e; **R3 gate**.

Gate: `code0_r2p3_<slice>_<n>_test`; the fake GitHub (extended: branches, PRs, check runs, deployments)
and fake Zer0 exchange suites, including "no push to the default branch ever" and "the worker env holds
no GitHub token"; one real e2e against a smallTechOrg sandbox repository: a change ends as an open PR
(draft → ready after tests), never merged; drift audit CLEAN.

### R4 — Zer0 MCP (SMA-251)

**Goal:** Zer0 routes code tasks to code0 and falls back to its own GitHub tools (`tools0 github_*`) only
when code0 errors or is unavailable; code0's MCP surface grows to `start_build` (exists),
`start_repo_change` (plan approval in the code0 UI or through a Zer0 confirm), build/change status with
links, and `ask_code` (read-only Q&A about a repo with a borrowed `github:read` token).

Capabilities: `zer0-agent` (new tools), `repo-change` (MCP entry). Design seams: spec/architecture.md →
"Round 2 design seams" → R4. **Detailed contracts to be detailed when the phase starts.**

Decisions recorded now:
- > **Assumed:** `ask_code` runs as a short worker job execution (kind `ask`, no secrets, read-only
  tools), never inside the service: Claude reading untrusted repo text in the service container could be
  steered into reading the service's env.
- Registration in Zer0: `MCP_AGENTS += code0|https://code0.smalltech.in/mcp`, bearer
  `zer0-mcp-token-code0` = `code0-mcp-token` (infra: code0 joins `zer0_agents` / `zer0_mcp_agents` in
  `platform_runtime_accounts.tf`); Zer0's routing change is a zer0 PR (PENDING-HUMAN to merge).

Slices (sequential): **R4-A** infra + zer0 PRs (registration, routing with fallback); **R4-B**
`start_repo_change` + approval via Zer0 confirm; **R4-C** status/links tool for builds and changes;
**R4-D** `ask_code` (ask job); **R4-E** e2e with the fake signer + MCP client; **R4 gate**.

Gate: `code0_r2p4_<slice>_<n>_test`; MCP client suites per tool (viewer/editor, linked/unlinked, replayed
`jti`, cross-tenant refusal); one real `ask_code` e2e on a sandbox repo; PENDING-HUMAN: in Slack, "ask
code0 what <repo> does" answers, and with code0 stopped Zer0 falls back to its GitHub tools; drift audit
CLEAN.
