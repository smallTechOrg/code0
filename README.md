# code0

smallTech's build agent (Zer0 product line). A teammate signs in, types an idea, answers a short
Q&A, and walks away; code0 drives the `claude` CLI headless (the tenant owner's Claude Pro login,
guided by the zero-shot-harness doctrine) to build a working MVP, then serves it at
`/apps/<build_id>/`. Spec: [`spec/`](spec/roadmap.md).

**Status:** Phase 3 (away mode + recovery) — sign-in, intake, autonomous builds, demos, Cloud Run
deploy, Slack notifications through Zer0, per-build answer timeouts, partial demos and "give a hint &
retry". Still labelled stubs ("Coming in a later phase"): Export to GitHub, Download repo, Iterate on
this build, Settings / Claude account (Phase 4).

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
uv run alembic current                       # → 0003_away_mode (head)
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

## Away mode + recovery (Phase 3)

**Human step — apply `0003_away_mode` to `code0`.** An existing local dev database needs the Phase-3
migration once (new build columns, `users.notify_default`, the `notifications` outbox), or the live
server answers 500 on the new fields:

```sh
uv run alembic upgrade head && uv run alembic current    # → 0003_away_mode (head)
```

**Slack notifications — `CODE0_NOTIFIER`.** The idea form has **"Notify me in Slack when it needs me,
finishes or fails"** (it remembers your last choice) and every build page has a **Slack notifications**
switch (the build's creator and admins). code0 then tells the creator when a question card opens
(`needs_you`), and when the build succeeds or fails — one message per event, never twice.
How it is sent depends on `CODE0_NOTIFIER`:

| Value | Effect |
|---|---|
| `none` (default) | nothing is sent (outbox rows are `skipped`); the checkbox is disabled with "Slack notifications aren't switched on for code0 yet" |
| `log` | each notification is a JSON log line `event=notify` (kind `needs_you` / `succeeded` / `failed`) — use this locally |
| `zer0` | POST to Zer0's notify endpoint (`CODE0_ZER0_NOTIFY_URL`, default `{CODE0_ZER0_ISSUER}/api/agents/notify`) with HTTP Basic `code0:<CODE0_ZER0_CLIENT_SECRET>`; refuses to start without both |

**PENDING-HUMAN (Zer0):** Zer0 does not have the agent → person notify endpoint yet. Zer0 must add
`POST /api/agents/notify` exactly as in spec/api.md → "Outbound: Zer0 notify" (Basic auth with the
agent's OIDC client credentials, recipient by Zer0 `sub`, delivered as a Slack DM via the person's
Slack link, deduped by `dedupe_key`). Until then run with `none` or `log`; code0 never edits Zer0.

**Answer timeout.** The idea form's **"If I'm away, decide for me after"** select (5 min … 8 h; the
default option is `CODE0_ANSWER_TIMEOUT_MIN`, 30 min) sets how long a question card waits. The card
shows "If nobody answers by 15:10, code0 will use the suggested answers"; after that code0 picks the
suggested answers and the timeline shows `Assumed: …`. The build page shows "Decides after N min if
nobody answers".

**Give a hint & retry.** A failed build's red panel has a hint box and **Retry with this hint**
(editors; up to `CODE0_MAX_RETRIES`, default 3, per build — then "This build has used its 3 retries —
start a new build"). The same build goes to the back of the queue and continues on the same page from
its last checkpoint with your hint in front of the agent (a `--resume` of its Claude session when the
failure was the agent's, else a fresh session on the restored repo); earlier commits are kept. The
timeline shows "Retry 1 — hint from <name>", and **Earlier attempts** lists every hint with the
failure it answered. API: `POST /api/builds/<id>/retry {"hint": "…"}` (3–2000 characters).

**Partial demo.** When a failed build had a commit whose checks passed, that commit is still served
at `/apps/<build_id>/`: the failure panel shows **Open partial demo** ("commit abc1234 — <subject>.
Later work is missing from it.") and the builds list shows **Partial demo**. It stays available while
the build is retried; once the build succeeds, the demo serves the finished code.

**Try it locally:** apply the migration, run with `CODE0_NOTIFIER=log CODE0_DEV_LOGIN=1 uv run python -m
code0`, tick "Notify me in Slack", pick "5 min", start a build — the server log shows `event=notify`
lines. Leave a question card unanswered: after 5 min it shows `Assumed: …`. For recovery, start a build
whose idea contains an impossible demand (e.g. "it must be written in COBOL"); when it fails, open the
partial demo if one is offered, type a hint ("ignore the COBOL rule, use the normal stack") and press
**Retry with this hint** — the same page continues to `Demo ready`.

## Test

```sh
uv run pytest -q                              # unit + integration: fake CLI, real Postgres (code0_test)
CODE0_REAL_CLAUDE=1 uv run pytest -q          # + small real-CLI tests (uses Pro quota)
uv run python scripts/spike_cli.py            # scaffold CLI spike: four "SPIKE … PASS" lines (~90 s)
uv run pytest tests/e2e/test_ui_fake.py -q    # headless-browser walks (Playwright, fake CLI; ports 8011 + 8014)
```

Real end-to-end runs (real `claude` CLI + installed harness; they spend Claude quota, run them once per
gate):

```sh
CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_build.py -q -s  # a todo MVP (port 8012)
CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_hint_retry.py -q -s  # hint & retry (port 8013)
```

`test_hint_retry.py` skips intake: it seeds a build whose brief demands an "unlock word" nobody has told
the agent, expects it to fail `agent_blocked` (≤ 15 min), retries it with a hint carrying a random word
and expects the demo's home page to show that word (≤ 3 h; usage-limit pauses extend it). Its database
`code0_3e_real_test` is recreated by the test.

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
Added in Phase 3: `notify/` (Notifier + outbox + loop), `builds/retry.py` (hint & retry),
`demos/partial.py` (partial demos), `prompts/retry_with_hint.md`.
See `spec/architecture.md` → Layout.
