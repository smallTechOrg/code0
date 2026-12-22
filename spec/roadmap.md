# code0 — Roadmap

## What

code0 is smallTech's build agent, part of the Zer0 product line. A smallTech team member (from Round 2 R2:
a member of any Zer0 tenant with a code0 role, working only inside their own team) signs in with
their Zer0 identity, types an idea into a web page, answers a short friendly Q&A ("intake"), and walks
away. code0 then builds a working MVP of the idea autonomously — driving the `claude` CLI headless,
authenticated with the tenant owner's Claude Pro subscription (R2: the team's own Claude login, else
smallTech's shared owner login) and guided by the zero-shot-harness build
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
| an editor whose team connected GitHub in Zer0 (Round 2 R3) | `editor` | export a build into the team's own GitHub org; pick one of the team's repos, describe a change, approve code0's plan and get a pull request (never merged by code0); viewers see the plan and the PR, admins see the GitHub status in Settings |
| a member of any other Zer0 tenant (Round 2 R2) | their `code0` role in **their** tenant | the same as the rows above, inside their own team only: their team's builds, demos (public by link like every demo), settings and Slack/Zer0 tools; their builds run on their team's own Claude login, else on smallTech's shared owner login |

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
- [ ] (Round 2 R2) A member of a second Zer0 tenant with a code0 role signs in, starts a build that runs on smallTech's shared owner login to `succeeded`, and its demo opens signed out; a smallTech member gets 404 on that build and never sees it listed.
- [ ] (Round 2 R2) Every API route, SSE stream, MCP tool, export, download and internal route refuses (404 / 401 / 403 / "No such build.") another tenant's resources — one test per route.
- [ ] (Round 2 R2) A team with its own Claude login builds at the same time as a build on the shared owner login; all teams on the shared login take turns and share its usage-limit state.
- [ ] (Round 2 R3) code0 reaches GitHub only with tokens Zer0 lends for a person of the right team: in production no GitHub key is configured on code0, and a build session's environment never holds a GitHub token.
- [ ] (Round 2 R3) An editor exports a finished build into their team's own GitHub organisation; a team without a Zer0 GitHub connection sees "Connect GitHub for your team in Zer0 first.".
- [ ] (Round 2 R3) An editor picks a team repo, describes a change, approves code0's plan (files, approach, tests, a design mock for UI changes) and gets a pull request from branch `code0/<id>` — draft unless the repo's own tests passed — with summary, test results, risks, before/after screenshots when the app runs, and the repo's preview link when its CI reports one; code0 never pushes to the default branch, never merges, never creates cloud resources, and serves no demo for it.

## Out of Scope (whole product, until a phase below adds it)

- Streaming the full agent transcript or thinking to the UI (raw log is kept in storage only).
- MVP stacks other than a Python web app (FastAPI or Flask) with SQLite; MVPs needing other databases, Node frontends with a build step, or external paid API keys.
- Running more than one build at a time per Claude login (a team with its own login has its own slot; all teams on the shared owner login share one).
- Persisting demo data (demo SQLite data is ephemeral; it resets when the demo restarts).
- Billing, per-user quotas, API-key–based Claude usage.
- Answering question cards from inside Slack (notifications link to the build page; answers happen there).
- Importing an arbitrary existing repository as a code0 build (Phase 4 iterates only on code0's own builds; see Phase 4 → "Scope decision"). Round 2 R3 delivers "change an existing repo → pull request" instead (no demo, never merged, no iterate/retry on a change).
- (Round 2 R3) Merging, closing or re-drafting pull requests; pushing to any branch other than `code0/<id>`; editing a repo's CI workflow files; deploying or creating cloud resources for tenant repos; Git LFS content and submodules; repos over 500 MB.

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
  `zer0-mcp-token-code0`; `MCP_AGENTS` entry `code0|https://<url>/mcp` (or `ZER0_MCP_SERVERS`) — until R4,
  which registers code0 in Zer0's agent registry instead (R4-A); Zer0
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
| L3 watchdog's serial Cloud Run calls | deferred | ≤ one slot-holding build per tenant (one tenant before R2; from R2 ≤ one per login pool — spec/architecture.md → Known limitations (R2)) and `is_alive` is cached 10 s; revisit with many tenants |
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
**R2** multi-tenant; **R3** GitHub via Zer0; **R4** Zer0 MCP. R1 is fully specified below (built, verified
and deployed). R2 is fully specified below (spec pass at c0e112e), built and verified. R3 is fully specified
below (spec pass at e37f7b7), built and verified. R4 is fully specified below (spec pass at c198843) and
buildable now.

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
runner monkeypatched to an in-test `StubRunner` (it records `start` and reports the seeded refs dead), `CODE0_CLAUDE_BIN` = the fake CLI with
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

**R1-T status: done.** `smallTechOrg/infra` PR **#94** was opened and not merged by the build (history:
#94 and its follow-up #95 have since been merged). Its CI plan reads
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

**PENDING items (R1, for the root)** (history: the infra merges — #94 and its follow-up #95 — are done)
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

Capabilities touched (≥ 3): `sign-in` (any tenant, tenant from the ID token), `tenant-settings` (any
team's admin; owner-login fallback; secret creation), `autonomous-build` (one build per Claude login; limit
state per login), `zer0-agent` (identity tenant scopes every tool), `export` (GitHub export owner-only until
R3), and `intake` / `iterate` / `hint-retry` / `notifications` / `demo-serving` (tenant-scoped, proven by
tests). No new capability file. Contracts: spec/architecture.md → **"Multi-tenant (Round 2 R2)"** (tenants,
sign-in, isolation table, `ClaudeLoginPolicy`, login pools, credentials, secret creation + the exact
Terraform, security, R2 deploy plan); spec/data.md → `0006_multi_tenant`, `builds.claude_pool`,
`claude_pool_status`; spec/api.md → the "Round 2 R2" notes on Auth, Builds, Phase 4 and MCP rows; spec/ui.md
→ Screen 1 (dev team field), Screen 2 (team chip, shared-login lines), Screen 4 (Settings for every team);
spec/agent.md §4.2, §7, §12 (no new AI capability).

**Decisions** (the three recorded before this pass are kept and made concrete):
- > **Assumed:** the tenant is the ID token's `tenant` claim (a valid Zer0 slug `^[a-z0-9][a-z0-9-]{1,30}$`,
  zer0 `Roles.validSlug`); the `tenant == CODE0_ZER0_TENANT` check and the `tenant=` authorize parameter go
  (Zer0 shows its chooser to people with several memberships); `CODE0_ZER0_TENANT` remains only as the
  **owner tenant**.
- > **Assumed:** concurrency is **one build at a time per Claude login pool** — `owner` (the owner tenant and
  every team without its own login) or `tenant:<t>` (a team's own login); FIFO across teams inside a pool;
  the queue position is the place in that pool; the usage-limit state is per pool (`claude_pool_status`).
- > **Assumed:** per-tenant Claude logins keep the `secretmanager` store; code0 creates
  `code0-claude-token-<tenant>` on a team's first save, allowed by two custom roles (infra PR #96, R2-E): an
  unconditional project-level `secrets.create`-only role (create is checked on the parent project, so a
  name condition can't cover it) and a prefix-conditioned role for everything else.
- > **Assumed:** the **owner login** = the owner tenant's saved login, else `CLAUDE_CODE_OAUTH_TOKEN`, else
  locally the logged-in CLI — "the default owner token" is whatever smallTech builds with today; a smallTech
  admin's saved login is therefore the default for every fallback team (Settings says so).
- > **Assumed:** a build keeps the pool it was dispatched on (`builds.claude_pool`) for its whole attempt,
  including a parked build's resume after a usage limit; Settings changes affect builds started afterwards.
- > **Assumed:** the policy reads only `tenant_settings.claude_token_set` (never the secret) to pick a pool, so
  queue positions and dispatch need no Secret Manager call; a flag/secret drift surfaces at the claim as a
  plain `auth` failure.
- > **Assumed:** a team on the shared login may not run "Test login" (it would exercise smallTech's login);
  with no owner login at all its "Test login" gets the plain "No Claude login" refusal instead.
- > **Assumed:** a worker's limit report from a fallback team's build is clamped to 5 h **for the shared pool
  row**, and that build's own `paused_until` to 5 h too (so it never parks on the shared slot for days; the
  re-park trade-off is in spec/architecture.md → Known limitations (R2)) — the cheapest bound on a
  cross-tenant effect.
- > **Assumed:** GitHub export stays owner-tenant-only in R2 (another team's code must not land in smallTech's
  org with smallTech's token); R3 brings each team's own org. Download works for every team.
- > **Assumed:** the header shows the tenant **slug** (Zer0's ID token has no display name); switching team =
  sign out + sign in through Zer0's chooser; no in-app switcher.
- > **Assumed:** the queue position on the shared pool counts other teams' queued builds (a number only).
- > **Assumed:** no `CODE0_*` setting selects the policy until a second policy exists.
- > **Assumed:** no `deploy/deploy.sh` change (no new env var, secret or resource on the service).

**Build order (strictly sequential):** R2-A → R2-B → R2-C → R2-D → R2-E → R2-F → R2 gate. (Cut as outlined,
with one refinement: R2-A writes the **complete** `claude/policy.py` — it is small, pure and unit-testable
on its own — and R2-D wires every caller, instead of a stub that R2-D would rewrite.)

**File ownership** is section-scoped, as in Phase 5 and R1: a row's "(only: …)" names the part of a shared
file that slice changes; a later slice never rewrites a section an earlier R2 slice owns except where its row
says so (R2-D moves R2-C's `claude/status` case onto the pool API).

**Every R2 code slice gate** (R1's rules with phase 2; written with `n = 1`; `<slice>` = `r2a` … `r2f`):

```sh
createdb code0_r2p2_<slice>_1_test
CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p2_<slice>_1_test?host=/tmp' uv run pytest -q
CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p2_<slice>_1_test?host=/tmp' uv run pytest tests/e2e/test_ui_fake.py tests/e2e/test_landing.py -q
```
→ 0 failed, 7 skipped, passed ≥ **2598** (the c0e112e baseline) + every test added by earlier R2 slices + the
slice's new tests; the Playwright run ≥ **24** passed + the Playwright tests R2 slices added. A deleted or
rewritten test is named in the slice report with its replacement (R2-B, R2-D and R2-E rewrite tests whose
premise was "one tenant" — listed in their rows). A slice that adds a migration also proves it on
`code0_r2p2_<slice>_1_mig` (Phases preamble). No slice touches the dev DB `code0` or port 8001.

| Slice | Owns / changes | Depends on | Gate |
|---|---|---|---|
| **R2-A** | below | R1 (deployed) | slice gate `code0_r2p2_r2a_1_test` + migration round-trip `code0_r2p2_r2a_1_mig` + required tests R2-A |
| **R2-B** | below | R2-A (`tenancy.valid_slug`, `policy.describe`) | slice gate `code0_r2p2_r2b_1_test` + required tests R2-B |
| **R2-C** | below | R2-B (two tenants can sign in) | slice gate `code0_r2p2_r2c_1_test` + required tests R2-C |
| **R2-D** | below | R2-C (isolation in place before work crosses tenants on one login) | slice gate `code0_r2p2_r2d_1_test` + required tests R2-D |
| **R2-E** | below + `smallTechOrg/infra` PR | R2-D (the policy reads the flag E's saves set) | slice gate `code0_r2p2_r2e_1_test` + infra gate + required tests R2-E |
| **R2-F** | below | R2-E (Settings fields) | slice gate `code0_r2p2_r2f_1_test` (incl. the new Playwright tests) + required tests R2-F |
| **R2 gate** | `README.md`, `NOTES.md` (fixes only through the owning slice's row) | all | "R2 gate" below |

#### R2-A — foundations (schema, tenancy, the policy seam, two-tenant fixtures)

**Owns / changes:**
- new `src/code0/db/migrations/versions/0006_multi_tenant.py` (spec/data.md → `0006_multi_tenant`: column,
  index, table, check constraint, the two backfills, `downgrade()`);
- `src/code0/db/models.py` (only: `Build.claude_pool` + its index in `__table_args__`; new `ClaudePoolStatus`
  model; `"claude_pool_status"` appended to `ALL_TABLES`);
- new `src/code0/tenancy.py` and new `src/code0/claude/policy.py` — complete as in spec/architecture.md →
  "The Claude login policy" (`LoginDecision`, `LoginSummary`, `ClaudeLoginPolicy`, `OwnerFallbackPolicy`,
  `get_policy` / `set_policy` / `reset_policy`, `require_login`, `describe`, `NO_LOGIN_MESSAGE`,
  `CHECK_SHARED`). **No caller changes** (R2-B uses `describe`; R2-D wires the rest);
- `src/code0/tenants/service.py` (only: `NO_LOGIN_MESSAGE` becomes `from code0.claude.policy import
  NO_LOGIN_MESSAGE` — one definition);
- `src/code0/config.py` (only: `zer0_tenant` validated with `tenancy.valid_slug` → `ConfigError("CODE0_ZER0_TENANT
  must be a Zer0 tenant id …")`; read-only property `owner_tenant`), `.env.example` (only: the
  `CODE0_ZER0_TENANT` comment = "owner tenant");
- `tests/conftest.py` (only: `sign_in(role, email=None, tenant="smalltech")`; `_isolated` also calls
  `claude.policy.reset_policy()`; constant `OTHER_TENANT = "acme"`);
- `tests/fixtures/fake_issuer.py` (only: a `tenant` attribute, default `"smalltech"`, used by `mint()` so a
  test can switch the next sign-in's tenant without touching `claims`); `tests/fixtures/fake_zer0_signer.py`
  (only if needed: `mint_identity(..., tenant=...)` per call — it already takes claim overrides);
- tests: new `tests/unit/core/test_migration_0006.py`, `tests/unit/core/test_tenancy.py`,
  `tests/unit/claude/test_policy.py` (real Postgres — the policy reads `tenant_settings`);
  `tests/unit/core/test_migration_conventions.py` (only: `test_0006_is_checked`);
  `tests/unit/core/test_migration_0004.py`, `tests/unit/core/test_migration_0005.py` (only: the head is now
  `0006_multi_tenant`).

**Required tests R2-A:**
1. Migration (scratch DB at `0005_hardening`, seeded: one `running` build with `claude_pool` absent, one
   `queued` build, `claude_status` rows `('smalltech', 'limited', now + 2 h)` and `('other', 'ok', NULL)`):
   `upgrade` → the running build's `claude_pool = 'owner'`, the queued one NULL; `claude_pool_status` has
   exactly `('owner', 'limited', <same resets_at>, <same message>)`; a seed whose only non-ok row has
   `resets_at` in the past copies nothing; `claude_status` still exists with its rows. `downgrade` removes the
   column, index and table; `upgrade` again succeeds. The expand-only checker passes on `0006`.
2. `valid_slug`: true for `smalltech`, `acme`, `a1`, `a-b`, `0x`, a 31-char slug; false for `a`, a 32-char
   slug, `Acme`, `-acme`, `acme_x`, `acme.x`, `acme x`, `""`, `None`, `5`. `tenant_pool("acme") ==
   "tenant:acme"`; `OWNER_POOL == "owner"`.
3. `Settings(zer0_tenant="Small Tech")` → `ConfigError`; `Settings().owner_tenant == "smalltech"`.
4. Policy (`CODE0_CREDENTIALS_STORE=db`, local): `decide("smalltech", "build")` → `source "owner"`, `pool
   "owner"`, `shared False`, allowed; `decide("acme", "build")` (no row) → `owner` / `owner` / `shared True` /
   allowed; with `tenant_settings('beta', claude_token_set=true)` → `decide("beta", …)` = `tenant` /
   `tenant:beta` / `shared False`; `decide("acme", "check")` → allowed False, reason `CHECK_SHARED`;
   `decide("smalltech", "check")` allowed; with store `env` and beta's flag set → beta is `owner`/shared.
   Production-shaped settings (`CODE0_ENV=production`, the production requirements, no
   `CLAUDE_CODE_OAUTH_TOKEN`, no owner flag) → every tenant `source "none"`, `pool None`, allowed False,
   reason `NO_LOGIN_MESSAGE` — `decide("acme", "check")` included (`none`, not `CHECK_SHARED`); the same
   with the owner tenant's flag set → allowed. `pools(s, {"smalltech",
   "acme", "beta"})` → `{"smalltech": "owner", "acme": "owner", "beta": "tenant:beta"}`; the owner tenant maps
   to `owner` even with its flag set. A spy store records **zero** calls across all of the above.
5. `require_login`: source `none` → `AppError` 409 `conflict`, message `NO_LOGIN_MESSAGE`, `detail.reason
   "no_claude_login"`; a test policy installed with `set_policy` that refuses shared decisions with "Quota
   used" → 409, message "Quota used", `detail.reason "claude_login_refused"`; `reset_policy()` restores
   `OwnerFallbackPolicy`. `describe("smalltech")` with the owner flag set → `source "tenant"`,
   `default_for_others True`, `shared False`; `describe("acme")` → `source "owner"`, `shared True`.
6. `sign_in("admin", tenant="acme")` → `GET /api/me` → `tenant == "acme"` (the session belongs to an `acme`
   user).

**Gate R2-A:** the R2 slice gate with `code0_r2p2_r2a_1_test`, plus
`createdb code0_r2p2_r2a_1_mig && export CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p2_r2a_1_mig?host=/tmp' && uv run alembic upgrade head && uv run alembic current | grep -q '0006_multi_tenant (head)' && uv run alembic downgrade -1 && uv run alembic upgrade head && unset CODE0_DATABASE_URL`.

#### R2-B — sign-in from any tenant (web, dev login, MCP identity)

**Owns / changes:**
- `src/code0/auth/oidc.py` (`authorize_url` drops `tenant`; `verify_id_token` takes the tenant from the
  claim with `tenancy.valid_slug` — refusal "This sign-in could not be verified. Try again." decision
  `bad_tenant`; `NO_ACCESS` formatted with the claim's tenant; the module docstring);
- `src/code0/auth/routes.py` (only: the start/callback refusal logs carry the claim's tenant when known (else
  `None`), never `settings.zer0_tenant`; `/api/me` adds `owner_tenant` and `claude_login` from
  `policy.describe`);
- `src/code0/auth/dev_login.py` (optional `tenant` form field + the form's Team input; docstring);
- `src/code0/zer0/identity.py` (tenant rule → `valid_slug`, `INVALID` / `invalid:bad_tenant`; `WRONG_TENANT`
  deleted from the module and `__all__`; docstring rule 5);
- `src/code0/web/static/landing.html`, `src/code0/web/static/login.js` (only: the dev box's Team field
  `dev-tenant`, spec/ui.md → Screen 1);
- tests (each rewritten test named in the report): `tests/unit/auth/test_oidc.py` (the `wrong_tenant` cases
  become `bad_tenant` / accepted-other-tenant cases), `tests/integration/auth/test_zer0_flow.py`,
  `tests/integration/auth/test_dev_login_routes.py`, `tests/integration/auth/test_roles_logout_me.py`,
  `tests/integration/zer0/test_mcp_identity.py` (the "serves smalltech only" case becomes accepted-acme and
  invalid-tenant cases), `tests/integration/zer0/test_mcp_tools.py` (only: the identity-tenant cases — an
  `acme` identity is accepted and scoped to `acme`; `invalid:bad_tenant` in the decision log),
  `tests/e2e/test_landing.py` (only: `dev-tenant` visible in step 1), new
  `tests/unit/auth/test_no_tenant_gate.py`.

**Required tests R2-B:**
1. Fake issuer `tenant="acme"`, roles `["editor"]`: `/auth/zer0/start` → the recorded authorize params have
   **no** `tenant` key; callback → 302 to `next`; a `users` row (`acme`, sub); `GET /api/me` → `tenant
   "acme"`, `owner_tenant false`, `claude_login {"source": "owner", "shared": true}`. The same flow with
   `tenant="smalltech"` → `owner_tenant true`, `shared false`.
2. The same `sub` signing in as `smalltech` then as `acme` (two browsers) → two `users` rows, two sessions;
   each `/api/me` shows its own tenant; logging out one leaves the other signed in.
3. `tenant` claim missing / `"Acme"` / `"a"` / 32 chars / `7` / `["acme"]` → 403 page "This sign-in could
   not be verified. Try again.", log `decision "bad_tenant"`, no `users` row, no session cookie.
4. `tenant "acme"`, roles `[]` → 403 "You don't have access to code0 in acme. Ask a Zer0 admin.".
5. Dev login: `POST /auth/dev` `tenant=acme` → user `dev:<email>` in `acme`, 302; `tenant=` (empty) →
   `smalltech`; `tenant=Acme Corp` → 422 `validation`, `detail.field "tenant"`, the exact sentence; `GET
   /auth/dev` has `<input name="tenant">`; the landing's dev box has `dev-tenant` (test_landing step 1 and a
   unit assertion on `landing.html`).
6. MCP identity (fake signer): tenant `acme`, editor → `verify_identity` returns `tenant "acme"`; tenant
   missing / `"ACME"` / 40 chars → `IdentityRefused(INVALID)` with decision `invalid:bad_tenant`; the
   `event=auth` line logs the refused tenant only when it is a string ≤ 64 chars.
7. `test_no_tenant_gate.py` (static): `src/code0/auth/oidc.py` and `src/code0/zer0/identity.py` contain no
   `zer0_tenant` and no "serves"; `src/code0/**` contains no `"code0 here serves"`.

**Gate R2-B:** the R2 slice gate with `code0_r2p2_r2b_1_test`.

#### R2-C — isolation pass (one loader, one test per route)

**Owns / changes:**
- new `src/code0/auth/scope.py` (spec/architecture.md → "Isolation rules");
- `src/code0/builds/routes.py` (only: `_load` delegates to `scope.load_build`; `phase4_detail`'s
  `github_available` = `settings.github_available and build.tenant == owner tenant`);
- `src/code0/notify/routes.py`, `src/code0/intake/routes.py` (only: the build loads in `toggle_notify` and
  `intake/retry` go through `scope.load_build`);
- `src/code0/builds/retry.py`, `src/code0/builds/iterate.py` (only: the build load goes through
  `scope.load_build`, before the Claude-login check);
- `src/code0/export/service.py` (only: `start_export` refuses non-owner tenants first — spec/architecture.md
  → "GitHub export in R2"), `src/code0/export/routes.py` (docstring only);
- `src/code0/zer0/tools.py` (only: `_get` uses `scope.tenant_build_or_none`);
- new `tests/integration/tenancy/`: `conftest.py` — the **two-tenant world**: tenants `smalltech` (A) and
  `acme` (B), each with an editor, an admin and a viewer session, and per tenant: a `succeeded` build with a
  fixture bundle (`mvp_fastapi`) and `demo_status=ready`, a `failed` build with a gated commit, a `queued`
  build, an `intake` build with a pending card, a `running` build holding a live bridge token and an unused
  claim code, one `exports` row, notification prefs. B has **its own saved Claude login** (`db` store, saved
  through `tenants.service.save_token`), so the pre-R2-D login gate lets B create builds and, after R2-D, B's
  running build sits in its own pool next to A's on the owner pool; plus `CROSS_TENANT_MATRIX` (route → the case that covers it);
  `test_route_inventory.py`, `test_cross_tenant_api.py`, `test_cross_tenant_sse.py`,
  `test_cross_tenant_export_download.py`, `test_cross_tenant_internal.py`, `test_cross_tenant_mcp.py`,
  `test_cross_tenant_settings_notify.py`, `test_demos_public.py`;
- `tests/integration/export/test_export_api.py` (only: an `acme` export case).

**Required tests R2-C** (B = an `acme` session/identity/token, A = `smalltech`'s rows; every 404 body is
compared byte-for-byte with the same request for a random unknown id `b_zzzzzzzzzz`):
1. **Route inventory:** every `APIRoute` of `create_app()` whose path starts with `/api/` or `/internal/`
   (method + path) and every MCP tool name (`TOOL_SPECS`) is a key of `CROSS_TENANT_MATRIX`; a missing one
   fails the test with its name. The matrix may mark a route `no-tenant-data` only with a reason string
   (`/internal/tick`, `/internal/demos/{build_id}`, `/internal/blob/{key:path}` — each still has a refusal
   case below).
2. **API (B's session on A's ids):** `GET /api/builds/{A}` → 404 `not_found` "Build not found."; `GET
   /api/builds` → none of A's ids; `POST …/questions/{A card}/answer` (A's build) → 404 and with B's own build
   id + A's card id → 404 "Question card not found."; `POST …/cancel` → 404 and A's build unchanged; `POST
   …/intake/retry` → 404; `POST …/retry` and `POST …/iterate` → 404 **and the fake CLI records no call and
   no row is written**; `POST …/notify` → 404; `POST /api/builds` with an extra body field `"tenant":
   "smalltech"` → 201 and the new build's tenant is `acme` (`CreateBody` ignores unknown fields; the tenant
   is never read from a body);
   `PUT /api/me/prefs` changes only B's row.
3. **SSE:** `GET /api/builds/{A}/events` → 404 before any stream byte; a B stream on B's build that is
   moved to tenant A in the DB (simulated re-tenanting) ends at the next 60-s re-check (monkeypatched to
   0.1 s).
4. **Export / download:** `POST /api/builds/{A}/export/github` → 404; `GET /api/builds/{B}/exports/{A
   export}` → 404 "Export not found."; `GET /api/builds/{A}/exports/{A export}` → 404 "Build not found.";
   `GET /api/builds/{A}/download.zip` → 404 and no storage read; B exporting its **own** build → 409
   `export_owner_only`, the fake GitHub sees no request; B's `BuildDetail.github_available` is false, A's is
   true (token set); B's own `download.zip` → 200.
5. **Internal:** with B's live bridge token on A's build id, every bridge endpoint (`questions` POST/GET,
   `assume`, `finished`, `heartbeat`, `state`, `events` POST/GET, `session`, `claude-status`, `transition`,
   `checkpoint`, `storage/grants`) → 401 `unauthenticated` and A's row is byte-identical afterwards; B's claim
   code on A's build → 403; B's token on B's build asking grants for `builds/<A>/repo.bundle` → 403
   "That storage key is outside this build."; a local blob URL granted for B's key with the path edited to
   A's key → 403 `forbidden` "This storage link is invalid or has expired."; `POST /internal/tick` and `GET /internal/demos/{A}` with B's session cookie (no Google
   token) → 401; `/internal/demos/{A}` with a valid demos token returns exactly the keys `{build_id, ref,
   kind, bundle}`.
6. **MCP (fake signer, B identity):** `get_build(A)` → isError "No such build." (same text as an unknown
   id); `list_builds(status="all")` and `mine=true` → no A ids (also when B's `sub` equals an A user's
   `sub`); `start_build` → a build with `tenant "acme"`, `created_by` = the `(acme, sub)` user;
   `event=auth` lines carry `tenant "acme"`.
7. **Settings / notify / status:** B admin `GET /api/tenant/claude` → B's own status even after A saved a
   login (`source` of B unchanged); B's `PUT` → the spy store's `put` is called with `"acme"` only; B's
   `DELETE` leaves A's token readable; a `limited` Claude state recorded for a third tenant `beta` that has
   its own login is never in B's `GET /api/claude/status` (written through today's tenant-keyed `limits`
   API; R2-D moves this case to the pool API and adds the shared-pool cases); an outbox row for A's build is
   addressed to A's creator in tenant `smalltech`, never to a B user.
8. **Demos stay public:** signed out (no cookie) and with B's cookie, `GET <demos>/apps/{A}/` → 200 with the
   fixture MVP's page; the response and `/internal/demos/{A}` contain neither `smalltech` nor A's title.
9. **Pages:** B `GET /b/{A}` → 200 static shell (no build data in the HTML); `/settings` as B admin → 200.

**Gate R2-C:** the R2 slice gate with `code0_r2p2_r2c_1_test`.

#### R2-D — the Claude login policy wired in: per-login slots, per-login status, owner fallback

**Owns / changes** (section-scoped, as Phase 5):
- `src/code0/claude/credentials.py` (rewritten: `PoolCredentialProvider`, `NoClaudeLogin`,
  `get_credential_provider`; `OwnerLoginProvider` kept for `cli.child_env`'s default; `TenantCredentialProvider`
  deleted);
- `src/code0/claude/limits.py` (only: `read_pool_status` / `apply_pool_signal` / `set_pool_ok` replace
  `read_status` / `apply_signal` / `set_ok`; the `limit` log line gains `pool`);
- `src/code0/builds/dispatcher.py` (per pool: `dispatch()`, `dispatch_pool()`, `dispatch_tenant()` wrapper,
  `_redispatch_parked` checks the pool's state, `reset_expired_limits` on `claude_pool_status`; `dispatch`
  log lines carry `pool`; docstring);
- `src/code0/builds/lifecycle.py` (only: `queue_positions(session, pool)`, `queue_position(session, build)`, `enqueue`'s
  position; `transition(…, to=queued)` sets `claude_pool = NULL`), `src/code0/builds/queue.py` (re-exports);
- `src/code0/builds/worker_ops.py` (claim env via `env_for_pool(build.claude_pool)` with the `NoClaudeLogin` →
  `auth` rule, writing a pre-R2 holder's pool at the claim; `claude_status` and the `paused` transition
  write the build's pool with the shared-pool clamp `SHARED_RESET_AHEAD = timedelta(hours=5)`, which the
  `paused` transition also applies to a fallback build's own `paused_until`; docstring);
- `src/code0/builds/routes.py` (only: `list_builds` positions by the user's pool; `/api/claude/status`);
- `src/code0/builds/tick.py` (docstring only: "serialises per pool");
- `src/code0/intake/service.py` (only: `claude_env_for` / `require_claude_login` replaced by the policy +
  `env_for_pool`; the limited check and `apply_pool_signal` use the decision's pool);
- `src/code0/intake/routes.py` (only: `POST /api/builds` calls `policy.require_login(user.tenant, "build")`);
- `src/code0/builds/iterate.py`, `src/code0/builds/retry.py` (only: `require_login(…, "iterate" | "retry")`);
- `src/code0/zer0/tools.py` (only: `start_build` calls `require_login(who.tenant, "mcp")` where it called
  `require_claude_login`; the 409 decision log becomes `refused_<detail.reason>`);
- `src/code0/tenants/service.py` (only: `require_claude_login` and `login_source` deleted; `check_login` via
  `require_login(t, "check")` + `env_for_pool(decision.pool)`);
- tests rewritten where their premise was per-tenant slots, the home-tenant-only fallback or tenant-keyed
  `claude_status` (each named in the report with its replacement) — R2-D rewrote all of these:
  `tests/unit/tenants/test_provider.py`, `tests/integration/tenants/test_build_gate.py`,
  `tests/integration/iterate/test_login_gates.py`, `tests/unit/builds/test_queue.py`,
  `tests/integration/builds/test_tick.py`, `tests/integration/builds/test_pause_exit.py`,
  `tests/integration/builds/test_worker_api.py`, `tests/integration/builds/test_serving_revision_only.py` (its
  "second tenant so it doesn't hold the first tenant's slot" seed gets its own login, i.e. its own pool),
  `tests/integration/zer0/test_mcp_tools.py`, `tests/integration/intake/test_intake_rounds.py`,
  `tests/integration/tenancy/test_cross_tenant_settings_notify.py` (only: the `claude/status` case, onto the
  pool API); new
  `tests/integration/builds/test_login_pools.py`, `tests/unit/claude/test_pool_credentials.py`,
  `tests/unit/builds/test_queue_pools.py`.

**Required tests R2-D** (`CODE0_CREDENTIALS_STORE=db`; `CLAUDE_CODE_OAUTH_TOKEN=owner-token-…` in the test
settings; stub runner; tenants `smalltech` (owner), `acme` (fallback), `beta` (own saved login)):
1. **Pools and FIFO:** queued at t0…t3: `smalltech#1`, `acme#1`, `beta#1`, `acme#2` → one `dispatch()`
   starts `smalltech#1` (`claude_pool 'owner'`) and `beta#1` (`'tenant:beta'`); `acme#1`/`acme#2` stay
   queued with positions 1 and 2 (also in `GET /api/builds` as acme and in MCP `get_build`); after
   `smalltech#1` succeeds, the next dispatch starts `acme#1` on `owner`. A second own-login tenant `gamma`
   runs at the same time as `beta` and the owner pool.
2. **Per-pool limit state:** owner pool `limited` (resets in 2 h) → neither `smalltech` nor `acme` dispatch;
   `beta` does. `/api/claude/status`: `acme` → `limited`, `login "owner"`, `shared true`; `smalltech` →
   `limited`, `shared false`; `beta` → `ok`, `login "tenant"`. After `resets_at` the watchdog resets the row
   and the owner pool dispatches. The reverse: `tenant:beta` limited → `acme` and `smalltech` read `ok` and
   dispatch; `beta` does not. (R2-C's `claude/status` isolation case is moved onto this pool API.)
3. **Shared-pool clamp:** `acme`'s running build reports `claude-status limited` with `resets_at = now + 3
   days` → `claude_pool_status('owner').resets_at ≤ now + 5 h + 1 s` and a `limit_clamped_shared` line; its
   `paused` transition with `paused_until = now + 3 days` clamps the build's own `paused_until` to pause start
   + 5 h (one `paused_until_clamped_shared` line, no token in it), and after 5 h the parked build
   re-dispatches and holds the slot ahead of a queued `smalltech` build; the same reports from `smalltech`'s
   build keep 3 days on the pool row; from `beta`'s build they write only `tenant:beta`. A `limited` report
   without a time from `acme`'s build → the pool row resets in 5 h; a `near_limit` report without a time →
   `resets_at` stays None.
4. **Claim env:** `acme`'s build claim → `claude_env == {"CLAUDE_CODE_OAUTH_TOKEN": "owner-token-…"}`;
   `beta`'s → beta's saved token; after `smalltech` saves its own login, both `smalltech`'s and `acme`'s
   claims carry **that** token (the owner login); `beta`'s login removed between dispatch and claim → the
   build is `failed` `auth` with "This team's saved Claude login is missing — a code0 admin can save it again
   in Settings; then retry the build.", claim 403, no CLI call.
5. **A build keeps its pool:** `acme`'s build parks on `owner`; `acme` then saves its own login; after
   `paused_until` the parked build re-dispatches on `owner` (claim env = owner login) while `acme`'s newly
   queued build dispatches on `tenant:acme` at the same time.
6. **Pre-R2 holder:** a `running` `smalltech` build with `claude_pool NULL` holds the owner slot (`acme#1`
   stays queued); a NULL-pool holder's claim writes its pool (`owner` for `acme`), and its later `limited`
   report goes to that pool row.
7. **`claude_pool` lifecycle:** an interruption requeue and a hint & retry set it NULL; the next dispatch
   sets it again; terminal builds keep it.
8. **Intake on the policy:** an `acme` intake round runs with the owner env (the existing claude-env probe
   records `CLAUDE_CODE_OAUTH_TOKEN = owner-token-…`); owner pool limited → the round's card shows the limit
   sentence and no CLI call; a limit hit inside `acme`'s round marks the **owner** pool limited.
9. **Fallback allowed, policy refusals honoured:** `acme` (no own login): `POST /api/builds` → 201, `POST
   …/iterate` → 201, `POST …/retry` → 202, MCP `start_build` → started. With a test policy refusing shared
   decisions ("Quota used"): each → 409 `claude_login_refused` "Quota used" before any row/CLI call; MCP →
   isError "Quota used", the `jti` consumed (a replay → "already used").
10. **No owner login (production-shaped settings, no token, no owner flag):** `POST /api/builds` → 409
    `no_claude_login` for `smalltech` and `acme`; `beta` (own login) → 201. (The test keeps the `db` store:
    production with the `env` store and no token gives every tenant `none` — saved logins are ignored with
    `env` — so a production-shaped test that expects an allowed decision needs `CLAUDE_CODE_OAUTH_TOKEN`, or
    the `db` store plus the owner flag / an own login.)
11. **Test login:** `acme` → 409 `CHECK_SHARED`, no CLI call; `beta` → one CLI call with beta's token;
    `smalltech` → the owner env.
12. **Concurrency:** two threads running `dispatch_pool("owner")` with two queued owner-pool builds →
    exactly one `running`; `dispatch()` from `/internal/builds/{id}/finished` and from `/internal/tick` counts
    starts across pools.

**Gate R2-D:** the R2 slice gate with `code0_r2p2_r2d_1_test`.

#### R2-E — Settings for any team + tenant secrets + the infra PR

**Owns / changes:**
- `src/code0/tenants/store.py` (only: `SecretManagerStore.put` creates the secret on `NotFound` — labels,
  `AlreadyExists` (REST: a `Conflict` whose `error.status` is ALREADY_EXISTS; `Aborted` is not),
  `PermissionDenied` / `Forbidden` on the create **or on the first add** → `missing_secret` with the new
  sentence; docstring: "code0 creates the tenant's secret on first save");
- `src/code0/tenants/service.py` (only: `status` adds `shared` and `default_for_others`, computes `source`
  as spec/api.md says; `delete_token` / `save_token` unchanged in effect for any tenant);
- `src/code0/tenants/routes.py` (docstring only);
- `tests/fixtures/fake_secretmanager.py` (`POST /v1/projects/<p>/secrets?secretId=<id>` → creates the secret
  (409 `ALREADY_EXISTS` when present), records `create_requests` (secret id, labels, replication); knobs
  `deny_create = True` → 403 `PERMISSION_DENIED` on create, `deny_all_for_unknown = True` → 403 on
  `addVersion` to a missing secret, as the real API answers without `secrets.create`);
- tests: `tests/unit/tenants/test_secretmanager_store.py` (the "must already exist" cases rewritten),
  `tests/integration/tenants/test_settings_api.py` (status-shape cases), new
  `tests/integration/tenants/test_settings_any_tenant.py`;
- **external:** a pull request on `smallTechOrg/infra` from a new branch `code0-tenant-secrets-<YYYYMMDD-HHMM>`
  based on `origin/main` (after PR #94; if #94 were still open, based on its branch and saying so), adding
  exactly the HCL in spec/architecture.md → "Infra change (R2-E)" to
  `gcp/ai-agent-boilerplate0/product_code0.tf` plus the one header sentence; **never merged by the build**.

**Required tests R2-E:**
1. `SecretManagerStore` against the fake: `put("acme", t)` with no secret → one create request (`secretId
   code0-claude-token-acme`, labels `{product: code0, env: local, code0_tenant: acme}`, automatic
   replication), then one version; `get("acme") == t`; a second `put` → no create, a new version, the older
   one disabled. Create answering `ALREADY_EXISTS` → the version is still added. `deny_create` → `CredentialStoreError
   ("missing_secret")` with "code0 can't create this team's secret yet — ask the code0 operator to allow it."
   and `PUT /api/tenant/claude` → 409 `detail.reason "missing_secret"`, `tenant_settings.claude_token_set`
   stays false. `deny_all_for_unknown` (403 on the first add) → the same `missing_secret`. A create raising
   `Aborted` is not swallowed as ALREADY_EXISTS. An existing `code0-claude-token-smalltech` → no create
   request.
2. Settings API, `acme` admin (no row): `GET` → `source "owner"`, `shared true`, `default_for_others false`;
   `PUT` → `source "tenant"`, `shared false`, and `policy.decide("acme", "build").pool == "tenant:acme"`;
   `DELETE` → back to `owner` / `shared true`. `smalltech` admin: `GET` → `default_for_others true`, `shared
   false`; after its `PUT` → `source "tenant"`, still `default_for_others true`; `acme`'s next claim env =
   smalltech's saved token.
3. `acme` viewer/editor → 403 on all four routes; `check` as `acme` without its own login → 409
   `CHECK_SHARED` (R2-D's rule, through the route).
4. `secret_id(t) == "code0-claude-token-" + t` for every slug in R2-A's valid list.

**Infra gate R2-E** (from `/Users/sai/workspace/code/infra/gcp/ai-agent-boilerplate0`, on the new branch):
1. `tofu fmt -check` → exit 0.
2. `tofu init -backend=false -input=false && tofu validate` → "Success! The configuration is valid."
3. If credentials work: `export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token) && tofu init
   -input=false -reconfigure && tofu plan -lock=false -input=false -no-color > /tmp/code0_r2e_plan.txt` → its
   `Plan:` line is `4 to add, 0 to change, 0 to destroy` and the only addresses are
   `google_project_iam_custom_role.code0_tenant_token_creator`,
   `google_project_iam_member.code0_run_tenant_token_creator`,
   `google_project_iam_custom_role.code0_tenant_tokens` and `google_project_iam_member.code0_run_tenant_tokens`.
   Read-only (`-lock=false`, no apply); otherwise the PR's CI plan comment must meet the same check before the
   root merges.
4. The PR body: what it grants and why (R2), why two roles (create is checked on the parent project; the
   documentation citations in spec/architecture.md → "Infra change (R2-E)"), the plan line, and "merge
   before a non-owner team saves its own Claude login; harmless before". The orchestrator commits, pushes
   and opens it; its URL goes into the R2 gate report. **Built:** PR #96 (open, not merged; CI plan "4 to
   add, 0 to change, 0 to destroy").

**Gate R2-E:** the R2 slice gate with `code0_r2p2_r2e_1_test` + the infra gate.

#### R2-F — UI, e2e, and the out-of-scope line

**Owns / changes:**
- `src/code0/web/static/app.js` (only: `renderHeader` adds the team chip; `refreshClaude` adds the shared
  sentence from `state.me.claude_login`), `src/code0/web/static/home.js` + `index.html` (only: the Claude
  account card's first sentence `claude-account-text`), `src/code0/web/static/settings.html` +
  `settings.js` (notes, source texts, Test-login rule, Remove confirm — spec/ui.md → Screen 4 "Round 2 R2"),
  `src/code0/web/static/app.css` (only: `.tenant-chip`, its ≤ 600 px cap, the ≤ 600 px top-bar compaction);
- `tests/e2e/test_ui_fake.py` (new tests below), `tests/e2e/e2e_support.py` (only: `Api(…, tenant=None)` posts
  the dev form's `tenant`; `api_factory` passes it through; `stop_server` also reaps workers / fake CLIs
  found by `CODE0_DATA_DIR=<data dir>` in their environment; servers running the fake CLI get
  `CODE0_WORKER_API_RETRY_BUDGET_S=20` so an orphaned worker gives up fast), `tests/e2e/test_real_build.py` (only: the
  `CODE0_E2E_TENANT` mode below);
- `spec/roadmap.md` (only: "Out of Scope" — delete the line "Signing in people from more than one Zer0
  tenant per deployment …", and change "Running more than one build at a time per tenant." to "Running more
  than one build at a time per Claude login (a team with its own login has its own slot; all teams on the
  shared owner login share one)."), `README.md` (only: the Run section — the dev box's Team field and
  "every team without its own Claude login builds on the owner login").

**`test_real_build.py` — the second-tenant mode (used by the R2 gate):** with `CODE0_E2E_TENANT=<slug>`
(local mode only; ignored with `CODE0_E2E_BASE_URL`; a value that is not a valid slug or equals
`smalltech` fails the test at setup) the test (a) starts its server with `CODE0_CREDENTIALS_STORE=db` and
`CODE0_ZER0_TENANT=smalltech` added to its env overrides (so the policy path runs whatever `.env` says, and
**no** login is saved for the slug — the build runs on the owner login: `CLAUDE_CODE_OAUTH_TOKEN` from `.env`
if set, else the developer's logged-in CLI); (b) signs in through the dev form with `tenant=<slug>` (editor) and
asserts `/api/me` → `tenant == <slug>`, `owner_tenant false`, `claude_login == {"source": "owner", "shared":
true}`; (c) runs the existing journey (idea → let code0 decide → `succeeded`) with every existing assertion;
(d) then, with a **fresh `httpx.Client` with no cookies**, `GET <demo_url>` (absolute, demos port) → 200 and
the round-trip through `demo_url` passes as in Phase 5; (e) signs in a second dev user in `smalltech`
(viewer) and asserts `GET /api/builds/<id>` → 404 and the id is absent from its `GET /api/builds`; (f) asserts
the server log's `dispatch` line for the build has `pool "owner"` and `tenant <slug>`.

**Required tests R2-F** (Playwright, fake CLI, on `test_ui_fake.py`'s Phase 4 live server (`PORT_P4`: `db`
store, fake GitHub) so tokens can be saved; dev login with the Team field):
1. `acme` admin at 1280×900: `tenant-name` visible with text "acme", `title` "Your team in Zer0"; at 375×800:
   visible, `document.documentElement.scrollWidth <= window.innerWidth`; a `smalltech` admin sees
   "smalltech".
2. `acme` editor: opening the Claude pill shows `claude-status-shared` with the exact sentence;
   `smalltech` editor: no `claude-status-shared`.
3. Home Claude account card: `acme` → "Builds run on smallTech's shared Claude login and take turns with
   other teams."; `smalltech` → "Builds run on smallTech's Claude login — the default for teams without
   their own.".
4. Settings as `acme` admin: `claude-shared-note` visible with the exact copy; `claude-login-source`
   "smallTech's shared Claude login"; `claude-token-test` disabled and `claude-token-check` "Test login checks
   your team's own login."; saving a 40-char token → `claude-shared-note` hidden, source starts "This team's
   own Claude login"; Remove (confirm accepted) → the note is back. Settings as `smalltech` admin:
   `claude-default-note` visible, no `claude-shared-note`.
5. Isolation in the UI: a `smalltech` editor starts a build ("Just build it", fake CLI); an `acme` editor's
   home list does not contain it, and `page.goto("/b/<that id>")` shows `build-not-found`; the `smalltech`
   editor sees it.
6. Screenshots `r2-header-acme-375.png`, `r2-header-acme-1280.png`, `r2-settings-acme-1280.png` into
   `$CODE0_SHOTS_DIR` when set.
7. Long slug at 375×800 (parametrised `smalltech` and `longslug99`): the chip is visible with the full slug
   as its text, `title` "Your team in Zer0", `aria-label` "Team: <slug>"; `scrollWidth <= innerWidth` and
   the top bar stays one row; `/settings` also has no horizontal scroll.
8. Export owner-only in the UI: an `acme` editor's finished build shows `export-unavailable` "GitHub export
   isn't set up for this team yet." and no `export-github` button.

**Gate R2-F:** the R2 slice gate with `code0_r2p2_r2f_1_test`, the Playwright command run with
`CODE0_SHOTS_DIR=/Users/sai/workspace/code/.code0-reviews/round2-p2-shots` → green and the three screenshots
exist; `grep -n "more than one Zer0 tenant per deployment" spec/roadmap.md` → no output.

#### R2 gate (all must pass, in order)
1. **Migration round-trip** on a scratch DB: `createdb code0_r2p2_r2g_1_mig && export CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p2_r2g_1_mig?host=/tmp' && uv run alembic upgrade head && uv run alembic current | grep -q '0006_multi_tenant (head)' && uv run alembic downgrade -1 && uv run alembic upgrade head && unset CODE0_DATABASE_URL`.
2. **Full pytest:** `createdb code0_r2p2_r2g_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p2_r2g_1_test?host=/tmp' uv run pytest -q` → 0 failed, 7 skipped, passed ≥ 2598 + every test R2 added (the isolation suite `tests/integration/tenancy/` included).
3. **Playwright:** `CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p2_r2g_1_test?host=/tmp' CODE0_SHOTS_DIR=/Users/sai/workspace/code/.code0-reviews/round2-p2-shots uv run pytest tests/e2e/test_ui_fake.py tests/e2e/test_landing.py -q` → green, ≥ 24 + R2's Playwright tests.
4. **Deploy script (unchanged by R2):** `shellcheck deploy/*.sh && bash deploy/deploy.sh > /tmp/code0_r2p2_r2g_plan.txt` → exit 0 and the plan is still exactly spec/architecture.md → "R1 deploy plan" (`git diff c0e112e -- deploy/` is empty).
5. **ONE real-CLI e2e — a second tenant on the owner login:** `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 CODE0_E2E_TENANT=acme uv run pytest tests/e2e/test_real_build.py -q -s` → passes: the dev-login `acme` editor's build runs to `succeeded` on the owner login (`claude_login.shared == true`, `dispatch` log `pool "owner"`), its demo opens from a cookie-less client, and a `smalltech` session gets 404 on it.
6. **Whole-tree drift audit** (qa-auditor) → CLEAN: R1 gate step 6's list, plus: no spec, doc or code comment says code0 serves one tenant, that "one build at a time" is per tenant, or that the home tenant is the only one with an owner fallback (history notes marked "until R2" / "before R2" excepted); spec/architecture.md "Multi-tenant (Round 2 R2)" = the code (`tenancy.py`, `claude/policy.py`, `auth/scope.py`, `PoolCredentialProvider`, `claude_pool_status`, the shared clamp); spec/api.md's R2 response fields = the routes; spec/ui.md's R2 copy and test ids = the static files; the infra PR's HCL = spec/architecture.md "Infra change (R2-E)" (PR #96, two roles); the out-of-scope line is gone; README describes the dev Team field and the owner-login fallback.
7. **Infra PR open** on `smallTechOrg/infra` (branch `code0-tenant-secrets-<YYYYMMDD-HHMM>`) with `tofu fmt -check` and `tofu validate` green and the plan (or CI's plan comment) meeting R2-E step 3; its URL in the gate report.
8. Working tree clean; committed by the orchestrator (`round2-r2: multi-tenant — any Zer0 tenant, per-login slots, Claude login policy`).

**PENDING items (R2, for the root)**
- **PENDING-HUMAN (Zer0 operator), before opening the door:** check the Zer0 OIDC client `code0` in Zer0's
  client registry (`/admin/clients`): its **tenant scope must be empty** — Zer0's authorize endpoint filters a
  person's memberships by the client's tenant (`OidcProviderController`: `client.tenant() == null ||
  client.tenant().equals(m.tenant())`), so a `smalltech`-scoped client would keep refusing everyone else. The
  Zer0 notify contract (spec/api.md → "Zer0 notify", still PENDING on Zer0's side) also says the
  notification's `tenant` "must be in the client's tenant scope".
- **PENDING-HUMAN (each other tenant's Zer0 owners/admins):** grant code0 roles (`viewer` / `editor` /
  `admin`) to their members at `/admin/t/<tenant>`; without a role Zer0 itself shows "You don't have access
  to code0 in <tenant>".
- **PENDING-HUMAN (root):** read infra PR #96's plan (`4 to add, 0 to change, 0 to destroy`: the two custom
  roles and their two bindings), merge it (CI applies). It **must be merged before the first non-owner team
  saves its own Claude login**; until then such a save answers 409 `missing_secret` and the team keeps
  building on the shared login. (The R1 infra PRs #94/#95 are merged — history.)
- **PENDING-DEPLOY (root), in order:** (1) infra PR #96 merged (above; independent of the image); (2)
  `deploy/deploy.sh --apply` from the R2 commit — `image` → `migrate` (`0006_multi_tenant`, expand-only: the
  R1 revision keeps serving on it) → `job` → `demos` → `service` → `verify`; no env change; (3) smallTech
  regression on `https://code0.smalltech.in` (a smallTech member signs in, `/api/me` → `owner_tenant: true`, a
  build runs); (4) the two Zer0 items above; (5) the deployed second-tenant e2e: a member of a real second
  Zer0 tenant (e.g. a test tenant created by the Zer0 operator) with code0 `editor` signs in on
  `code0.smalltech.in`, copies the `code0_session` cookie, and runs `CODE0_REAL_E2E=1
  CODE0_E2E_BASE_URL=https://code0.smalltech.in CODE0_E2E_SESSION_COOKIE='<cookie>' uv run pytest
  tests/e2e/test_real_build.py -q -s` → `succeeded` and a `demo_url` on `code0-demos-….run.app`; then, signed
  in as smallTech, `GET /api/builds/<that id>` → 404.
- **PENDING-HUMAN (owner):** accept the new standing risk in spec/architecture.md → "Security after R2": every
  build on the shared owner login can read the owner's Claude token (inherent to the CLI); the cross-tenant
  effects are bounded (5 h shared-limit and shared-pause clamp, one slot, the active-time cap). Rotating the owner token is the
  response if a team is ever untrusted.
- **Follow-up (not R2):** a contract migration dropping `claude_status`, in the release after every running
  image writes `claude_pool_status` (spec/data.md → `0006_multi_tenant`).
- Carried from R1/Phase 5: unchanged (owner accepts "What a demo can reach"; GCS retention; uptime check
  after the certificate). Apply `0006_multi_tenant` to the local dev DB `code0` (`uv run alembic upgrade
  head`) — human step.

**How the user tests R2:** locally, `uv run alembic upgrade head` then `uv run python -m code0`, open
http://localhost:8001/ signed out → the dev box has a **Team** field. Sign in as `ana@x.test`, team empty →
the header chip says "smalltech"; start a build. In a private window sign in as `bob@x.test`, team `acme` →
the chip says "acme", the Claude pill's popover and Settings say "smallTech's shared Claude login", Ana's
build is not in the list and its `/b/<id>` page says "Build not found"; start a build → it waits "Queued #1"
until Ana's build ends (one shared slot), then runs on the owner login; its demo link opens in a third,
signed-out window. As the `acme` admin, save a Claude token in Settings → the shared note disappears and the
next `acme` build runs at the same time as a smallTech build. After the root's deploy and the Zer0 steps: a
member of another Zer0 tenant signs in at `https://code0.smalltech.in` (Zer0 shows its team chooser if they
have several) and sees only their team.

### R3 — GitHub via Zer0 (SMA-250)

**Goal:** code0 reaches GitHub only with tokens borrowed from Zer0 (zer0 `spec/identity.md` C.1/C.5 token
exchange, `audience=github`): (1) a new MVP build exports into the **tenant's** GitHub org; (2) an editor
picks one of the tenant's repositories, describes a change, approves code0's plan, and gets a pull request
(draft until the repo's own tests pass) — never a push to the default branch, never a merge, never a cloud
resource for the tenant's repo, no `/apps` demo.

Capabilities touched (≥ 3): **`repo-change`** (new: spec/capabilities/repo-change.md), **`export`** (every
team, into its own org, borrowed token), **`sign-in`** (the Zer0 delegation is obtained at sign-in),
**`autonomous-build`** (a second build kind on the same queue/worker; two non-slot statuses),
`notifications` (plan-ready and PR-opened texts), `tenant-settings` (read-only GitHub section). Contracts:
spec/architecture.md → **"GitHub via Zer0 (Round 2 R3)"** (the Zer0 contract quoted, delegations, borrowing,
export, the repo-change data flow, clone, publish, PR body, watcher, screenshots, isolation, security, deploy
plan, limitations) and the Interfaces block "Round 2 R3"; spec/data.md → `0007_repo_changes`, `builds.kind`,
`repo_changes`, `zer0_delegations`, the R3 lifecycle edges; spec/api.md → "Round 2 R3 — GitHub via Zer0 and repo
changes", "Zer0 token exchange", "GitHub REST + git (Round 2 R3 additions)"; spec/agent.md §4.11 (plan and
change sessions, prompts, test detection, screenshots), §8, §10, §12; spec/ui.md → the "Round 2 R3" blocks of
Screens 2, 3 and 4.

**The Zer0 contract** (quoted with sources in spec/architecture.md → "The Zer0 contract"): token endpoint
`POST {issuer}/oauth2/token`, RFC 8693 token exchange, `client_secret_basic` as code0's OIDC client; a
person's ID token → a 12 h delegation at sign-in; delegation → GitHub installation token with
`requested_token_type=urn:ietf:params:oauth:token-type:access_token`, `audience=github`, `scope=github:*`;
response `{access_token, issued_token_type, token_type: "Bearer", expires_in ≤ 3600, scope, github_account}`;
Zer0 checks membership, ≥ viewer on code0 (editor for write scopes), the enabled agent link `code0 → github`
with the scopes, and the tenant's GitHub connection on every call.

**Decisions** (the two recorded before this pass are kept and made concrete):
- > **Assumed:** a Zer0 GitHub connection is **required in production**; without it the UI shows "Connect
  GitHub for your team in Zer0 first." `CODE0_GITHUB_TOKEN` is read only with `CODE0_GITHUB_SOURCE=pat`,
  which refuses to start outside `CODE0_ENV=local`; the production `code0-github-token` mount is retired by an
  infra follow-up once R3's export is verified.
- > **Assumed:** the **service** does all GitHub I/O with the borrowed token; the worker never holds one (B3
  intact). The worker gets the repo as `base.bundle` through a storage grant and hands its work back as
  `repo.bundle` (its normal checkpoint); the service checks that bundle and pushes **only**
  `refs/heads/code0/<id>` (chosen over a service-side git proxy: no new streaming endpoint, and the whole result
  is inspected before a byte reaches GitHub).
- > **Assumed:** Zer0 lends only *for a person*, so code0 exchanges each person's ID token for a **delegation at
  sign-in** and keeps it encrypted (Fernet, key = HKDF of `CODE0_SESSION_SECRET` — no new secret) in
  `zer0_delegations`; background GitHub work (publishing, the CI watcher) acts as the change's approver while
  that delegation lives (12 h = the code0 session length); afterwards an editor's "Try again" continues with
  their own. Logging out of code0 keeps the delegation. A failed exchange never blocks sign-in.
- > **Assumed:** the zer0 PR adds **two** scopes — `github:code.write` (read set + `contents: write`,
  `pull_requests: write`, `deployments: read`) and `github:repo.create` (read set + `administration: write`) —
  instead of one, so `administration: write` (which can delete repos) rides only on a first export's repo
  creation and a team can allow repo changes without repo creation. No `actions`/`workflows` permission:
  check runs + commit statuses (in `github:read`) report CI, and code0 never pushes workflow-file changes.
- > **Assumed:** the zer0 PR also lets any **registered OIDC client** be the source of an agent link to a
  **connection** target (`github`, `google`): today the Agent links page offers only "OIDC clients that are
  also MCP agents", and code0 becomes an MCP agent of Zer0 only in R4. code0 is **not** added to zer0's
  `agents.json` in R3 (that is R4-A's registration, with its MCP URL and bearer).
- > **Assumed:** a repo change is a `builds` row with `kind = 'repo_change'` (queue, slots, claim, worker,
  checkpoints, limits, cancel, timeline, notifications all reused) plus one `repo_changes` row; two new
  statuses `awaiting_approval` and `publishing` hold no slot. The **plan card is the `repo_changes` record**,
  not a question card: a question card defaults when its deadline passes, and a plan must never be approved by
  a timeout (an unapproved plan is cancelled after `CODE0_INTAKE_IDLE_DAYS`).
- > **Assumed:** repo-change sessions do **not** use the zero-shot harness (its `spec/`, `HANDOFF.md` and phase
  commits don't belong in a tenant's PR); `repo_plan.md` / `repo_change.md` carry a self-contained
  careful-engineer doctrine (spec/agent.md §4.11).
- > **Assumed:** the **worker** runs the repo's tests (fixed detection rules for any stack, or the approved
  plan's command), with ≤ 2 fix rounds; the PR opens **ready for review iff those tests passed**, else as a
  draft, decided at opening and never flipped later by code0.
- > **Assumed:** screenshots and the plan's mock are rendered by headless Chromium in the worker (Playwright
  moves to the main dependencies; Chromium baked into the image) and served at public, unguessable
  `/shots/<id>/<key>/<name>` URLs on the service so GitHub can show them (like demos).
- > **Assumed:** `POST /api/changes` clones **inside the request** (≤ 150 s): on Cloud Run a background thread
  gets no CPU outside requests. Publishing runs inside the worker's `/finished` call, the per-minute tick and
  "Try again" — all requests.
- > **Assumed:** limits — ≤ 5 unfinished repo changes per team, repos ≤ `CODE0_REPO_MAX_MB` (500), ≤ 3 plan
  revisions, ≤ 2 test-fix rounds, plan session ≤ 30 min, test run ≤ 30 min, CI/preview watch 30 min, ≤ 5
  screenshot pages, ≤ 500 commits and no file over 50 MB in a pushed branch.
- > **Assumed:** hint & retry, iterate, export and download answer 409 for repo changes (a new change is the
  retry); MCP read tools keep listing `mvp` builds only until R4.
- > **Assumed:** the R3 gate's real e2e runs against the **fakes** (fixture repo served by `fake_github.py`,
  `fake_zer0_exchange.py`) — the root's instruction, replacing the outline's "real e2e against a smallTechOrg
  sandbox repository", which becomes the PENDING deployed smoke.
- > **Assumed:** a dev-login user (local only) borrows with the subject `dev:<tenant>:<sub>`, which the fake
  exchange accepts and the real Zer0 refuses.
- > **Assumed:** no `deploy/deploy.sh`, env, secret or IAM change; the image changes (Chromium).

**Build order (strictly sequential):** R3-A → R3-B → R3-C → R3-D → R3-E → R3-F → R3-G → R3-H → R3 gate. R3-A
is first so the zer0 PR's CI runs while code0 is built; no code0 slice depends on it being merged (fakes).

**File ownership** is section-scoped as in R1/R2: "(only: …)" names the part of a shared file a slice
changes. A slice that adds `/api/` or `/internal/` routes also adds their entries to `CROSS_TENANT_MATRIX` in
`tests/integration/tenancy/conftest.py` (only: those entries) and their cross-tenant cases, so the route
inventory stays complete after every slice.

**Every R3 code slice gate** (R2's rules with phase 3; written with `n = 1`; `<slice>` = `r3b` … `r3h`):

```sh
createdb code0_r2p3_<slice>_1_test
CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p3_<slice>_1_test?host=/tmp' uv run pytest -q
CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p3_<slice>_1_test?host=/tmp' uv run pytest tests/e2e/test_ui_fake.py tests/e2e/test_landing.py -q
```
→ 0 failed, **7 skipped (8 from R3-H on — its real e2e file skips without the flags)**, passed ≥ **2799** (the
e37f7b7 baseline) + every test added by earlier R3 slices + the slice's new tests; the Playwright run ≥ **31** +
the Playwright tests R3 slices added. A deleted or rewritten test is named in the slice report with its
replacement. A slice that adds a migration also proves it on `code0_r2p3_<slice>_1_mig`. No slice touches the
dev DB `code0`, port 8001, real GitHub or a real tenant repo.

| Slice | Owns / changes | Depends on | Gate |
|---|---|---|---|
| **R3-A** | zer0 PR (below) — no code0 file | R2 (verified) | zer0 gate below |
| **R3-B** | foundations: migration `0007`, models, statuses + edges, config, `repo/schema.py`, stubs, kind guards, claim fields | R2 | slice gate `code0_r2p3_r3b_1_test` + migration round-trip `code0_r2p3_r3b_1_mig` + required tests R3-B |
| **R3-C** | GitHub access: Zer0 exchange, delegations at sign-in, `GitHubAccess`, client additions, `/api/github/*`, the fakes and the fixture repo | R3-B | slice gate `code0_r2p3_r3c_1_test` + required tests R3-C |
| **R3-D** | export through the borrowed token into the team's org | R3-C | slice gate `code0_r2p3_r3d_1_test` + required tests R3-D |
| **R3-E** | repo change start (clone), plan session, plan card API (approve / revise), mock rendering, test detection | R3-D (R3-C's access + fakes) | slice gate `code0_r2p3_r3e_1_test` + required tests R3-E |
| **R3-F** | change session, the repo's tests + fix rounds, screenshots, the result | R3-E | slice gate `code0_r2p3_r3f_1_test` + required tests R3-F |
| **R3-G** | publish (push + PR), PR body, CI/preview watcher, public screenshots, notifications, isolation suite | R3-F | slice gate `code0_r2p3_r3g_1_test` + required tests R3-G |
| **R3-H** | UI, Playwright, Dockerfile (Chromium), README / deploy README, the real e2e file | R3-G | slice gate `code0_r2p3_r3h_1_test` (incl. the new Playwright tests) + required tests R3-H |
| **R3 gate** | `README.md`, `NOTES.md` (fixes only through the owning slice's row) | all | "R3 gate" below |

#### R3-A — the zer0 PR (code-write scopes + connection link sources)

**Where:** `/Users/sai/workspace/code/zer0-wt-code0` (a worktree of zer0 `main`), new branch
`code0-github-code-write-20261221-1025` from `origin/main`. Java 25 / Spring Boot / Maven wrapper; zer0's
conventions (plain sentences in pages, `Html.e` escaping, CSRF on every POST, one audit line per change).

**Changes (and nothing else):**
- `src/main/java/com/zer0/connections/GitHubLending.java`: `CODE_WRITE = "github:code.write"`, `REPO_CREATE =
  "github:repo.create"`; `SCOPES = List.of(READ, WRITE, CODE_WRITE, REPO_CREATE)` (this order is the order the
  agent-links page shows and stores); `permissions(scopes)`: any scope → the read set (`metadata`, `contents`,
  `issues`, `pull_requests`, `checks`, `statuses` = `read`); `WRITE` → `issues`, `pull_requests` = `write`;
  `CODE_WRITE` → `contents` = `write`, `pull_requests` = `write`, `deployments` = `read`; `REPO_CREATE` →
  `administration` = `write`; `needsEditor(scope)` true for `WRITE`, `CODE_WRITE`, `REPO_CREATE`. Javadoc says
  which permission each scope adds and that the App must hold them (smallTechOrg accepted them).
- `src/main/java/com/zer0/web/AgentLinksPageController.java`: a source may be any registered OIDC client when
  the target is a **connection** (`GitHubLending.TARGET` or `GoogleLending.TARGET`); agent → agent links keep
  "OIDC client ∧ MCP agent" for both ends. Concretely: `linkSources()` = `linkableAgents()` ∪ (when `targets()`
  contains a connection) every `clients.all()` client id, sorted; the Add-link form's source select uses
  `linkSources()`; the form is shown when there is ≥ 1 source and ≥ 1 target; POST `add` accepts a
  non-MCP source only for a connection target (else `unknown-agent`, as today). The `unknown-agent` message
  becomes "The source must be a registered OIDC client, and links between two agents need both to be MCP agents
  too." The "Links need two agents…" note names both rules.
- `src/main/java/com/zer0/web/ConnectionsPageController.java` (only: the note under GitHub): "…enable an agent
  link to github on Agent links with github:read (code, issues, pull requests), and only if wanted
  github:write (comments and issues), github:code.write (push branches and open pull requests) or
  github:repo.create (create repositories). Write scopes work only for people with the editor role on that
  agent. Each token lasts at most an hour."
- `spec/identity.md` (only: C.5 — the four scopes and their permission sets, "`github:write`,
  `github:code.write` and `github:repo.create` come from a person with the editor role on the caller"; Agent
  links page — the connection-target source rule; Settings — no change).
- `README.md` (only: "Agent links (v1.1)" gains the paragraph "Borrowing GitHub (code0)": connect GitHub on
  Connections, add `code0 → github`, tick `github:read github:code.write github:repo.create`, enable; code0
  needs no MCP registration for this).
- Tests: new `src/test/java/com/zer0/connections/GitHubLendingTest.java`; `src/test/java/com/zer0/connections/
  GitHubConnectionTest.java` (only: the `@SpringBootTest` properties add a `code0` OIDC client —
  `zer0.identity.oidc-clients=tools0=…;code0=https://code0.example/auth/zer0/callback` and
  `ZER0_OIDC_SECRET_CODE0=<≥ 32 chars>` — plus the new tests below; `code0` is **not** in `zer0.mcp.servers`).

**Required tests R3-A:**
1. `GitHubLendingTest` (pure): `permissions(["github:code.write"])` = exactly `{metadata: read, contents:
   write, issues: read, pull_requests: write, checks: read, statuses: read, deployments: read}`;
   `permissions(["github:repo.create"])` = the read set + `administration: write`; all four scopes together →
   `contents: write`, `issues: write`, `pull_requests: write`, `administration: write`, `deployments: read`,
   the rest read; `permissions(["github:read"])` unchanged (no write, no `deployments`, no
   `administration`); `needsEditor` true for write / code.write / repo.create, false for read; `SCOPES` order.
2. `GitHubConnectionTest`: as `code0` (identity minted with `tokens.forAgentCall("code0", ana, "smalltech",
   "editor", …)`, Basic `code0:<secret>`), link `code0 → github` with `github:read github:code.write`: borrow
   `github:code.write` → 200, `github_account` `smallTechOrg`, the fake GitHub's last token request contains
   `"contents":"write"`, `"pull_requests":"write"`, `"deployments":"read"` and no `administration`; the same
   as a viewer of code0 → 400 `invalid_scope` "…can only read on GitHub…"; `github:repo.create` not ticked →
   400 `invalid_scope` "Scope github:repo.create is not allowed for code0 → github."; ticked → 200 and the
   request contains `"administration":"write"`; the log line `token_exchange client=code0 … reason=github_token`
   never contains the token.
3. `GitHubConnectionTest`: the agent-links page offers `github: github:read github:write github:code.write
   github:repo.create`; an admin's POST `add` source `code0` → target `github` → `?msg=added`; source `code0` →
   target `tools0` → `?msg=unknown-agent`; the source select lists `code0`.
4. Existing tests unchanged and green (incl. `AgentLinksPageTest.badChangesAreRefusedWithoutChangingAnything`:
   `signin0 → inbox0` still `unknown-agent`).

**zer0 gate R3-A:** in the worktree on the new branch, `./mvnw -B verify` → `BUILD SUCCESS`; `git diff --stat
origin/main` lists only the files above. The orchestrator commits ("GitHub lending: github:code.write and
github:repo.create; connection links from any OIDC client (code0, SMA-250)"), pushes and opens the PR on
`smallTechOrg/zer0` (body: what each scope grants, why two scopes, the link-source rule, "the App already holds
these permissions on smallTechOrg; other orgs accept them when GitHub asks"); its CI jobs `test` and `site`
must be green. **Never merged by the build** (PENDING-HUMAN).

#### R3-B — foundations (schema, statuses, config, schema module, stubs)

**Owns / changes:**
- new `src/code0/db/migrations/versions/0007_repo_changes.py` (spec/data.md → `0007_repo_changes`);
- `src/code0/db/models.py` (only: `Build.kind` + `ck_builds_kind`; `BuildStatus.awaiting_approval`,
  `BuildStatus.publishing` (not in `TERMINAL_STATUSES` or `SLOT_STATUSES`); `RepoChange`, `Zer0Delegation`
  models; both appended to `ALL_TABLES`; `EventKind.approved`, `plan_revision`, `pr_opened`; `FailureKind.
  plan_invalid`, `no_changes`, `publish_refused`; `BuildKind` enum);
- `src/code0/builds/lifecycle.py` (only: the R3 edges and kind guards in `ALLOWED`/`transition`;
  `STATUS_TITLES` "Waiting for plan approval" / "Opening the pull request"; token retirement on entering either
  status; `request_cancel` cancels both at once; `SERVER_FAILURES` sentences for the three new kinds);
- `src/code0/builds/dispatcher.py` (only: an interrupted repo change with `next_session = 'plan'` is
  re-queued without a checkpoint while `resume_attempts < 2`);
- `src/code0/builds/worker_ops.py` (only: the claim's `kind` / `repo_change` payload and `config.
  repo_plan_max_min`; `transition {to: succeeded}` → `applied: false` for repo changes),
  `src/code0/worker/api.py` (only: `WorkerBuild.kind`, `WorkerBuild.repo_change`, `ClaimConfig.
  repo_plan_max_min`);
- `src/code0/builds/routes.py` (only: `BuildSummary.kind` / `repo`, `needs_you` for `awaiting_approval`,
  `BuildDetail.repo_change` from `repo.service.describe` — the stub returns None — and `demo_url` null for repo
  changes); `src/code0/worker/failures.py` (only: the three new `FailureKind` names in the taxonomy); `src/code0/builds/retry.py`, `src/code0/builds/iterate.py`, `src/code0/export/routes.py` (only:
  the `repo_change` 409s of spec/api.md); `src/code0/demos/partial.py` (only: `demo_ref` → `False` — no demo — for a repo
  change); `src/code0/zer0/tools.py` (only: `list_builds` and `get_build` see `kind = 'mvp'` builds only — a
  repo change's id is "No such build." until R4);
- `src/code0/config.py` (only: `github_source` `Literal["zer0","pat"]` with the local-only rule,
  `repo_max_mb` 1–5000), `.env.example` (only: the two new variables and the R3 notes on
  `CODE0_GITHUB_TOKEN`/`_ORG`); `src/code0/claude/policy.py` (only: kind `repo`, decided like `build`);
- `src/code0/main.py` (only: include the routers of `github/routes.py`, `repo/routes.py`,
  `repo/internal_routes.py`, `repo/shots.py`; the shots router outside the `/api` origin guard);
- new, complete: `src/code0/repo/schema.py` (spec/agent.md §4.11 tables; `extract_plan`, `extract_summary`);
- new **stubs** with the Interfaces signatures (functions raise `NotImplementedError`, routers empty):
  `src/code0/github/{__init__,exchange,delegations,access,routes}.py`, `src/code0/repo/{__init__,service,
  clone,routes,internal_routes,publish,prbody,watch,shots}.py` — except `repo.service.describe`, which returns
  `None`;
- tests: new `tests/unit/core/test_migration_0007.py`, `tests/unit/repo/test_schema.py`,
  `tests/unit/builds/test_lifecycle_repo.py`, `tests/unit/core/test_config_github.py`,
  `tests/integration/builds/test_repo_kind_guards.py`; `tests/unit/core/test_migration_conventions.py` (only:
  `test_0007_is_checked`); `tests/unit/core/test_migration_0004.py`, `…_0005.py`, `…_0006.py` (only: the head is
  now `0007_repo_changes`); `tests/integration/builds/test_builds_api.py`, `tests/unit/builds/
  test_lifecycle_edges.py`, `tests/unit/builds/test_retry_rules.py` (only: adjusted to the R3-B contracts — the
  `kind` / `repo` keys, the two new statuses, the kind guards).

**Required tests R3-B:**
1. Migration (scratch DB at `0006_multi_tenant` with one build): `upgrade` → `builds.kind = 'mvp'` on the old
   row; an insert omitting `kind` gets `mvp`; `kind = 'x'` → check violation; both tables, FKs and indexes
   exist; `downgrade` removes them and the column (a seeded `repo_change` build and its events are deleted
   first); `upgrade` again succeeds; the expand-only checker passes on `0007`.
2. `RepoPlan` accepts the spec/agent.md example; refuses: 0 or 51 files, a `../x` / `/etc/x` / `a\b` /
   `.github/workflows/ci.yml` / `.code0/x` path, a page without a leading `/`, pages with `app_command` null,
   `ui_change` true with `mock_html` null, a 60 001-char mock, extra keys, a two-line `test_command`.
   `extract_plan`: markers win over a fence; the last marker pair wins; a fence alone works; garbage → `(None,
   errors)` with ≤ 10 errors of ≤ 200 chars. `extract_summary` returns the text between its markers (≤ 1500)
   or None.
3. Lifecycle: every R3 edge is allowed for `repo_change` and refused for `mvp` (nothing written);
   `running → succeeded` is refused for `repo_change`; entering `awaiting_approval` / `publishing` retires the
   token (`retired:` prefix), frees the pool slot (a queued build of the same pool dispatches next) and keeps
   `claude_pool`; `→ queued` clears it; cancel from either status is immediate (`cancelled`, 200).
4. Dispatcher: a `running` repo change with `next_session = 'plan'`, no checkpoint and a dead worker → re-queued
   (`resume_attempts` 1); the same with `next_session = 'change'` and no checkpoint → `failed interrupted`.
5. Claim: a repo change's claim returns `kind`, `repo_change` (all fields; `plan` only for `change`) and
   `config.repo_plan_max_min = 30`; an `mvp` claim returns `kind "mvp"`, `repo_change null` and is otherwise
   byte-identical to before. `transition {to: succeeded}` on a repo change → `applied: false`.
6. Guards: on a seeded repo-change build, `POST …/retry`, `POST …/iterate`, `POST …/export/github`, `GET
   …/download.zip` → 409 with `detail.reason "repo_change"` and the exact sentences; `BuildSummary.kind` /
   `repo`, `needs_you` true in `awaiting_approval`, `demo_url` null; `/internal/demos/{id}` → 404; MCP
   `list_builds` omits the repo change and `get_build(<its id>)` → isError "No such build.".
7. Config: `CODE0_GITHUB_SOURCE=pat` with `CODE0_ENV=production` → `ConfigError` with the exact sentence; `pat`
   locally ok; default `zer0`; `CODE0_REPO_MAX_MB=0` / `5001` → `ConfigError`; `.env.example` lists both.
8. Policy: `decide(t, "repo")` = `decide(t, "build")` for owner, fallback and own-login tenants.

**Gate R3-B:** the R3 slice gate with `code0_r2p3_r3b_1_test`, plus
`createdb code0_r2p3_r3b_1_mig && export CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p3_r3b_1_mig?host=/tmp' && uv run alembic upgrade head && uv run alembic current | grep -q '0007_repo_changes (head)' && uv run alembic downgrade -1 && uv run alembic upgrade head && unset CODE0_DATABASE_URL`.

#### R3-C — GitHub access through Zer0 (exchange, delegations, access layer, fakes)

**Owns / changes:**
- `src/code0/github/exchange.py`, `delegations.py`, `access.py`, `routes.py` (replace the stubs; spec/
  architecture.md → "People and delegations", "Borrowing"; spec/api.md → `/api/github/status`,
  `/api/github/repos`, "Zer0 token exchange");
- `src/code0/auth/routes.py` (only: the callback calls `delegations.exchange_at_sign_in(id_token, user)`
  after the user upsert — inside `run_in_threadpool`, ≤ 10 s, errors swallowed and logged);
- `src/code0/export/github.py` (only: the Interfaces additions — `RepoInfo` fields, `PullRequest`, the eight
  client methods; the docstring);
- `src/code0/builds/tick.py` (only: the hourly prune also runs `delegations.prune`);
- new `tests/fixtures/fake_zer0_exchange.py` — `FakeZer0Exchange(client_id="code0", client_secret=…,
  github=<FakeGitHub|url>, issuer=None)`: `POST /oauth2/token` for the token-exchange grant only (an
  authorization-code request → 400 `unsupported_grant_type`), Basic client auth (else 401 `invalid_client`),
  exchange 1 verifying the subject with an attached `FakeIssuer`'s key (ID token: `nonce` present, no `typ`,
  `aud` = client; each `jti` once → `invalid_grant` "The subject token has already been exchanged."), exchange 2
  for `z0d_…` it minted and — with `accept_dev=True` (default) — `dev:<tenant>:<sub>`; knobs `connected:
  dict[tenant → org]`, `link_scopes: dict[tenant → set[str]]` (default all four), `link_enabled:
  dict[tenant → bool]`, `roles: dict[(tenant, sub) → role]` (default `editor`), `fail_next(n, error, status)`,
  `expires_in` (default 3600); issues `ghs_fake_<tenant>_<n>_<random>` and registers each token with the fake
  GitHub as (org, permissions per Zer0's scope mapping); every refusal uses Zer0's exact `error` and
  `error_description` sentences (spec/architecture.md → "The Zer0 contract"); records `requests` (kind,
  subject kind, tenant, audience, scope, decision — never tokens). Standalone mode serves
  `/.well-known/openid-configuration` (`issuer`, `token_endpoint`, `jwks_uri`, `authorization_endpoint`) and an
  empty JWKS; CLI `python tests/fixtures/fake_zer0_exchange.py --port 0 --client-secret S --github-url URL
  --connect acme=acme-org [--connect …]` prints `FAKE_ZER0_URL=http://127.0.0.1:<port>`;
- `tests/fixtures/fake_issuer.py` (only: optional `exchange=` — a token-exchange POST is forwarded to it);
- `tests/fixtures/fake_github.py` (extended; docstring rewritten): per-token **org + permission model**
  (`grant(token, org, permissions)`; the constructor's PAT keeps all orgs/all permissions so Phase 4 tests
  stand; a token of another org gets **404** on that org's REST paths and git, like GitHub; a missing
  permission → 403); `seed_repo(full_name, source_dir, default_branch="main", archived=False)` (one commit by
  "fixture <f@x>" of the directory's files); `GET /installation/repositories` (the token's org, paginated);
  repo JSON with `id`, `owner`, `size` (KB of the bare repo, min 1 when it has a commit; 0 when empty),
  `archived`, `pushed_at`; smart-HTTP **clone** (`git-upload-pack`, needs `contents: read`) and **push**
  (`git-receive-pack`, needs `contents: write`); a `pre-receive` hook writing every pushed ref update to the
  **push log** (`pushes: [(repo, ref, old, new, token_org)]`) and refusing refs in `protected` (default: each
  repo's default branch) with "protected branch"; `POST/GET/PATCH …/pulls` (draft, state, head/base refs, 422
  "A pull request already exists", 422 for a missing head or base); check runs, commit statuses and deployments
  (+ statuses) from knobs `add_check(repo, sha, name, status, conclusion)`, `add_status(repo, sha, context,
  state, target_url)`, `add_deployment(repo, sha, environment, url, state, production=False)`; a test-only
  admin endpoint `POST /_fake/tokens {token, org, permissions}` (127.0.0.1 only) so a separate fake-exchange
  process can register tokens; `fail_next` / `redirect_next` act on REST calls only — a git (clone / push)
  failure is simulated by patching the fake's `_handle_git` in the test; CLI gains `--seed owner/name=DIR` (repeatable);
- new `tests/fixtures/repo_pyapp/` — the fixture tenant repo: `pyproject.toml` (`name "greeter"`,
  `requires-python ">=3.12"`, no runtime dependencies, `[dependency-groups] dev = ["pytest>=8"]`,
  `[tool.pytest.ini_options] testpaths = ["tests"]`), `uv.lock` (generated with `uv lock` in that directory and
  committed), `greet/__init__.py`, `greet/app.py` (stdlib `http.server`: `render_home()` → an HTML page whose
  `<h1>` is "Hello, world" and a small inline-styled card; `greet(name)` → `{"greeting": "Hello, <name>"}`;
  `GET /` and `GET /api/greet?name=`; `main()` reads `--port` (default env `PORT`, else 8000) and binds
  127.0.0.1), `tests/test_app.py` (`unittest.TestCase` classes — runnable by `python3 -m unittest discover -s
  tests -q` with no network and by pytest — asserting the heading text and the greeting), `README.md` ("Run:
  `uv run python -m greet.app --port 8000` · Test: `uv run pytest -q`");
- `tests/conftest.py` (only: `collect_ignore_glob = ["fixtures/repo_pyapp/*"]`; fixtures `fake_github` and
  `fake_exchange` wired to the settings: `CODE0_ZER0_ISSUER` = the issuer whose discovery names the exchange,
  `CODE0_GITHUB_API_URL` = the fake GitHub);
- `tests/integration/tenancy/conftest.py` (only: entries for `GET /api/github/status`, `GET /api/github/repos`;
  the two-tenant world's tenants get delegations and fake connections `smalltech → smallTechOrg`, `acme →
  acme-org`);
- tests: new `tests/unit/github/test_exchange.py`, `test_delegations.py`, `test_access.py`,
  `tests/unit/export/test_github_client_r3.py`, `tests/integration/github/test_sign_in_delegation.py`,
  `test_github_routes.py`, `test_fakes.py`, `tests/integration/tenancy/test_cross_tenant_github.py`.

**Required tests R3-C:**
1. Exchange wire format: the fake records exactly the spec/api.md forms for `delegate` and `borrow` (field set,
   values, Basic header `code0:<secret>` url-encoded, body-only parameters); `repr()`/`str()` of `Delegation`,
   `BorrowedToken`, `Zer0Exchange` never contain the token; caplog over the whole test module never contains
   `z0d_` or `ghs_`.
2. Error mapping: fake `invalid_grant` → `no_delegation` 409; `invalid_target` (not connected / link disabled /
   no link) → `not_connected` 409 with `zer0_message` = the fake's sentence; `invalid_scope` → `scope`;
   `temporarily_unavailable`, a 500, a timeout (fake sleeps 11 s, client timeout 10 s monkeypatched to 0.5 s)
   and a 307 → `unavailable` 503; 401 `invalid_client` → `refused` + one ERROR `zer0_exchange_unauthorized`; a
   200 without `github_account` or with `github_account "bad org!"` → `refused`.
3. Sign-in (FakeIssuer with the exchange attached, tenant `acme`): callback → 302, a `zer0_delegations` row for
   the `(acme, sub)` user whose `ciphertext` does not contain `z0d_`, `load()` returns the fake's token,
   `expires_at` ≈ now + 12 h (± 60 s); the exchange answering 500 or `invalid_client` → sign-in still 302 with
   a working session, no row, one `event=zer0_exchange decision=error` line; a second sign-in replaces the row.
4. Delegations: expired → `load` None; a row whose `tenant` ≠ the user's → None; a different
   `CODE0_SESSION_SECRET` → None (undecryptable, logged once, no exception); `prune` deletes rows expired
   > 24 h only.
5. Access: `borrow(acme user, ["github:read"])` → a token the fake issued for `acme`, `account "acme-org"`; a
   second call within the cache window → no new fake request; scopes in another order hit the same entry; the
   same Zer0 `sub` signed in as `smalltech` and as `acme` (two `users` rows) → two exchanges, two different
   tokens, each registered to its own org; a dev user locally borrows with subject `dev:acme:dev:<email>`;
   with production-shaped settings a dev user gets `no_delegation` (the dev subject is never sent);
   `PatAccess` returns `CODE0_GITHUB_TOKEN` with account `CODE0_GITHUB_ORG`.
6. `GET /api/github/status`: acme (connected) → `available true`, `account "acme-org"`, `source "zer0"`; tenant
   `beta` (not connected) → `available false`, `reason "not_connected"`, `message` "Connect GitHub for your team
   in Zer0 first.", `zer0_message` contains "GitHub is not connected for beta"; a user without a delegation →
   `no_delegation`; no issuer → `not_configured`; viewer allowed; the body never contains `ghs_`.
7. `GET /api/github/repos`: the fake's acme-org has 150 repos (2 archived) → 2 installation pages fetched, the
   archived ones absent, newest `pushed_at` first, ≤ 100 returned, `total` 148; `q=greet` filters
   case-insensitively; viewer → 403; an `acme` editor's list never contains a `smallTechOrg` repo.
8. Client: `list_installation_repos` paging stops on a short page; `create_pull_request` / `find_pull_request`
   (`head=<owner>:<branch>`, `state=all`) / `update_pull_request` (body only — the PATCH body has no other key);
   `check_runs`, `commit_statuses`, `deployments`, `deployment_statuses` parse the fake's answers; 3xx →
   `unavailable`, 401/403 → `unauthorized`.
9. Fakes: an `acme-org` token on `smallTechOrg/x` → 404 (REST) and a failing `git ls-remote`; a `github:read`
   token's push → refused (403) and nothing in the push log; a push to a protected default branch → refused and
   logged with the ref; `seed_repo` + a smart-HTTP clone with the token reproduces the fixture's files; `POST
   /_fake/tokens` from the CLI exchange process makes its tokens work.
10. Cross-tenant: `acme`'s status/repos use only `acme`'s delegation (the fake records tenant `acme` for every
    exchange made during `acme`'s requests); matrix entries present.

**Gate R3-C:** the R3 slice gate with `code0_r2p3_r3c_1_test`.

#### R3-D — export into the team's own org

**Owns / changes:**
- `src/code0/export/service.py` (rewritten where needed; spec/architecture.md → "Export into the team's org":
  owner-only rule and `OWNER_ONLY` deleted; `start_export` borrows `github:code.write` for the session user
  before any row; the job borrows for `created_by` — `github:repo.create` only to create, `github:code.write` for
  the push; org = `github_account`; `redact` also blanks the borrowed token; personal-account sentence);
  `src/code0/export/routes.py` (only: GitHub access errors through `access.to_app_error`; docstring);
- `src/code0/builds/routes.py` (only: `github_available` = `access.available_hint(session user)`);
- tests (each rewritten test named in the report): `tests/integration/export/test_export_api.py` (the R2
  `acme` owner-only case becomes "acme exports into acme-org"), the export job tests under
  `tests/integration/export/` (the client factory becomes `access.set_access(PatAccess…)` or the fake exchange),
  `tests/integration/tenancy/test_cross_tenant_export_download.py` (only: the `export_owner_only` case →
  202 into `acme-org`, B's token never on A's repos), `tests/e2e/test_ui_fake.py` (only: the Phase 4 server
  `PORT_P4` switches to `CODE0_GITHUB_SOURCE=zer0` with a fake exchange connecting `smalltech` and `acme`; R2-F
  test 8 → an `acme` editor sees **Export to GitHub**; a `beta` editor sees **Export to GitHub** (a dev-login user always has a
  stand-in subject, so `github_available` is true) and pressing it shows the plain 409 sentence "Connect GitHub
  for your team in Zer0 first." (`export-error`) — the `export-unavailable` line is reachable only where no GitHub
  access is configured at all), `tests/e2e/e2e_support.py` (only: new helpers `start_fake_github(seed=…)`
  and `start_fake_exchange(connect=…, github_url=…)` — subprocesses through the fakes' CLIs, URLs parsed from
  their first line, stopped by the server teardown); new `tests/integration/export/test_export_zer0.py`.

**Required tests R3-D:**
1. `acme` editor exports revision 1 (fake exchange + fake GitHub): the fake exchange records a `github:code.write`
   borrow (in the request) and a `github:repo.create` borrow (in the job; the push reuses the cached
   `github:code.write` token); the repo
   `acme-org/<slug>-<root>` exists with `main` = the build's HEAD and tag `code0-rev-1`; the push log shows
   `token_org acme-org`; revision 2 → a fast-forward of the same repo with only `github:code.write` borrowed (no
   repo creation).
2. `smalltech` editor's export → `smallTechOrg/…` with a `smalltech` token; the two tenants' tokens never
   appear on the other org (push log + REST log).
3. Tenant `beta` (no connection) → 409 `github_not_connected` "Connect GitHub for your team in Zer0 first.",
   `detail.zer0` present, **no** `exports` row; a user without a delegation → 409 `github_no_delegation`; Zer0
   down → 503 and no row.
4. The connection on a personal account (fake `connected = {"solo": "solo-user"}` with `solo-user` not an org)
   → the export ends `failed` "code0 can only create repos in a GitHub organisation.".
5. The recorded git argv and every log line contain no `ghs_` token; `BuildDetail.github_available` is true for
   `acme` (delegation present) and false for a user without one, with no exchange request made by the GET.
6. `CODE0_GITHUB_SOURCE=pat` (local) still exports with `CODE0_GITHUB_TOKEN` into `CODE0_GITHUB_ORG`.

**Gate R3-D:** the R3 slice gate with `code0_r2p3_r3d_1_test`.

#### R3-E — start a change, plan session, plan card API

**Owns / changes:**
- `src/code0/repo/service.py` (`start_change`, `approve_plan`, `revise_plan`, `describe`, `record_plan` — spec/
  api.md rows; `describe` builds `RepoChange` incl. `state`, `plan_mock_url`, `revisions_left`,
  `can_approve`), `src/code0/repo/clone.py`, `src/code0/repo/routes.py` (`POST /api/changes`, `…/plan/
  approve`, `…/plan/revise`), `src/code0/repo/internal_routes.py` (`POST …/repo-plan`);
- `src/code0/worker/repo.py` (`prepare_repo_workspace`, `run_plan`), `src/code0/worker/repotests.py`
  (`detect`), `src/code0/worker/screens.py` (`render_mock`, `capture` — complete; R3-F calls `capture`),
  `src/code0/worker/session.py` (only: routing `kind == "repo_change"` to `worker/repo.py`);
- `src/code0/prompts/repo_plan.md`, `src/code0/prompts/repo_plan_repair.md` (verbatim from spec/agent.md
  §4.11);
- `src/code0/notify/messages.py` (only: a `needs_you` event with `detail.plan` → title "code0 needs your
  approval: <title>", text "<plan summary ≤ 300> Open code0 to approve the plan or ask for changes — code0
  never approves a plan by itself.", `deadline_at` null);
- `src/code0/intake/service.py` (only: `cancel_idle` also cancels `awaiting_approval` builds whose
  `updated_at` is older than `CODE0_INTAKE_IDLE_DAYS`, title "Cancelled — nobody approved the plan for 7 days");
- `pyproject.toml`, `uv.lock` (only: `playwright` moved from the dev group to the main dependencies);
- `tests/fixtures/fake_claude.py` (only: in a directory scenario, a prompt starting `code0 REPO PLAN` picks
  `repo_plan_<k>.jsonl` (k = 1 + the number of earlier `code0 REPO PLAN` calls in `FAKE_CLAUDE_RECORD`) then
  `repo_plan.jsonl`; `code0 REPO CHANGE` → `repo_change.jsonl`; "code0 ran the repository's tests" →
  `repo_fix_<k>.jsonl` then `repo_fix.jsonl`; a plan-repair prompt → `repo_plan_repair.jsonl`);
- new stream scenarios: `tests/fixtures/streams/repo_change_ok/` (`repo_plan_1.jsonl` — reads files and ends
  with a valid plan for `acme-org/greeter`: files `greet/app.py` + `tests/test_app.py`, `test_command` `python3
  -m unittest discover -s tests -q`, `ui_change true`, a mock, page `/` "Home", `app_command` `python3 -m
  greet.app --port $PORT`; `repo_plan_2.jsonl` — a revised plan; `repo_change.jsonl` for R3-F),
  `tests/fixtures/streams/repo_plan_invalid/` (an invalid plan, then an invalid repair),
  `tests/fixtures/streams/repo_plan_repaired/` (invalid, then valid after repair),
  `tests/fixtures/streams/repo_plan_writes/` (a `_write` + `_commit` during planning, then a valid plan),
  `tests/fixtures/streams/repo_plan_blocked/` (`CODE0_BLOCKED not possible here`);
- `tests/integration/tenancy/conftest.py` (only: entries for `POST /api/changes`, `…/plan/approve`, `…/plan/
  revise`, `POST /internal/builds/{id}/repo-plan`; each tenant of the two-tenant world gets one repo change
  in `awaiting_approval` on its own fake repo);
- tests: new `tests/unit/worker/test_repotests_detect.py`, `tests/unit/worker/test_screens.py`,
  `tests/integration/repo/test_start_change.py`, `test_plan_session.py`, `test_plan_api.py`,
  `tests/integration/tenancy/test_cross_tenant_repo.py` (the R3-E part).

**Required tests R3-E:**
1. `POST /api/changes` (acme editor, fake `acme-org/greeter` seeded from `repo_pyapp`): 201, `kind
   "repo_change"`, status `queued`, `repo_change.state "planning"`; `builds/<id>/base.bundle` exists and
   `git bundle list-heads` shows `refs/heads/main` at the seeded sha = `repo_changes.base_sha`; `branch
   "code0/<id>"`; `title` "acme-org/greeter: <first line>"; `notify` stored back as default. Each refusal of
   spec/api.md with its exact status, reason and sentence: bad `repo` shape, 9-char request, `smallTechOrg/app`
   (another team's org) → 404 "Repo not found in your team's GitHub." with **no clone** (no `git-upload-pack`
   in the fake's log), an unknown repo → the same 404, archived, empty (`size 0`), `CODE0_REPO_MAX_MB=1` with a
   2 MB seeded repo → `repo_too_big`, a 6th unfinished change → `too_many_changes`, beta (no connection) →
   `github_not_connected`, a clone that the fake fails with 500 → 503 and no `builds` row and no object left.
   Three concurrent requests with the clone slowed → the third 503 "code0 is copying other repositories…".
2. Plan session (worker subprocess via `worker_harness.py`, fake CLI `repo_change_ok`): the CLI argv has no
   `--plugin-dir`, has `--disallowedTools` with `AskUserQuestion Write Edit MultiEdit NotebookEdit`, has
   `--strict-mcp-config` and no `--mcp-config`; the prompt starts `code0 REPO PLAN`, holds exactly one
   `<user_text>` pair per request/feedback entry and the detected test line; the stored plan equals the
   scenario's; `plan_version 1`; a `needs_you` event `{plan: true, plan_version: 1}`; status
   `awaiting_approval`; the bridge token is retired; a queued build of the same pool dispatches; `plan_mock_key`
   = `builds/<id>/shots/mock-1.png`, a PNG (`\x89PNG` signature) ≤ 5 MB; the worker exits 0.
3. Repair: `repo_plan_repaired` → one `--resume` call whose prompt is `repo_plan_repair.md` listing the
   errors, then a stored plan; `repo_plan_invalid` → `failed plan_invalid` with the sentence;
   `repo_plan_blocked` → `failed agent_blocked` "The build agent got stuck: not possible here.";
   `repo_plan_writes` → the plan is stored, the workspace is back at `base_sha` (no commit, clean tree) and a
   `note` "code0 discarded changes made while planning" exists; no `repo.bundle` was uploaded.
4. Mock rendering without Chromium (monkeypatched launcher failure) → the plan is stored with `plan_mock_key
   null`, `plan_note` "No browser on the build machine."; `render_mock` blocks network (a mock with
   `<img src="http://127.0.0.1:<port>/x">` → the local server sees no request) and runs no script (a
   `<script>` that would change the title has no effect on the PNG's page title check).
5. Plan API: approve with the stored version → 202, `queued`, `next_session change`, `approved_by` = the editor,
   `acting_user_id` = the editor, event `approved`; approve with a stale version → 409 `plan_changed`; approve
   when not awaiting → 409 `not_awaiting`; approve by an editor whose `github:code.write` borrow fails (fake
   `link_scopes` without it) → 409 `github_scope`, nothing changed; viewer → 403. Revise → 202, feedback stored
   (tags stripped), event `plan_revision`, `next_session plan`; the next plan session's prompt holds the
   feedback inside `<user_text>`; after the second plan `plan_version 2`, `mock-2.png`; a 4th revise → 409
   `revisions_used`. A plan left awaiting > `CODE0_INTAKE_IDLE_DAYS` → `cancelled` by the tick's idle sweep.
6. Detection (`detect`, temp dirs): one case per rule 1–13 of spec/agent.md §4.11 with its exact command,
   including npm's default test script (→ falls through), `pnpm-lock.yaml`, `uv.lock` vs `poetry.lock`, a
   unittest-only repo, `mvnw` present/absent, and "no test setup found"; `repo_pyapp` →
   `uv run pytest -q`.
7. `capture` against `repo_pyapp` at two commits (the second changes the heading): two PNGs per page, the
   after-PNG differs from the before-PNG; an `app_command` that never listens → `([], "The app didn't start
   within 5 minutes on the base version.")` with the wait shortened to 2 s by a test seam; the app process
   group is gone afterwards.
8. Cross-tenant: B's session on A's change → 404 for approve/revise (byte-identical to an unknown id); B's
   bridge token on A's `repo-plan` → 401 and A's row unchanged; matrix entries present.

**Gate R3-E:** the R3 slice gate with `code0_r2p3_r3e_1_test`.

#### R3-F — change session, the repo's tests, screenshots, the result

**Owns / changes:**
- `src/code0/worker/repo.py` (only: `run_change`), `src/code0/worker/repotests.py` (only: `run_tests` and the
  count parsers), `src/code0/worker/failures.py` (only: `done_line` accepts `CODE0_DONE change`; sentences for
  `plan_invalid`, `no_changes`), `src/code0/repo/service.py` (only: `record_result`),
  `src/code0/repo/internal_routes.py` (only: `POST …/repo-result`);
- `src/code0/prompts/repo_change.md`, `src/code0/prompts/repo_tests_failed.md` (verbatim from spec/agent.md
  §4.11);
- stream scenarios: `tests/fixtures/streams/repo_change_ok/repo_change.jsonl` (writes the new heading into
  `greet/app.py` and the test, commits twice, ends with the summary block and `CODE0_DONE change`);
  `repo_change_tests_fail/` (a change that breaks a test; both fix rounds leave it broken);
  `repo_change_fixed/` (breaks a test, `repo_fix_1.jsonl` fixes it); `repo_change_nothing/` (no commit);
  `repo_change_dirty/` (leaves an uncommitted edit); `repo_change_workflow/` (also edits
  `.github/workflows/ci.yml` — for R3-G); `repo_change_ask/` (an `_ask_user` call); `repo_change_limit/` (a
  usage limit mid-session, then success on resume);
- `tests/integration/tenancy/conftest.py` (only: the `repo-result` entry);
- tests: new `tests/unit/worker/test_repotests_run.py`, `tests/integration/repo/test_change_session.py`,
  `tests/integration/tenancy/test_cross_tenant_repo.py` (only: the `repo-result` case).

**Required tests R3-F:**
1. `repo_change_ok` after approval: the change session's argv has no `--plugin-dir` and has `--mcp-config`; the
   prompt starts `code0 REPO CHANGE` and contains the approved plan (version as approved, not a later one);
   the workspace is on `code0/<id>` based at `base_sha`; `.code0/` is in `.git/info/exclude` and the tenant's
   `.gitignore` is byte-identical to the seed; the worker runs `python3 -m unittest discover -s tests -q` →
   `tests.status "passed"`, counts parsed; screenshots: `before-1.png` and `after-1.png` uploaded (PNG); the
   stored `result.head_sha` = the checkpoint head; `result.summary` = the scenario's summary block; status
   `publishing`; the bridge token retired; the worker's `/finished` call used a 300 s timeout.
2. `repo_change_tests_fail` → 2 `repo_fix` calls (prompts hold the failing tail inside the template, tags
   stripped), then `tests.status "failed"`, `failed` count > 0, status `publishing` (a failing test is not a
   build failure); `repo_change_fixed` → 1 fix call, `passed`.
3. Test runner: exit 0 → passed; exit 1 with pytest/unittest/jest/go/mvn/cargo sample outputs → the right
   counts; `nonexistent-cmd` → `not_run` "…command not found…"; a 3 s sleep with the timeout at 1 s →
   `not_run` "The tests ran longer than 30 minutes." (sentence fixed, timeout via test seam); the child env has
   no `CLAUDE_CODE_OAUTH_TOKEN`, no `CODE0_*`, has `CI=1`; the tail is ≤ 60 lines / 8000 chars and a
   `TOKEN=abc` word in the output is redacted.
4. `repo_change_nothing` → `failed no_changes`; `repo_change_dirty` → a worker commit "code0: remaining changes
   from the session" is part of the result; `repo_change_ask` → a needs-you card, answered → the session
   continues; `repo_change_limit` → `paused` → parked → after the reset a new worker `--resume`s with
   `resume_after_limit.md` and finishes.
5. `repo-result` refuses a `head_sha` that isn't the checkpoint head (409, the worker re-checkpoints and
   succeeds on retry); shot keys outside `builds/<id>/shots/` → dropped with `shots_note`; a plan session's
   token cannot post `repo-result` (409, `next_session` is `plan`).
6. Screenshots unavailable (`app_command` null, or Chromium missing) → `shots: []`, `shots_note` set; never a
   failure.
7. The worker's environment (the `worker_env_probe.py` record) and its uploaded stream chunks contain no `ghs_`
   / `z0d_` value and no variable named `*GITHUB*` / `GH_TOKEN`.

**Gate R3-F:** the R3 slice gate with `code0_r2p3_r3f_1_test`.

#### R3-G — publish: push + pull request, PR body, watcher, public screenshots, isolation

**Owns / changes:**
- `src/code0/repo/publish.py`, `src/code0/repo/prbody.py`, `src/code0/repo/watch.py`, `src/code0/repo/shots.py`
  (spec/architecture.md → "Publishing", "The PR body", "CI and preview watcher", "Screenshots and the mock");
  `src/code0/repo/routes.py` (only: `POST /api/builds/{id}/publish`);
- `src/code0/builds/internal_routes.py` (only: `/finished` runs `publish.run_once` for a `publishing` build
  first); `src/code0/builds/tick.py` (only: steps `publish` (`publish.sweep(budget_s=30)`) and `watch`
  (`watch.sweep(budget_s=20)`) after the outbox; the local in-process loops run them every 10 s / 30 s);
- `src/code0/notify/messages.py` (only: a `succeeded` repo change → title "Pull request opened: <title>", text
  "code0 opened <pr_url> (ready for review | a draft — the tests didn't pass). It never merges."; `demo_url`
  null);
- `src/code0/worker/failures.py` (only: the `publish_refused` sentence default);
- `tests/integration/tenancy/conftest.py` (only: the `publish` entry; `/shots/…` listed with reason "public by
  key"); `tests/integration/tenancy/test_cross_tenant_repo.py` (only: the R3-G cases);
- tests: new `tests/unit/repo/test_prbody.py`, `tests/unit/repo/test_no_merge.py`,
  `tests/integration/repo/test_publish.py`, `test_watch.py`, `test_shots.py`, `test_repo_change_flow.py` (the
  whole fake-CLI journey).

**Required tests R3-G:**
1. **Full flow** (`test_repo_change_flow.py`, fake CLI `repo_change_ok`, fake exchange + fake GitHub): create →
   plan → approve → change → publish: build `succeeded`, event `pr_opened` `{number: 1, draft: false}`; the fake
   PR #1 has `head "code0/<id>"`, `base "main"`, `draft false`, `maintainer_can_modify false`, title "code0:
   <summary>"; the fake's `main` sha is still the seed sha; the **push log has exactly one entry, ref
   `refs/heads/code0/<id>`**, made with an `acme-org` token issued for the approver; `pushed_sha` = the result
   head; `watch_until` ≈ +30 min; a Slack notification (fake Zer0 notify) for the plan and one for the PR.
2. **Draft:** `repo_change_tests_fail` → PR `draft true`, body "Tests" section starts "**Failed**", event title
   "Draft pull request #1 opened — tests didn't pass".
3. **Refusals before any push** (each → `failed publish_refused` with its sentence, push log empty, no PR):
   `repo_change_workflow` (workflow file); a bundle whose branch doesn't descend from `base_sha` (crafted); a
   51 MB file (crafted); a `.code0/` path committed (crafted). The service's push argv (wrapped `run_git`) is
   always `git push --porcelain --no-verify <url> <sha>:refs/heads/code0/<id>` — no `--force`, no other
   refspec; a unit test makes `base_branch` equal `code0/<id>` and asserts `run_once` refuses before pushing.
4. **Errors stay publishing:** the approver's delegation deleted → `publish_error` "Sign out and sign in again so
   code0 can use GitHub for you.", `next_publish_at` set; the fake's push rejected because `code0/<id>` already
   exists with other history → the "already exists" sentence, nothing overwritten; GitHub 503 → "GitHub is
   unavailable, try again." and a tick sweep later (clock advanced) retries and opens the PR; after 24 h of
   failures `next_publish_at` is null. `POST …/publish` by another editor (with a delegation) → the PR opens in
   that request, `acting_user_id` = that editor; by a viewer → 403; when not publishing → 409 "Nothing to
   publish."; a concurrent second call → 200 with the current state, one push only.
5. **Cancel while publishing** (push slowed) → `cancelled`, no PR created, the pushed branch stays, log
   `publish_cancelled`.
6. **Existing PR reuse:** a PR for `code0/<id>` already open on the fake → no second PR, its body updated.
7. **PR body** (`prbody.render`, golden file): section order; `<script>` in the summary → `&lt;script&gt;`;
   `@octocat` → `@​octocat`; a test tail with ```` ``` ```` inside → a longer fence; screenshots as absolute
   `CODE0_PUBLIC_URL/shots/<id>/<key>/before-1.png`; a 100 000-char tail → body ≤ 60 000 chars with the tail
   cut first; "Screenshots weren't taken: <reason>." when none; the footer and the `<!-- code0:change:<id> -->`
   marker.
8. **Watcher:** `add_check` (success, pending) and `add_deployment(environment "preview", url
   "https://pr-1.example.dev", state success)` on the pushed sha → after a sweep `ci {total 2, success 1, pending
   1}`, `preview_url "https://pr-1.example.dev"`, the fake PR's body contains both, the PATCH carried only
   `body`; a `production` deployment and an `http://` URL are ignored; a commit status `vercel` success →
   preview from `target_url`; the approver's delegation gone → watching stops with `watch_note`; after
   `watch_until` no more GitHub calls; the PR's `draft` never changes.
9. **Public screenshots:** the right key → 200 `image/png`, the security headers exactly, no cookie needed; a
   wrong key, a wrong name (`before-6.png`, `../x`), an `mvp` build's id, a missing object, a non-PNG object →
   the same 404 body; the key check happens before any storage read (spy storage records no read for a wrong
   key).
10. **Static guard** (`test_no_merge.py`): no string matching `/merge\b`, `DELETE`-to-`/repos/`, a `PATCH` to
    `/repos/{o}/{r}` (outside `/pulls/`), `branches/.*/protection` or `--force` in `src/code0/`; `GitHubClient` has
    no method whose name contains `merge`, `delete` or `protect`.
11. **Cross-tenant:** B's session → 404 on `POST /api/builds/{A}/publish`; B's change publishes with B's token
    only and A's with A's (push log `token_org` per push); a B identity's MCP `get_build` of A's change → "No
    such build." (repo changes are not exposed to MCP in R3); the route inventory passes with every R3 route.

**Gate R3-G:** the R3 slice gate with `code0_r2p3_r3g_1_test`.

#### R3-H — UI, Playwright, image, docs, the real e2e file

**Owns / changes:**
- `src/code0/web/static/index.html`, `home.js` (the Change a repo card, list rows, the needs-you strip line),
  `build.html`, `build.js` (repo-change header, rail, Now line, plan card, publishing and PR panels, timeline
  kinds), new `src/code0/web/static/repo.js` (the repo picker and the plan card / PR panel renderers, imported by
  `home.js` and `build.js`), `settings.html`, `settings.js` (the GitHub section), `app.js` (only: the
  `github_*` error rendering with `detail.zer0`), `app.css` (only: the R3 components and their ≤ 600 px rules) —
  all per spec/ui.md "Round 2 R3" blocks;
- `deploy/Dockerfile` (only: after the first `uv sync` as root `RUN /app/.venv/bin/playwright install-deps
  chromium`; after `USER code0` `RUN playwright install chromium && python -c "from playwright.sync_api import
  sync_playwright"`; the header comment), new `tests/unit/deploy/test_dockerfile_chromium.py`;
- `tests/e2e/test_ui_fake.py` (R3 tests below, on a new live server `PORT_R3 = 8019` with the fake CLI scenario
  `repo_change_ok`, the fake GitHub seeded with `acme-org/greeter` and the fake exchange connecting `acme` and
  `smalltech`, started with R3-D's `e2e_support` helpers);
- new `tests/e2e/test_real_repo_change.py` (the R3 gate's real e2e, below);
- `README.md` (only: "GitHub via Zer0" — local setup with the two fakes, `CODE0_GITHUB_SOURCE`, the Zer0 admin
  steps, the repo-change flow), `deploy/README.md` (only: the R3 deploy steps and the infra follow-up).

**Required tests R3-H** (Playwright on `PORT_R3`, dev login with the Team field):
1. `acme` editor at 1280×900: the Change a repo card loads the status, the search lists `acme-org/greeter`
   (arrow keys + Enter select it; `repo-selected` "acme-org/greeter · main"); typing the request enables
   **Plan this change**; pressing it shows "Copying the repository…" then lands on `/b/<id>`; the rail shows
   Reading, then the plan card with the files table, the tests line, a visible `plan-mock` image
   (`naturalWidth > 0`) and the pages list.
2. **Ask for changes** with feedback → state planning → a plan "version 2" card → **Approve plan** → the rail
   reaches Pull request; the PR panel shows "Pull request #1", "Ready for review", "Tests passed — `python3 -m
   unittest discover -s tests -q`", two screenshots (`pr-shot-before`, `pr-shot-after`, `naturalWidth > 0`),
   the `pr-link` href = the fake PR URL, and "code0 never merges…".
3. An `acme` viewer opens the change while it awaits approval: the plan card is read-only with `plan-viewer`;
   no approve button.
4. A `beta` editor (no connection): no form, `repo-unavailable` "Connect GitHub for your team in Zer0 first."
   and `repo-unavailable-detail` with the fake's sentence; a `beta` admin also sees `repo-unavailable-admin`;
   `beta`'s Settings shows the GitHub section with the same message.
5. Home list: the change's row has the `repo-chip`, "Needs your approval" while awaiting (and the needs-you
   strip line "acme-org/greeter: the plan is waiting for your approval"), later "PR opened" with `row-pr-link`.
6. At 375×800: the Change a repo card (collapsed behind `repo-form-toggle`), the plan card and the PR panel have
   `scrollWidth ≤ innerWidth`; the files table stacks.
7. Export from an `acme` build → "Exported to acme-org/…".
8. Screenshots `r3-repo-form-1280.png`, `r3-plan-card-1280.png`, `r3-plan-card-375.png`, `r3-pr-panel-1280.png`
   into `$CODE0_SHOTS_DIR` when set.
9. `test_dockerfile_chromium.py`: the Dockerfile runs `playwright install-deps chromium` before `USER code0` and
   `playwright install chromium` after it; `playwright` is in `[project] dependencies` of `pyproject.toml`.

**`tests/e2e/test_real_repo_change.py`** (skipped unless `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1`): local server on
port **8018**, own database `code0_r3_real_test` (recreated), the real CLI; `start_fake_github(seed={"acme-org/
greeter": tests/fixtures/repo_pyapp})` (default branch `main`, protected) and `start_fake_exchange(connect=
{"acme": "acme-org", "smalltech": "smallTechOrg"})`; server env `CODE0_ZER0_ISSUER=<fake exchange URL>`,
`CODE0_ZER0_CLIENT_SECRET=<its secret>`, `CODE0_GITHUB_SOURCE=zer0`, `CODE0_GITHUB_API_URL=<fake GitHub URL>`,
`CODE0_DEV_LOGIN=1`, `CODE0_WORKER_CMD` = `tests/e2e/worker_env_probe.py` wrapping the real worker. Steps:
dev sign-in `acme` editor → `GET /api/github/repos` contains `acme-org/greeter` → `POST /api/changes {repo:
"acme-org/greeter", request: "On the home page, change the heading from \"Hello, world\" to \"Hello, code0\",
and update the test that checks the heading."}` → poll ≤ 30 min to `awaiting_approval`; assert the plan lists
`greet/app.py`, `ui_change` true, a non-null `test_command`, `plan_mock_url` answers 200 `image/png` → approve →
poll ≤ 3 h (usage-limit pauses extend it) to `succeeded`. Asserts: `repo_change.pr.draft == false`,
`tests.status == "passed"`; the fake's PR #1: `head "code0/<id>"`, `base "main"`, `draft false`, body has
"## Tests", "Passed", "## Screenshots" (either two `/shots/` images that answer 200 PNG, or the sentence
"Screenshots weren't taken: …" — the test prints which); the branch's `greet/app.py` contains "Hello, code0";
the fake's `main` sha = the seed sha; the push log = exactly `[refs/heads/code0/<id>]`; the env probe's records
contain no `*GITHUB*` / `GH_TOKEN` name, and no stored stream chunk or log under the data dir contains `ghs_fake_`
or `z0d_`; a `smalltech` viewer gets 404 on the build; the server log has `event=claude_call` lines with kinds
`repo_plan` and `repo_change` and an `event=publish outcome=opened` line.

**As built (R3-H):** beyond the list above, the slice adds `watching` to `RepoChange` and `repo.pr` to the
`BuildSummary` (spec/api.md), two timer segments (`awaiting_approval`, `publishing` in `builds/timers.py`
`STATUS_STAGES`), `tests/e2e/worker_env_probe.py` records the NAMES of GitHub-like env variables (`github_like`),
and the Playwright tests (4 on `PORT_R3`: one journey for tests 1, 2, 3, 5, 6 and 8, the beta case (4), a viewer
without the card, the acme export (7)) use the rail ids of spec/ui.md → "As built (R3-H)". The real e2e logs `event=publish_opened` (not a
`publish` event with an `outcome`) and allows the two plain settings `CODE0_GITHUB_API_URL` / `CODE0_GITHUB_SOURCE`
in a worker's env (names only; no credential name).

**Gate R3-H:** the R3 slice gate with `code0_r2p3_r3h_1_test`, the Playwright command run with
`CODE0_SHOTS_DIR=/Users/sai/workspace/code/.code0-reviews/round2-p3-shots` → green and the four screenshots
exist; skipped count 8.

#### R3 gate (all must pass, in order)
1. **Migration round-trip** on a scratch DB (`r3gate` = the gate's slice id; `r3g` is slice R3-G):
   `createdb code0_r2p3_r3gate_1_mig && export CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p3_r3gate_1_mig?host=/tmp' && uv run alembic upgrade head && uv run alembic current | grep -q '0007_repo_changes (head)' && uv run alembic downgrade -1 && uv run alembic upgrade head && unset CODE0_DATABASE_URL`.
2. **Full pytest:** `createdb code0_r2p3_r3gate_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p3_r3gate_1_test?host=/tmp' uv run pytest -q` → 0 failed, 8 skipped, passed ≥ 2799 + every test R3 added.
3. **Playwright:** `CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p3_r3gate_1_test?host=/tmp' CODE0_SHOTS_DIR=/Users/sai/workspace/code/.code0-reviews/round2-p3-shots uv run pytest tests/e2e/test_ui_fake.py tests/e2e/test_landing.py -q` → green, ≥ 31 + R3's Playwright tests.
4. **Deploy dry run:** `shellcheck deploy/*.sh && bash deploy/deploy.sh > /tmp/code0_r2p3_r3gate_plan.txt` → exit 0
   and the plan is still exactly spec/architecture.md → "R1 deploy plan" (`git diff e37f7b7 -- deploy/deploy.sh
   deploy/cloudbuild.yaml` is empty); `git diff e37f7b7 -- deploy/Dockerfile` shows only the Chromium lines and
   their comment.
5. **ONE real-CLI e2e:** `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_repo_change.py -q -s` → passes (a repo change on the fixture repo served by the fake GitHub, through the fake Zer0 exchange, ends as a **non-draft PR with tests passed**; never real GitHub).
6. **zer0 PR open** on `smallTechOrg/zer0` (branch `code0-github-code-write-20261221-1025`) with CI `test` and `site` green; its URL in the gate report; not merged.
7. **Whole-tree drift audit** (qa-auditor) → CLEAN: R2 gate step 6's list, plus: no spec, doc or code comment
   says GitHub export is owner-only or uses a smallTech PAT in production (history notes marked "until R3" /
   "R2" excepted); spec/architecture.md "GitHub via Zer0 (Round 2 R3)" = the code (`github/*`, `repo/*`,
   `worker/repo.py`, `repotests.py`, `screens.py`, the push refspec, the PR body sections, the watcher rule);
   spec/api.md's R3 routes, errors and fields = the routes; spec/data.md's `0007` = the migration; spec/agent.md
   §4.11's prompts = `prompts/repo_*.md` verbatim and the detection rules = `detect`; spec/ui.md's R3 copy and
   test ids = the static files; the zer0 PR's diff = R3-A's list; README describes the R3 local setup.
8. Working tree clean; committed by the orchestrator (`round2-r3: GitHub via Zer0 — export into the team's org,
   repo change → pull request`).

**PENDING items (R3, for the root)**
- **PENDING-HUMAN (root): merge the zer0 PR** (R3-A) after reading its CI; then **deploy zer0**: GitHub →
  smallTechOrg/zer0 → Actions → **Deploy** → Run workflow on `main` (or `gh workflow run deploy.yml --ref main`;
  default steps `deploy verify`; `-f dry_run=true` first if wanted). The workflow refuses a commit whose CI jobs
  `test` and `site` aren't both green, authenticates keyless (WIF `zer0-github`, SA `zer0-deployer@…`), runs
  `deploy/deploy.sh --apply`, then checks `https://zer0.smalltech.in/health`. No zer0 variable or secret changes.
- **PENDING-HUMAN (each org's GitHub owner):** accept the updated permissions of the GitHub App
  `zer0-by-smalltech` (`contents: write`, `administration: write`, `deployments: read`) when GitHub asks;
  smallTechOrg has already accepted them.
- **PENDING-HUMAN (each tenant's Zer0 owner/admin):** connect GitHub at `/admin/t/<tenant>/connections` if not
  yet; on `/admin/t/<tenant>/agent-links` add `code0 → github`, tick `github:read`, `github:code.write` and
  `github:repo.create`, **Enable**; give `editor` on code0 to people who change repos.
- **PENDING-DEPLOY (root), in order:** (1) the zer0 steps above (code0's R3 works without them — GitHub features
  then say "Connect GitHub for your team in Zer0 first." / scope errors; the shipped scopes are needed before any
  export or repo change succeeds); (2) `deploy/deploy.sh --apply` from the R3 commit — `image` (larger: Chromium)
  → `migrate` (`0007_repo_changes`, expand-only) → `job` → `demos` → `service` → `verify`; no env, secret or IAM
  change; (3) every code0 user signs out and in once (so code0 holds their delegation); (4) smallTech regression
  (a build runs; `/api/github/status` → `available` for a smallTech editor); (5) **deployed smoke**: a person
  creates a sandbox repo (e.g. `smallTechOrg/code0-sandbox` with a test suite), a smallTech editor exports a
  finished build (→ a new private repo in smallTechOrg) and runs one repo change on the sandbox → a PR opens
  (ready if its tests pass), never merged; a person deletes both afterwards.
- **PENDING-HUMAN (owner):** accept the new standing risk in spec/architecture.md → "Security after R3" (pushing
  `code0/<id>` runs the repo's own CI with its secrets on code0-written code before review; screenshots public by
  unguessable link).
- **Follow-up (infra, not R3):** retire `code0-github-token` and its accessor binding in `product_code0.tf`, and the
  conditional `CODE0_GITHUB_TOKEN` mount in `deploy.sh`, once step (5) has verified export via Zer0.
- Carried: apply `0007_repo_changes` to the local dev DB `code0` (`uv run alembic upgrade head`) — human step;
  the R2 items still open (infra PR #96 merge, the Zer0 client tenant scope, the owner's R2 risk acceptance).

**How the user tests R3:** locally, `uv run alembic upgrade head`, then in two terminals
`python tests/fixtures/fake_github.py --port 8070 --token unused --root /tmp/fgh --seed acme-org/greeter=tests/fixtures/repo_pyapp`
and `python tests/fixtures/fake_zer0_exchange.py --port 8071 --client-secret local-secret-0123456789abcdef --github-url http://127.0.0.1:8070 --connect acme=acme-org`;
run `CODE0_DEV_LOGIN=1 CODE0_ZER0_ISSUER=http://127.0.0.1:8071 CODE0_ZER0_CLIENT_SECRET=local-secret-0123456789abcdef CODE0_GITHUB_API_URL=http://127.0.0.1:8070 uv run python -m code0`,
open http://localhost:8001/, dev sign-in with team `acme` (editor). The home page has **Change a repo**: pick
`acme-org/greeter`, type "Change the home page heading to Hello, code0", **Plan this change** → after a few
minutes the plan card shows the files, the test command and a mock picture; try **Ask for changes** once, then
**Approve plan** → the change runs, tests run, and a **Pull request #1** panel appears (ready for review, with
before/after screenshots) linking to the fake GitHub. Sign in as team `beta` in a private window: the card says
"Connect GitHub for your team in Zer0 first.". Export a finished `acme` build: it lands in `acme-org`. After the
root's deploy and the Zer0 steps, the same on `https://code0.smalltech.in` creates a real pull request in the
team's org — never merged by code0.

### R4 — Zer0 MCP (SMA-251)

**Goal:** a person asks Zer0 — in Slack, or from Claude through Zer0's own `/mcp` — to build an app, change
a repo, check on a build or change, or explain a repo's code, and Zer0 sends it to code0, which acts as that
person, in their team, with their code0 role: `start_build` (exists); `start_repo_change` → plan → approval in
the code0 UI **or** through a Zer0 Confirm (`approve_repo_change`) → a pull request (never a push to the
default branch, never a merge); `get_status` with links for builds, changes and code questions; and
`ask_code`, a read-only answer about a repo's code from a short worker execution (kind `ask`) over a
snapshot the service fetched with a borrowed `github:read` token. Zer0 falls back to its own GitHub tools
(`tools0__github_*`) only when code0 failed or is unavailable.

Capabilities touched (≥ 3): **`ask-code`** (new: spec/capabilities/ask-code.md), **`zer0-agent`** (five new
tools, the Zer0 agent standard's MCP conventions, registration through Zer0's agent registry),
**`repo-change`** (started, approved and published from Zer0), `notifications` (plan-ready and "open the pull
request" texts), `sign-in` (an MCP identity becomes a short Zer0 delegation for GitHub). Contracts:
spec/architecture.md → **"Zer0 MCP (Round 2 R4)"** (tools and identity, GitHub for a person on MCP, repo
changes from Zer0, the ask data flow and isolation, the zer0 PR, the infra PR, security, deploy plan,
limitations) and the Interfaces block "Round 2 R4"; spec/api.md → "Round 2 R4 — Zer0 MCP tools", "Internal —
code questions (Round 2 R4)", "Zer0 token exchange" (exchange 1 with an MCP identity); spec/data.md →
`0008_code_asks`, `code_asks`; spec/agent.md §4.12 (the ask session and its prompt), §10, §11, §12;
spec/ui.md → "Round 2 R4" (no new screen).

**Decisions** (the two recorded before this pass are kept and made concrete):
- > **Assumed:** the MCP surface after R4 is `list_builds`, `get_status`, `start_build`, `start_repo_change`,
  `approve_repo_change`, `publish_repo_change`, `ask_code`, plus `get_build` kept as an alias of `get_status`
  for one round (Zer0 caches tool lists for 10 minutes and older threads name it). "Ask for changes" on a plan
  stays in the code0 UI; `get_status` links there.
- > **Assumed:** `publish_repo_change` is added although the outline doesn't name it. Zer0 gives a delegation
  from an MCP identity only **30 minutes** (zer0 identity.md C.1), so a change approved in Slack often outlives
  its approver's GitHub access before it publishes. code0 then writes one needs-you event "code0 needs someone
  to open the pull request" (Slack notification) and the person confirms `publish_repo_change` in Slack — or
  presses Try again in code0, exactly as in R3.
- > **Assumed:** GitHub on MCP — a tool that needs GitHub uses the person's stored delegation when it has more
  than 10 minutes left (from a web sign-in, 12 h), else exchanges **this call's** `X-Zer0-Identity` for a
  30-minute delegation (C.1 exchange 1, "at the start of an MCP call") and stores it only when it outlives the
  stored one. Zer0 refuses that exchange for unlinked Slack people, so every GitHub-using tool refuses them
  with the "link your Slack account" sentence.
- > **Assumed:** a code question is **not** a `builds` row: a build row holds its Claude login pool's single
  slot and would queue behind hours-long builds. Questions live in a new table `code_asks`, start at once
  (no slot), and run on the **same** Cloud Run job `code0-worker` with args `worker ask <id>` and a 900 s
  execution timeout set per execution (an override `code0-run` may already set) — no new infra, no new secret.
  (Kept: the outline's "short worker job execution (kind `ask`, no secrets, read-only tools), never inside the
  service: Claude reading untrusted repo text in the service container could be steered into reading the
  service's env.")
- > **Assumed:** read-only means the CLI gets **only** `Read`, `Grep` and `Glob` (`--tools`), no Bash, no write
  tools, no MCP server, no harness, cwd = an extracted snapshot without `.git`. "No secrets" = no GitHub token,
  no bridge token in the session, no code0 setting; the Claude login the CLI needs is the only credential (as in
  every session), and the service removes it and token-shaped strings from the answer.
- > **Assumed:** the snapshot is a depth-1 clone of the default branch packed by `git archive` into
  `asks/<id>/tree.tar.gz` (no history: the read-only tools can't use it, and it is small and fast); a snapshot
  of the same team, repo and head commit made in the last 24 h is copied server-side instead of cloned again.
- > **Assumed:** `ask_code` answers inside the call when it can: it waits at most **170 s** from the call's start
  (Zer0's MCP call timeout is 240 s), then returns the question's id (`a_…`) and Zer0 says to ask again;
  `get_status(<a_ id>)` gives the answer. No Slack push when a slow answer lands.
- > **Assumed:** limits — ≤ 2 unanswered questions per team and ≤ 4 per process at once, ≤ 30 questions per team
  per hour, refused at once while the team's Claude login pool is at its usage limit; model `CODE0_ASK_MODEL`
  (default `claude-sonnet-5-5`, the usage policy's model) and `CODE0_ASK_EFFORT` (default `low`), `--max-turns
  40`, session ≤ 420 s, answer ≤ 3000 characters. Questions share the Pro
  quota with builds (spec/architecture.md → Known limitations (R4)).
- > **Assumed:** `ask_code` and `get_status` of a question are viewer tools; a question and its answer are
  visible to **the asker only** (another person of the team gets "No such question.") — a question can reveal
  what someone is working on; the repo itself is the team's anyway.
- > **Assumed:** in `start_repo_change` and `ask_code`, a bare `name` means `<the team's GitHub org>/<name>` (the
  borrowed token's `github_account`), so a person can say "the greeter repo".
- > **Assumed:** "Zer0 falls back only if code0 errors or is unavailable" means: code0 could not be reached
  (Zer0's `McpException` → "code0 could not be reached right now."), code0 offers no tools (its `tools/list`
  failed), or a code0 result says it hit an internal error or that GitHub/Zer0 is unavailable. code0's
  **refusals** (role, arguments, limits, a missing GitHub connection, "No such …") are relayed, never worked
  around. The fallback answers read-only questions only: tools0 cannot build apps or change repos, and Zer0
  says so.
- > **Assumed:** registration is Zer0's **agent registry** `src/main/resources/agents.json` (zer0
  spec/agent-standard.md §1) — the outline's `MCP_AGENTS` predates it: an entry with code0's URL, MCP URL and
  sign-in redirect URI; infra adds `code0` to `zer0_agents` and `zer0_mcp_agents`, creating
  `zer0-mcp-token-code0` and `zer0-oidc-secret-code0` (empty containers + `zer0-run` accessor bindings). Their
  values are **copied by hand** from `code0-mcp-token` and `code0-zer0-client-secret` — the same values, never
  new ones (a different OIDC secret would break code0's sign-in).
- > **Assumed:** joining the registry means meeting zer0 agent-standard.md §3–§4 where code0 differs today:
  `list_builds` takes `limit` default 20 / max 50 and returns `total` and `truncated`; every tool refuses an
  argument it does not declare, by name; `/health` adds `status` and `version` (`CODE0_VERSION`, else `dev` —
  no deploy change, so production shows `dev` until a later deploy sets it).
- > **Assumed:** the R4 gate's one real-CLI e2e is `ask_code` on the fixture repo served by the fake GitHub
  through the fake Zer0 exchange (R3's precedent); "ask code0 in Slack about a sandbox repo" is the PENDING
  deployed check.
- > **Assumed:** no `deploy/deploy.sh`, env, secret, IAM or code0 Terraform change; the image is unchanged
  except code and one `deploy/Dockerfile` line, `libatomic1` in the apt install (commit 5310203: Playwright's
  bundled node needs it; Cloud Build failed without it).

**Build order (strictly sequential):** R4-A → R4-B → R4-C → R4-D → R4-E → R4 gate. R4-A is first so the two
external PRs' CI runs while code0 is built; no code0 slice depends on them being merged (the fakes stand in).

**File ownership** is section-scoped as in R1–R3: "(only: …)" names the part of a shared file a slice changes.
A slice that adds an MCP tool or an `/internal/` route also adds its entries to `CROSS_TENANT_MATRIX` in
`tests/integration/tenancy/conftest.py` (only: those entries; MCP tools as `"mcp:<tool>"`) and their
cross-tenant cases, so the inventory stays complete after every slice. The tool registry
`src/code0/zer0/tools.py` is shared: each slice changes only its tools' handlers, `TOOL_SPECS` entries and
`make_tools` lines.

**Baseline.** R4-A measures, on `c198843`, **B** = the passed count of `uv run pytest -q` (expected 0 failed, 8
skipped) and **P** = the passed count of the Playwright command below, and writes both into its report and one
line of `NOTES.md`.

**Every R4 code slice gate** (R3's rules with phase 4; written with `n = 1`; `<slice>` = `r4b` … `r4e`):

```sh
createdb code0_r2p4_<slice>_1_test
CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p4_<slice>_1_test?host=/tmp' uv run pytest -q
CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p4_<slice>_1_test?host=/tmp' uv run pytest tests/e2e/test_ui_fake.py tests/e2e/test_landing.py -q
```
→ 0 failed, **8 skipped (9 from R4-E on — its real ask e2e file skips without the flags)**, passed ≥ **B** + every
test added by earlier R4 slices + the slice's new tests; the Playwright run ≥ **P** (R4 adds no Playwright
test). A deleted or rewritten test is named in the slice report with its replacement. A slice that adds a
migration also proves it on `code0_r2p4_<slice>_1_mig`. No slice touches the dev DB `code0`, port 8001, real
GitHub, a real tenant repo or the real Zer0.

| Slice | Owns / changes | Depends on | Gate |
|---|---|---|---|
| **R4-A** | zer0 PR + infra PR (below), `NOTES.md` (only: the baseline line) — no code0 source file | R3 (verified) | baseline + zer0 gate + infra gate below |
| **R4-B** | repo changes over MCP: `start_repo_change`, `approve_repo_change`, `publish_repo_change`, identity → delegation, notification texts, the publish needs-you event, fake exchange/signer for identity subjects | R4-A (the contracts it registers) | slice gate `code0_r2p4_r4b_1_test` + required tests R4-B |
| **R4-C** | `get_status` (builds and changes), `get_build` alias, `list_builds` (kinds + agent-standard conventions), unknown-argument refusal for every tool, `/health` `status`/`version`, server instructions | R4-B | slice gate `code0_r2p4_r4c_1_test` + required tests R4-C |
| **R4-D** | `ask_code`: migration `0008`, `asks/` package, snapshot clone, internal ask routes, runner `ask` command, worker `ask`, `prompts/ask_code.md`, tick steps, policy kind `ask`, `get_status` for `a_` ids | R4-C | slice gate `code0_r2p4_r4d_1_test` + migration round-trip `code0_r2p4_r4d_1_mig` + required tests R4-D |
| **R4-E** | the live-server MCP e2e suite, the real `ask_code` e2e file, README, deploy README | R4-D | slice gate `code0_r2p4_r4e_1_test` + `tests/e2e/test_mcp_zer0.py` + required tests R4-E |
| **R4 gate** | `README.md`, `NOTES.md` (fixes only through the owning slice's row) | all | "R4 gate" below |

#### R4-A — the zer0 PR (registration, routing, fallback) and the infra PR (secrets)

**Baseline first** (no code change): `createdb code0_r2p4_r4a_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p4_r4a_1_test?host=/tmp' uv run pytest -q`
→ 0 failed, 8 skipped, passed = **B**; then `CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p4_r4a_1_test?host=/tmp' uv run pytest tests/e2e/test_ui_fake.py tests/e2e/test_landing.py -q`
→ green, passed = **P**. One line in `NOTES.md`: "R4 baseline at c198843: B passed, 8 skipped; Playwright P passed."

**zer0 PR.** Where: `/Users/sai/workspace/code/zer0-wt-code0` (a worktree of zer0 `main`), new branch
`code0-mcp-agent-<YYYYMMDD-HHMM>` (UTC, when cut) from `origin/main`. Java 25 / Spring Boot / Maven wrapper;
zer0's conventions. Exact change list (spec/architecture.md → "The zer0 PR (R4-A)" has the verbatim prompt
text and the reasoning):
- `src/main/resources/agents.json` — a `code0` entry after `scraper0`: `{"name": "code0", "title": "code0:
  builds apps and changes repos", "url": "https://code0.smalltech.in", "mcp": "https://code0.smalltech.in/mcp",
  "redirect_uris": ["https://code0.smalltech.in/auth/zer0/callback"]}` (no `code_only_tools`, no
  `offers_scopes`; `health` defaults to `<url>/health`).
- `src/main/java/com/zer0/agent/SystemPrompt.java` — new `static String code0(Set<String> tools)`: the "Code
  tasks go to code0" lines and the fallback line (verbatim in the architecture section), each line included
  only when its tool is offered, `""` when no `code0__` tool is offered; `build(LocalDate, List<String>,
  Set<String>, Set<String>, boolean)` inserts it directly after the existing "GitHub:" bullet, which is
  unchanged. With no `code0__` tool offered the prompt is byte-identical to today's. The proactive prompt is
  untouched.
- `src/main/java/com/zer0/agent/ProposalSummary.java` — `KNOWN` gains `start_build` "Start a code0 build",
  `start_repo_change` "Change a repo with code0", `approve_repo_change` "Approve code0's plan",
  `publish_repo_change` "Open code0's pull request"; in `of()` these four quote `idea` / `request` (clipped to
  120) as the title, `repo` stays the "in …" target (already), and `approve_repo_change` / `publish_repo_change`
  append ": change <change_id>" and, for approve, ", plan version <plan_version>" — every value escaped as
  today.
- `spec/agent.md` (only: a new bullet "**Code tasks go to code0 (SMA-251)**" after "Grounding": what is routed
  to code0, the Confirm cards for its four writes, the fallback rule).
- `spec/agent-standard.md` (only: a `code0` row in "Agents against this page": Registry yes; Zer0-only sign-in
  yes (dev login only on a developer machine); MCP conventions yes (`list_builds` limit 20/50 with `total` /
  `truncated`); `/health` yes (`status`, `version`); Settings yes).
- `README.md` (only: code0 in the agent list, and one line: "Code tasks (build an app, change a repo, a build's
  status, questions about a repo's code) go to code0; Zer0 uses the tools0 GitHub tools for them only when
  code0 is unavailable.").
- Tests: `src/test/java/com/zer0/agents/AgentsTest.java` (only: `shippedRegistryIsValid` also expects `code0`,
  its MCP URL and its health URL `https://code0.smalltech.in/health`); new
  `src/test/java/com/zer0/agent/Code0RoutingTest.java`; new `src/test/java/com/zer0/agent/ProposalSummaryTest.java`;
  new `src/test/java/com/zer0/live/LiveCode0RoutingCheck.java` (real model; skipped unless `ZER0_LIVE=1`, like
  `LiveActionsCheck`).

**Required tests R4-A (zer0):**
1. `AgentsTest.shippedRegistryIsValid`: `code0` present, `mcp()` = `https://code0.smalltech.in/mcp`, its
   redirect URI passes `OidcClients.validRedirectUri`, `healthUrl()` = `https://code0.smalltech.in/health`.
2. `Code0RoutingTest` (pure, `SystemPrompt`): with tools `{code0__start_build, code0__start_repo_change,
   code0__approve_repo_change, code0__publish_repo_change, code0__get_status, code0__list_builds,
   code0__ask_code, tools0__github_read}` the prompt contains every "Code tasks go to code0" line and the
   fallback line exactly once, after the GitHub bullet; with only `{code0__list_builds, code0__get_build,
   code0__start_build}` (an R3 code0) it contains the header, the start_build line and the fallback line but no
   line naming `code0__ask_code`, `code0__get_status` or a repo-change tool; with the set minus every `code0__`
   tool the prompt equals the pre-PR prompt for that set (golden string captured from `origin/main` in the test).
3. `Code0RoutingTest` (scripted `LlmClient`, the `Zer0AgentTest` pattern, a fake `McpClient` for code0 and
   tools0): the model's call to `code0__ask_code` (read-only in the fake's `tools/list`) runs at once and its
   text goes back as the tool result; `code0__start_repo_change` and `code0__approve_repo_change` (not
   read-only) become proposals ("Not done yet: the person must confirm first") and are not sent; code0's fake
   throwing `McpException` → the tool result is "code0 could not be reached right now." and the scripted next
   call `tools0__github_read` runs; code0 listing no tools → no `code0__` tool offered and no code0 bullet in the
   prompt.
4. `ProposalSummaryTest`: `of("start_repo_change", {repo: "acme-org/greeter", request: "Change the heading"})`
   = `*Change a repo with code0* in acme-org/greeter: “Change the heading”`; approve with `{change_id:
   "b_aaaaaaaaaa", plan_version: 2}` = `*Approve code0's plan*: change b_aaaaaaaaaa, plan version 2`; a request
   with `<` and `&` comes out as `ReplyRenderer.escape` makes it; a 500-char request is clipped to 120.
5. Every existing test unchanged and green.

**zer0 gate R4-A:** in the worktree on the new branch, `./mvnw -B verify` → `BUILD SUCCESS`; `git diff --stat
origin/main` lists only the files above. Real-model check: when the worktree has an `.env` with zer0's model
settings, `set -a; . ./.env; set +a; ZER0_LIVE=1 ./mvnw -B test -Dtest=LiveCode0RoutingCheck` → green
(cases: "what does acme-org/greeter's /api/greet return?" → the first tool call is `code0__ask_code`; "change the
heading of acme-org/greeter to Hello" → a `code0__start_repo_change` proposal; "build me a tiny expense tracker"
→ a `code0__start_build` proposal; "is my code0 change b_aaaaaaaaaa done?" → `code0__get_status`; "list open
PRs on acme-org/greeter" → `tools0__github_list_prs`; `code0__ask_code` throwing `McpException` → the next call is
a `tools0__github_` tool and the reply contains "code0 was unavailable"). Without that `.env` the check is a
PENDING-HUMAN item, recorded in the gate report. The orchestrator commits ("code0 joins the agent registry:
code tasks route to code0 with a GitHub fallback (SMA-251)"), pushes and opens the PR on `smallTechOrg/zer0`
(body: the registry entry, the routing bullets, the fallback rule, the secret-copy steps); CI jobs `test` and
`site` green. **Never merged by the build.**

**infra PR.** Where: `/Users/sai/workspace/code/infra`, new branch `code0-zer0-agent-<YYYYMMDD-HHMM>` from
`origin/main`, root `gcp/ai-agent-boilerplate0/`. Step 0 (read-only, into the PR body): `gcloud secrets describe
zer0-mcp-token-code0` and `zer0-oidc-secret-code0` (project `ai-agent-boilerplate0`) — an existing container
gets an import block, a missing one is created. Changes (spec/architecture.md → "The infra PR (R4-A)"):
- `platform_runtime_accounts.tf`: `"code0"` appended to `zer0_agents` and to `zer0_mcp_agents`; the two new
  secret resources added to the `depends_on` list of `google_secret_manager_secret_iam_member.runtime`;
- `product_zer0.tf`: `google_secret_manager_secret.zer0_mcp_token_code0` (`zer0-mcp-token-code0`) and
  `google_secret_manager_secret.zer0_oidc_secret_code0` (`zer0-oidc-secret-code0`), each in the file's existing
  style (labels `env = "production"`, `product = "zer0"`, `deletion_protection = false`, `replication { auto {} }`,
  a comment naming the code0 secret whose value it copies; never a `google_secret_manager_secret_version`).

**infra gate R4-A** (from `/Users/sai/workspace/code/infra/gcp/ai-agent-boilerplate0`): (1) `tofu fmt -check` →
exit 0; (2) `tofu init -backend=false -input=false && tofu validate` → "Success! The configuration is valid.";
(3) if credentials work: `export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token) && tofu init
-input=false -reconfigure && tofu plan -lock=false -input=false -no-color > /tmp/code0_r4a_plan.txt` → `Plan: 0 to
import, 4 to add, 0 to change, 0 to destroy.` (the two containers and their two `zer0-run` accessor bindings;
an existing container moves one "add" to "import"), and every address in the plan contains `code0` (or, if
`main` already drifts, exactly the lines an untouched `origin/main` plan also prints — the PR body says so);
read-only, no apply. Without credentials, the PR's CI plan comment must meet the same check before the root
merges. The orchestrator commits, pushes and opens the PR; **never merged by the build.**

#### R4-B — repo changes over MCP (start, approve through a Zer0 Confirm, publish)

**Owns / changes:**
- new `src/code0/zer0/repo_tools.py` — the handlers `start_repo_change`, `approve_repo_change`,
  `publish_repo_change` and the shared helpers `github_person(session, who, raw_identity) -> User` (upsert the
  person, then `delegations.ensure_for_identity`), `github_refusal(e: GitHubAccessError) -> str` (the MCP
  sentences of spec/api.md → "Round 2 R4 — Zer0 MCP tools") and `resolve_repo(raw, account) -> str` (a bare
  `name` → `<account>/<name>`); `src/code0/zer0/tools.py` (only: their
  `TOOL_SPECS` entries and `make_tools` lines; `_identify` also returns the raw header to these handlers; the
  module docstring lists the tools);
- `src/code0/github/delegations.py` (only: new `ensure_for_identity`), `src/code0/github/exchange.py` (only:
  `delegate(…, source: Literal["id_token", "identity"] = "id_token")`, logged as `source`);
- `src/code0/repo/service.py` (only: `_insert` writes the person's `notify_default` back only when `origin ==
  "web"`; `approve_plan`'s `plan_changed` message unchanged — the MCP layer words its own);
- `src/code0/repo/publish.py` (only: when an attempt fails with GitHub reason `no_delegation`, append — once per
  change, inside the same transaction as `publish_error` — a `needs_you` event titled "code0 needs someone to
  open the pull request", detail `{publish: true}`; no other change);
- `src/code0/notify/messages.py` (only: the plan-ready text and the new publish needs-you text, spec/agent.md
  §11 → "Round 2 R4");
- `src/code0/notify/outbox.py` (only: `compose` — passes the plan-ready facts (the event's own plan version,
  summary and file count) and routes `detail.publish` to the publish needs-you text);
- `tests/fixtures/fake_zer0_exchange.py` (only: optional `signer=` — a `FakeZer0Signer` whose key verifies
  **identity** subjects: `typ` `zer0-identity`, no `nonce`, `aud` = the client, unexpired; `linked` not true or a
  `slack:` subject → 400 `invalid_grant` "This Slack account is not linked to Zer0."; each `jti` once; gives a
  delegation with `expires_in` 1800 (knob `identity_ttl_s`); records subject kind `identity`);
  `tests/fixtures/fake_zer0_signer.py` (only: optional `exchange=` — `POST /oauth2/token` is forwarded to it, as
  `fake_issuer.py` does; a test-only `GET /_fake/identity?tenant=&role=&sub=&linked=` on 127.0.0.1 that returns a
  freshly minted identity for `aud` `code0`; a CLI `python tests/fixtures/fake_zer0_signer.py --port 0
  --client-secret S --exchange-github-url URL --connect acme=acme-org [--connect …]` that starts the signer with an
  attached `FakeZer0Exchange` and prints `FAKE_ZER0_URL=http://127.0.0.1:<port>`);
- `tests/integration/zer0/conftest.py` (only: fixture `github_world` — the signer with an attached fake
  exchange, a fake GitHub seeded with `acme-org/greeter` from `tests/fixtures/repo_pyapp` and
  `smallTechOrg/app`, connections `acme → acme-org`, `smalltech → smallTechOrg`, settings wired as R3-C's
  `fake_github` / `fake_exchange` fixtures do);
- `tests/integration/tenancy/conftest.py` (only: `mcp:start_repo_change`, `mcp:approve_repo_change`,
  `mcp:publish_repo_change`); `tests/integration/tenancy/test_cross_tenant_mcp.py` (only: their cases);
- tests: new `tests/integration/zer0/test_mcp_repo_change.py`, `tests/unit/github/test_identity_delegation.py`,
  `tests/unit/notify/test_messages_r4.py`; `tests/integration/zer0/test_mcp_transport.py` (only: the
  `tools/list` expectation lists the new tools).

**Required tests R4-B** (real MCP client through `Zer0.session` against the app, `github_world`; identities minted
by the signer with `linked: true`, tenant `acme` unless named):
1. **Start:** an `acme` editor's `start_repo_change {repo: "acme-org/greeter", request: "Change the home page
   heading to Hello, code0"}` → not `isError`; `structuredContent` = `{change_id, url, status: "queued", state:
   "planning", repo: "acme-org/greeter"}` with `url` = `<CODE0_PUBLIC_URL>/b/<change_id>`; the row has `kind
   repo_change`, `origin mcp`, `notify true`, `created_by` = the users row keyed (`acme`, sub); the person's
   `notify_default` is unchanged (false); `base.bundle` exists. `repo: "greeter"` → the same `acme-org/greeter`.
   The fake exchange recorded one `delegation` exchange with subject kind `identity` then a `github:read` borrow;
   `zer0_delegations.expires_at` ≈ now + 30 min (± 60 s).
2. **Delegation precedence** (`test_identity_delegation.py`): a row from a web sign-in (+12 h) → no exchange,
   row unchanged; a row with 5 min left → exchanged, row now ≈ +30 min; an identity delegation never replaces
   a row that lives longer; Zer0 refusing the identity (`invalid_grant`) → `GitHubAccessError(no_delegation)` and
   the old row kept; the identity JWT, `z0d_` and `ghs_` never appear in caplog.
3. **Start refusals**, each an `isError` result with the exact sentence and nothing created (no `builds` row, no
   clone in the fake's log): unlinked identity → "Link your Slack account to Zer0 first — Zer0 sent you a one-time
   link."; viewer → "You need editor access to code0 to change repos. Ask a Zer0 admin."; `repo: "a b"` and a
   9-char request → the validation sentences; the same identity token used twice → "That request was already
   used once. Ask Zer0 again." (the second call); no Claude login → the policy sentence; tenant `beta` (no
   connection) → "Connect GitHub for your team in Zer0 first. Zer0 says: GitHub is not connected for beta…";
   `repo: "smallTechOrg/app"` from `acme` → "Repo not found in your team's GitHub." with no `git-upload-pack`;
   a 6th unfinished change → the "already has 5 repo changes" sentence; the fake exchange answering 503 → "GitHub
   or Zer0 is unavailable right now. Try again in a minute.".
4. **Approve through a Confirm:** a change seeded in `awaiting_approval` with plan version 1 (via
   `repo.service.record_plan`); `approve_repo_change {change_id, plan_version: 1}` by an `acme` editor →
   `{change_id, url, status: "queued", state: "working", approved_plan_version: 1}`; `approved_by` =
   `acting_user_id` = that person, event "Plan approved by <name>", a `github:code.write` borrow recorded.
   `plan_version: 2` → "The plan changed — check the change's status for the new version." and nothing
   changed; a change not awaiting → "This plan isn't waiting for approval."; viewer → the editor sentence;
   unlinked → the link sentence; replayed `jti` → the replay sentence; an `mvp` build id, an unknown id and a
   `smalltech` change id → the same "No such change." (byte-identical); `link_scopes` without
   `github:code.write` → "Your team's Zer0 admin needs to allow this for code0 on GitHub. Zer0 says: …" and the
   change stays `awaiting_approval`.
5. **Publish needs-you + `publish_repo_change`:** a change in `publishing` (R3-G fixtures: a stored result and
   `repo.bundle`) whose approver's delegation is deleted → `publish.run_once` records `publish_error` and exactly
   one `needs_you` event `{publish: true}`; a second failed attempt adds none; with `notify` true an outbox row
   is created whose composed text contains "publish code0 change <id>". Then `publish_repo_change {change_id}`
   by another `acme` editor → the fake PR #1 opens inside the call, result `{change_id, url, status:
   "succeeded", pr: {number: 1, url, draft: false}}`, `acting_user_id` = that editor, the push log has exactly
   `refs/heads/code0/<id>`; on a change not `publishing` → "Nothing to publish."; while another publish holds
   the lock → "code0 is already opening the pull request. Ask for the status in a minute."
6. **Notification texts** (`test_messages_r4.py`): plan ready → title "code0 needs your approval: <title>", text
   contains the plan summary, "plan version 1", "<n> files" and `tell Zer0 "approve code0 plan <id>"`, ≤ 1000;
   publish needs-you → title "code0 needs you to open the pull request: <title>", text as spec/agent.md §11;
   `deadline_at` null for both.
7. **Logs:** one `event=auth` line per call with `tool` and `decision` (`allowed`, `unlinked`, `below_editor`,
   `replay`, `bad_arguments`, `refused_<reason>`), `build_id` on allowed writes; never the identity token.
8. **Listing:** `tools/list` contains the three tools, each `readOnlyHint` false, input schemas exactly
   spec/api.md's (`additionalProperties: false`).
9. **Cross-tenant:** a `smalltech` identity's `approve_repo_change` / `publish_repo_change` on an `acme` change →
   "No such change." and the `acme` row unchanged; a person in both tenants (same `sub`) gets two `users` rows and
   two delegations, each exchange recorded with its own tenant; matrix entries present.

**Gate R4-B:** the R4 slice gate with `code0_r2p4_r4b_1_test`.

#### R4-C — status and links (`get_status`, `list_builds`, conventions, `/health`)

**Owns / changes:**
- new `src/code0/zer0/status.py` — `build_status(session, settings, who, build)` and
  `change_status(session, settings, who, build)` (spec/api.md → `get_status` result shapes) and `next_step`;
  `src/code0/zer0/tools.py` (only: `get_status` (ids `b_…`; `a_…` answers "No such question." until R4-D),
  `get_build` → the same handler for `b_` ids, `list_builds` (spec/api.md: `kind`, `limit` 1–50 default 20,
  `total`, `truncated`, the R3 `kind = 'mvp'` filter removed), the generic **unknown-argument** check for every
  tool (handlers take `**extra`; any key outside the tool's schema → "Unknown argument: <name>."), the
  `MCPServer` `instructions` text, and the descriptions in `TOOL_SPECS` for these three tools);
- `src/code0/main.py` (only: `/health` and `/healthz` add `"status": "ok" | "error"` and `"version":
  CODE0_VERSION or "dev"`; existing keys kept), `src/code0/config.py` (only: `version: str = "dev"` from
  `CODE0_VERSION`), `.env.example` (only: `CODE0_VERSION`, documented as "set by a deploy; shown on /health");
- `tests/integration/tenancy/conftest.py` (only: `mcp:get_status`; `mcp:get_build` and `mcp:list_builds` now
  also cover repo changes); `tests/integration/tenancy/test_cross_tenant_mcp.py` (only: those cases);
- tests: new `tests/integration/zer0/test_mcp_status.py`, `tests/unit/zer0/test_status_shape.py`;
  `tests/integration/zer0/test_mcp_tools.py` (only: the `list_builds` limit cases now 1–50 default 20 and
  `total`/`truncated`; the R3-B "repo change is No such build" case replaced by R4's — named in the report);
  `tests/integration/builds/test_repo_kind_guards.py` (only: R3-B test 6's MCP assertions now expect the change
  in `list_builds` and a change result from `get_build` — named in the report); new `tests/unit/core/test_health.py`.

**Required tests R4-C:**
1. `get_status` of an `mvp` build = R3's `get_build` fields + `kind: "mvp"` + `next_step` (`answer_questions`
   while a card is pending, else `none`); `get_build` on the same id returns the identical structure.
2. `get_status` of a change in each state — `planning`, `awaiting_approval` (plan v1 with 3 files, a mock),
   `working`, `testing`, `publishing` with `publish_error`, `pr_open` (PR #1, `ci`, `preview_url`), `failed`,
   `cancelled` — matches spec/api.md field by field; `plan` never has `mock_html`; `approach` is clipped to 1500
   chars; `can_approve` true for an editor and false for a viewer in `awaiting_approval`; `next_step` =
   `approve_plan` / `publish` / `none` as specified; every link absolute (`url`, `plan_mock_url`, `pr.url`,
   `preview_url`).
3. `list_builds`: two `mvp` builds and two changes → `kind: "all"` lists 4 newest first with `kind`, changes with
   `repo` and `pr_url`; `"apps"` 2, `"changes"` 2; 25 builds → default 20 returned, `total` 25, `truncated`
   true; `limit: 50` ok, `limit: 51` / `0` → "limit must be a whole number from 1 to 50."; `mine` unchanged;
   `{"status": "all", "foo": 1}` → "Unknown argument: foo." (and the same check on every tool, one case each).
4. `/health`: `{"ok": true, "db": "ok", "status": "ok", "version": "dev", …}`; with `CODE0_VERSION=3f2c1a9` →
   `"version": "3f2c1a9"`; with the DB down → 503 and `"status": "error"`.
5. Cross-tenant: an `acme` identity's `get_status` / `get_build` of a `smalltech` build or change → "No such
   build." (byte-identical to an unknown id); `list_builds` lists no `smalltech` row of either kind.
6. `tools/list`: `get_status`, `get_build`, `list_builds` are `readOnlyHint` true; the server's `instructions`
   equal spec/api.md's.

**Gate R4-C:** the R4 slice gate with `code0_r2p4_r4c_1_test`.

#### R4-D — `ask_code` (the `ask` worker execution)

**Owns / changes:**
- new `src/code0/db/migrations/versions/0008_code_asks.py` (spec/data.md → `0008_code_asks`);
  `src/code0/db/models.py` (only: `CodeAsk` model, `AskStatus` enum, `"code_asks"` appended to `ALL_TABLES`);
- new `src/code0/asks/__init__.py`, `service.py` (`start_ask`, `wait_for`, `describe`, `record_claim`,
  `record_answer`, `sweep`, `prune`, `redact`), `internal_routes.py` (`POST /internal/asks/{id}/claim`, `POST
  /internal/asks/{id}/answer`); `src/code0/main.py` (only: include the asks router);
- `src/code0/repo/clone.py` (only: new `snapshot_tree` — depth-1 clone + `git archive`, the shared clone
  semaphore); `src/code0/storage/grants.py` (only: `grant_ask_tree(ask_id, base_url)` — one GET grant for
  `asks/<id>/tree.tar.gz`); `src/code0/storage/base.py` (only: `ASK_TREE_KEY_RE` for that key in the grant check);
- `src/code0/builds/runner.py`, `src/code0/builds/runner_cloudrun.py` (only: `start(…, command: Literal["run",
  "ask"] = "run")` — argv `… ask <id>`, local log `logs/ask-<id>.log`, Cloud Run override args `["worker", "ask",
  <id>]` and `timeout: "900s"` for `ask`; `CODE0_ASK_CLAIM` passes the local env scrub like
  `CODE0_BUILD_CLAIM`);
- `src/code0/worker/__main__.py` (and `src/code0/__main__.py` only if its `worker` pass-through needs it):
  `ask <id>` subcommand; new `src/code0/worker/ask.py` (`run_ask`, `extract_tree`, `cited_files`);
  `src/code0/worker/api.py` (only: `AskApi` — claim and answer, the §4.9 retry rules with a 60 s budget);
- `src/code0/claude/cli.py` (only: `ask_argv`), `src/code0/claude/policy.py` (only: kind `ask`, decided like
  `mcp`), `src/code0/config.py` (only: `ask_model` / `ask_effort` from `CODE0_ASK_MODEL` / `CODE0_ASK_EFFORT`,
  defaults `claude-sonnet-5-5` / `low`), `.env.example` (only: those two);
- new `src/code0/prompts/ask_code.md` (verbatim from spec/agent.md §4.12);
- `src/code0/builds/tick.py` (only: step `asks` — `asks.sweep()` after the watcher, and `asks.prune()` in the
  hourly prune; the local in-process dispatcher loop runs `asks.sweep()` every 30 s);
- new `src/code0/zer0/ask_tools.py` (`ask_code`; `get_status` for `a_` ids via `asks.describe`);
  `src/code0/zer0/tools.py` (only: `ask_code`'s `TOOL_SPECS` entry and `make_tools` line, and `get_status`
  routing `a_` ids to `ask_tools`);
- `tests/fixtures/fake_claude.py` (only: a prompt starting `code0 CODE QUESTION` in a directory scenario picks
  `ask.json` — the `--output-format json` envelope — and honours `FAKE_CLAUDE_SLEEP_S`); new scenarios
  `tests/fixtures/streams/ask_ok/` (Glob/Grep/Read tool uses, then a result whose text ends with the answer
  between the markers citing `greet/app.py:12` and `tests/test_app.py`), `ask_leak/` (the answer contains the value
  of `CLAUDE_CODE_OAUTH_TOKEN` from its env and `ghs_abcdefghijklmnopqrstuvwxyz0123456789`), `ask_limit/` (a
  usage-limit result with `resetsAt`), `ask_nomarkers/` (a plain answer without markers);
  `tests/fixtures/worker_harness.py` (only: `run_ask(ask_id)`);
- `tests/integration/tenancy/conftest.py` (only: `mcp:ask_code`, `POST /internal/asks/{id}/claim`, `POST
  /internal/asks/{id}/answer`); `tests/integration/tenancy/test_cross_tenant_mcp.py` (only: those cases);
  `tests/unit/core/test_migration_conventions.py` (only: `test_0008_is_checked`);
  `tests/unit/core/test_migration_0004.py` … `…_0007.py` (only: the head is now `0008_code_asks`);
- tests: new `tests/unit/core/test_migration_0008.py`, `tests/unit/worker/test_ask_extract.py`,
  `tests/unit/claude/test_ask_argv.py`, `tests/unit/builds/test_runner_ask.py`,
  `tests/integration/asks/test_snapshot.py`, `tests/integration/asks/test_ask_flow.py`,
  `tests/integration/asks/test_ask_internal.py`, `tests/integration/zer0/test_mcp_ask_code.py`.

**Required tests R4-D:**
1. **Migration** (scratch DB at `0007_repo_changes`): `upgrade` creates `code_asks` with its check constraint,
   FK and indexes; a row with `status 'x'` → check violation; `downgrade` drops it; `upgrade` again succeeds; the
   expand-only checker passes on `0008`.
2. **Snapshot** (fake GitHub, `acme-org/greeter`): `snapshot_tree` stores `asks/<id>/tree.tar.gz` whose members
   are exactly the fixture's files under no prefix (no `.git`, no symlink); the clone argv has `--depth 1
   --single-branch --branch main --no-tags`; `base_sha` = the seeded head; a second ask of the same repo with the
   same head (via `git ls-remote`) → `storage.copy` and **no** `git-upload-pack` in the fake's log; a new commit on
   `main` → a fresh clone; the token appears in no argv and no log line.
3. **Extraction** (`test_ask_extract.py`): a member that is a symlink, a hard link, a device, an absolute path or
   contains `..` → skipped and counted; more than 50 000 members or 1 GiB extracted → `ExtractError` "This
   repository is too big to read here."; regular files and directories land under the target only.
4. **argv** (`test_ask_argv.py`): `ask_argv()` = `claude -p --output-format json --model claude-sonnet-5-5
   --effort low --tools Read,Grep,Glob --disallowedTools Bash Write Edit MultiEdit NotebookEdit WebFetch WebSearch
   Task AskUserQuestion --max-turns 40 --setting-sources user --strict-mcp-config --mcp-config {"mcpServers":{}}` (order as
   spec/agent.md §4.12); no `--permission-mode`, no `--plugin-dir`, no `--resume`; `CODE0_ASK_MODEL=opus` →
   `--model opus`; `CODE0_ASK_EFFORT=` (empty) → no `--effort`.
5. **Flow** (`test_ask_flow.py`, worker subprocess via `worker_harness.run_ask`, fake CLI `ask_ok`, LocalRunner
   with `CODE0_WORKER_CMD` = the env probe wrapper): the claim answers `{token, ask, claude_env, config, tree}`;
   the CLI ran in a directory holding `greet/app.py` and no `.git`; the prompt starts `code0 CODE QUESTION` and holds
   the question inside one `<user_text>` pair; the stored answer is the text between the markers; `files` =
   `[{path: "greet/app.py", line: 12, url: "<repo_url>/blob/<base_sha>/greet/app.py#L12"}, {path:
   "tests/test_app.py", line: null, url: …}]`; status `answered`; the worker exits 0; the worker's own environment
   (probe record) holds no secret-bearing name (no database URL, session secret, token or credential name; only
   settings such as `CODE0_INTERNAL_URL` and the fake GitHub's API URL) and no `GH_TOKEN` / `CODE0_GITHUB_TOKEN`; the
   CLI's environment (`FAKE_CLAUDE_RECORD`) has no `CODE0_*` name, no `*GITHUB*` / `GH_TOKEN` name and no ask token; one
   `event=claude_call kind=ask` line.
6. **Tool** (`test_mcp_ask_code.py`, MCP client, `github_world`): an `acme` **viewer**'s `ask_code {repo:
   "greeter", question: "What does /api/greet return?"}` → not `isError`, `{ask_id, repo: "acme-org/greeter",
   status: "answered", answer, files, base_sha}` within the call; with `FAKE_CLAUDE_SLEEP_S=5` and the wait budget
   shortened to 2 s by a test seam → `{ask_id, status: "running"}` and the sentence "code0 is still reading
   acme-org/greeter…"; then `get_status {id: <ask_id>}` after the fake finishes → `answered`. Refusals with exact
   sentences: unlinked; bad repo; a 4-char or 2001-char question; replayed `jti`; `beta` (no connection);
   `smallTechOrg/app` → "Repo not found in your team's GitHub."; a third unanswered question of the team → "code0
   is answering other code questions for your team right now. Try again in a minute."; the 31st in an hour → the
   hourly sentence; the team's pool `limited` until 14:30 → "code0's Claude login is at its usage limit until
   ~14:30. Try again then." with no clone; no Claude login → the policy sentence.
7. **Answer hygiene:** `ask_leak` → the stored and returned answer contains neither the token value nor the
   `ghs_…` string (each `[redacted]`); `ask_nomarkers` → the whole text, clipped to 3000 chars; `ask_limit` →
   `failed`, sentence "code0's Claude login hit its usage limit — try again after ~HH:MM."; a CLI that never
   answers (sleep past the session timeout, shortened by a seam) → `failed` "code0 couldn't answer within 7
   minutes. Ask a narrower question.".
8. **Internal routes:** a claim twice → 403 the second time; a claim after 15 min → 403; another ask's token on
   `answer` → 401; `answer` when not `running` → 409; a body over 256 KiB → 413; a failed claim because the pool
   has no login → the ask `failed` (`auth` sentence) and 403.
9. **Sweep and prune:** an ask `queued` or `running` for more than 900 s → `failed` "code0 couldn't answer in
   time. Try again in a minute." and `runner.stop` called with its ref; asks older than 24 h deleted with their
   `asks/<id>/tree.tar.gz`; a row younger than 24 h is kept.
10. **Runner:** `CloudRunJobRunner.build_request("a_aaaaaaaaaa", env, command="ask")` → override args `["worker",
    "ask", "a_aaaaaaaaaa"]`, `timeout` `900s`, env contains `CODE0_ASK_CLAIM`; `command="run"` unchanged
    byte-for-byte; `LocalRunner` argv ends `ask a_aaaaaaaaaa` and logs to `logs/ask-a_aaaaaaaaaa.log`.
11. **Isolation:** another person of `acme` → `get_status` of the first person's ask → "No such question."; a
    `smalltech` identity → the same sentence; matrix entries present; the policy's `decide(t, "ask")` =
    `decide(t, "mcp")` for owner, fallback and own-login tenants.

**Gate R4-D:** the R4 slice gate with `code0_r2p4_r4d_1_test`, plus
`createdb code0_r2p4_r4d_1_mig && export CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p4_r4d_1_mig?host=/tmp' && uv run alembic upgrade head && uv run alembic current | grep -q '0008_code_asks (head)' && uv run alembic downgrade -1 && uv run alembic upgrade head && unset CODE0_DATABASE_URL`.

#### R4-E — the live-server MCP suite, the real ask e2e file, docs

**Owns / changes:**
- new `tests/e2e/test_mcp_zer0.py` — a live code0 server (`e2e_support.start_server`, port **8020**, own DB
  `code0_r4_mcp_test` recreated, `CODE0_MCP_TOKEN` set, `CODE0_ZER0_ISSUER` = a `FakeZer0Signer` with an
  attached fake exchange started by a new `e2e_support.start_fake_signer(exchange=…)`, R3's
  `start_fake_github(seed={"acme-org/greeter": tests/fixtures/repo_pyapp})`, the fake CLI with scenarios
  `repo_change_ok` and `ask_ok`, `CODE0_RUNNER=local`) driven by the real MCP client over HTTP (the
  `mcp` SDK's `streamable_http_client`, as `tests/integration/zer0/conftest.py` does, against `http://127.0.0.1:8020/mcp`);
- `tests/e2e/e2e_support.py` (only: `start_fake_signer`);
- new `tests/e2e/test_real_ask_code.py` (skipped unless `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1`);
- `README.md` (only: "Zer0 MCP" — the seven tools, how to try them locally with the fakes and the MCP client,
  the Zer0 registration steps); `deploy/README.md` (only: the R4 deploy steps of spec/architecture.md → "R4 deploy
  plan").

**Required tests R4-E** (`test_mcp_zer0.py`):
1. **Journey:** `acme` editor `start_repo_change` → poll `get_status` (≤ 60 s) until `state
   awaiting_approval` with `next_step "approve_plan"`, a `plan` and an absolute `plan_mock_url` that answers 200
   `image/png` → `approve_repo_change` with that `plan_version` → poll until `state "pr_open"` → `pr.url` is the
   fake's PR #1, `pr.draft` false, `tests.status "passed"`; the fake's push log = exactly
   `[refs/heads/code0/<id>]` and its `main` sha unchanged; `list_builds {kind: "changes"}` shows the change with
   `pr_url`.
2. **Ask:** `ask_code {repo: "acme-org/greeter", question: "Which file implements /api/greet?"}` → answered
   within the call, `files[0].path == "greet/app.py"`, its `url` starts with the fake repo's `html_url`.
3. **Per-tool access suite** (parametrized over every tool with valid arguments): viewer vs editor (writes →
   the editor sentence for a viewer; reads allowed), linked vs unlinked (writes and `ask_code` refused for
   unlinked; `list_builds` / `get_status` allowed), a replayed `jti` on every write and on `ask_code` → the
   replay sentence, a `smalltech` identity on `acme` ids → "No such build." / "No such change." / "No such
   question.", a wrong bearer → HTTP 401, no `X-Zer0-Identity` → "code0 needs to know who is asking — ask
   through Zer0".
4. **Unavailability as Zer0 sees it:** with the server stopped, the MCP client's call raises a connection error
   (what Zer0 turns into "code0 could not be reached right now."); with the fake exchange answering 503,
   `ask_code` → "GitHub or Zer0 is unavailable right now. Try again in a minute." — the two cases the zer0 prompt
   treats as fallback.

**`tests/e2e/test_real_ask_code.py`** (the R4 gate's real e2e): local server on port **8021**, own DB
`code0_r4_real_test` (recreated), the real CLI, fake GitHub seeded `acme-org/greeter` from
`tests/fixtures/repo_pyapp`, fake signer + fake exchange connecting `acme`, `CODE0_WORKER_CMD` =
`tests/e2e/worker_env_probe.py` wrapping the real worker. Steps: an `acme` viewer (linked) calls `ask_code {repo:
"acme-org/greeter", question: "What does GET /api/greet?name=Ada return, and which file implements it?"}`; if it
returns `running`, poll `get_status` ≤ 10 min. Asserts: status `answered`; the answer contains `greet/app.py` and
`Hello, Ada` (or `Hello, <name>`); `files` includes `greet/app.py` with a `/blob/<base_sha>/` URL; ≤ 3000
chars; the probe's records contain no `*GITHUB*` / `GH_TOKEN` name and no secret-bearing `CODE0_*` name (on
Cloud Run the only `CODE0_*` names are `CODE0_ASK_CLAIM`, `CODE0_STORAGE` and `CODE0_INTERNAL_URL`); the server
log has one `event=claude_call` with `kind ask` (field `ask_id`) and one `event=ask_answered` (after one
`ask_started` and one `ask_claimed`); nothing was written to storage
outside `asks/<id>/`.

**Gate R4-E:** the R4 slice gate with `code0_r2p4_r4e_1_test` (skipped count 9), plus
`CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p4_r4e_1_test?host=/tmp' uv run pytest tests/e2e/test_mcp_zer0.py -q` → green.

#### R4 gate (all must pass, in order)
1. **Migration round-trip** on a scratch DB: `createdb code0_r2p4_r4gate_1_mig && export CODE0_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p4_r4gate_1_mig?host=/tmp' && uv run alembic upgrade head && uv run alembic current | grep -q '0008_code_asks (head)' && uv run alembic downgrade -1 && uv run alembic upgrade head && unset CODE0_DATABASE_URL`.
2. **Full pytest:** `createdb code0_r2p4_r4gate_1_test && CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p4_r4gate_1_test?host=/tmp' uv run pytest -q` → 0 failed, 9 skipped, passed ≥ B + every test R4 added (incl. `tests/e2e/test_mcp_zer0.py` and the isolation suite).
3. **Playwright:** `CODE0_TEST_DATABASE_URL='postgresql+psycopg://sai@/code0_r2p4_r4gate_1_test?host=/tmp' CODE0_SHOTS_DIR=/Users/sai/workspace/code/.code0-reviews/round2-p4-shots uv run pytest tests/e2e/test_ui_fake.py tests/e2e/test_landing.py -q` → green, ≥ P.
4. **Deploy dry run (unchanged by R4 apart from `libatomic1`):** `shellcheck deploy/*.sh && bash deploy/deploy.sh > /tmp/code0_r2p4_r4gate_plan.txt` → exit 0; `git diff c198843 -- deploy/deploy.sh deploy/cloudbuild.yaml deploy/Dockerfile` shows only the `libatomic1` line in `deploy/Dockerfile` (commit 5310203).
5. **ONE real-CLI e2e:** `CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_ask_code.py -q -s` → passes (a real `ask_code` answer about the fixture repo served by the fake GitHub through the fake Zer0 exchange; never real GitHub).
6. **zer0 PR open** on `smallTechOrg/zer0` (branch `code0-mcp-agent-<YYYYMMDD-HHMM>`) with CI `test` and `site` green, and the `LiveCode0RoutingCheck` result (or its PENDING note) in the report; **infra PR open** on `smallTechOrg/infra` (branch `code0-zer0-agent-<YYYYMMDD-HHMM>`) with `tofu fmt -check` / `tofu validate` green and the plan (or CI's plan comment) meeting R4-A's check; both URLs in the gate report; neither merged.
7. **Whole-tree drift audit** (qa-auditor) → CLEAN: R3 gate step 7's list, plus: no spec, doc or code comment says MCP read tools show `mvp` builds only, that a repo change's id is "No such build." over MCP, or that Zer0 registers code0 through `MCP_AGENTS` (history notes marked "until R4" / "R3" excepted); spec/architecture.md "Zer0 MCP (Round 2 R4)" = the code (`zer0/*.py`, `asks/*`, `worker/ask.py`, `ask_argv`, the redaction rule, the wait budget, the limits); spec/api.md's R4 tool schemas, sentences and internal routes = the code; spec/data.md's `0008` = the migration; spec/agent.md §4.12's prompt = `prompts/ask_code.md` verbatim and §11's R4 texts = `notify/messages.py`; the zer0 PR's diff = R4-A's list and its prompt text = spec/architecture.md's; the infra PR's HCL = "The infra PR (R4-A)"; README describes the R4 local setup.
8. Working tree clean; committed by the orchestrator (`round2-r4: Zer0 MCP — repo changes, status, ask_code; code0 in Zer0's registry`).

**PENDING items (R4, for the root), in order** (spec/architecture.md → "R4 deploy plan")
- **PENDING-DEPLOY (root), first:** `deploy/deploy.sh --apply` from the R4 commit — `image` → `migrate`
  (`0008_code_asks`, expand-only: the R3 revision keeps serving on it) → `job` → `demos` → `service` →
  `verify`; no env, secret or IAM change. Nothing calls the new tools until Zer0 is updated.
- **PENDING-HUMAN (root): merge the infra PR** after reading its plan (4 to add: `zer0-mcp-token-code0`,
  `zer0-oidc-secret-code0`, two `zer0-run` accessor bindings). Then copy the two values (never generate new
  ones): `gcloud secrets versions access latest --secret code0-mcp-token --project ai-agent-boilerplate0 |
  gcloud secrets versions add zer0-mcp-token-code0 --data-file=- --project ai-agent-boilerplate0` and the same
  from `code0-zer0-client-secret` to `zer0-oidc-secret-code0`.
- **PENDING-HUMAN (root): merge the zer0 PR**, then deploy zer0 (GitHub → smallTechOrg/zer0 → Actions →
  **Deploy** on `main`, or `gh workflow run deploy.yml --ref main`). Its deploy mounts the two secrets because
  they now have versions. On `https://zer0.smalltech.in/admin` the registry page lists code0 as "ok · dev" and
  the OIDC client `code0` as managed by the registry with its secret "from ZER0_OIDC_SECRET_*"; a code0 web
  sign-in still works.
- **PENDING-HUMAN (each tenant's Zer0 owner/admin):** people who should use code0 from Slack need a code0 role in
  Zer0 (viewer to ask and check, editor to build and change); the `code0 → github` agent link from R3 must be
  enabled with `github:read` (and `github:code.write` for changes).
- **PENDING-HUMAN (owner), the Slack checks:** (1) in Slack, "ask code0 what <a sandbox repo, e.g.
  smallTechOrg/code0-sandbox> does" → an answer with file links; (2) "change the README title of <sandbox repo>
  to …" → Confirm → a plan notification in Slack → "approve the code0 plan <id>" → Confirm → later a "Pull request
  opened" notification (or the "open the pull request" one → "publish code0 change <id>" → Confirm) → a PR, never
  merged; (3) "how is code0 change <id> going?" → status with links; (4) with code0 unreachable (e.g. its Cloud
  Run service scaled to an image that answers 503 on `/mcp`, or `ZER0_MCP_TOKEN_CODE0` temporarily unset in a
  staging Zer0), "what does <sandbox repo>'s main file do?" → Zer0 answers through the tools0 GitHub tools and
  says code0 was unavailable. A person deletes the sandbox PR and branch afterwards.
- **PENDING-HUMAN (owner):** accept the R4 standing risk in spec/architecture.md → "Security after R4" (a code
  question's session can read its own Claude token like every session; the answer is redacted, and the
  session has no network tool).
- Carried: apply `0008_code_asks` to the local dev DB `code0` (`uv run alembic upgrade head`) — human step; the
  R3 items still open.

**How the user tests R4:** locally, `uv run alembic upgrade head`; in two terminals start the R3 fake GitHub
(`python tests/fixtures/fake_github.py --port 8070 --token unused --root /tmp/fgh --seed
acme-org/greeter=tests/fixtures/repo_pyapp`) and `python tests/fixtures/fake_zer0_signer.py --port 8072
--client-secret local-secret-0123456789abcdef --exchange-github-url http://127.0.0.1:8070 --connect
acme=acme-org`; run `CODE0_MCP_TOKEN=local-mcp-token CODE0_ZER0_ISSUER=http://127.0.0.1:8072
CODE0_ZER0_CLIENT_SECRET=local-secret-0123456789abcdef CODE0_GITHUB_API_URL=http://127.0.0.1:8070 uv run python
-m code0`. With any MCP client pointed at `http://localhost:8001/mcp` (bearer `local-mcp-token`, header
`X-Zer0-Identity` = the body of `curl -s 'http://127.0.0.1:8072/_fake/identity?tenant=acme&role=editor&sub=u_ana&linked=true'`,
fetched fresh for each call — identities live 300 s and each is usable once for a write): call
`ask_code` with repo `greeter` and "what does /api/greet return?" → an answer naming `greet/app.py`;
`start_repo_change` → a few minutes later `get_status` shows the plan; `approve_repo_change` with its
`plan_version` → later `get_status` shows "pr_open" and the fake PR link. After the root's merges and deploys:
the Slack checks above.
