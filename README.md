# code0

smallTech's build agent (Zer0 product line). A teammate signs in, types an idea, answers a short
Q&A, and walks away; code0 drives the `claude` CLI headless (the tenant owner's Claude Pro login,
guided by the zero-shot-harness doctrine) to build a working MVP, then serves it at
`/apps/<build_id>/` on the demos origin. Spec: [`spec/`](spec/roadmap.md).

**Status:** Phase 5 (hardening) — Phases 1–4 below, plus demos on their own origin, a scheduler tick,
pause = checkpoint and exit, and the other hardening fixes (see "Hardening (Phase 5)"). Built so far: sign-in, intake, autonomous builds, demos, Cloud Run
deploy, Slack notifications through Zer0, away mode and recovery, plus: change a finished build by chat
(each change is a new revision with its own demo), Download repo (zip), Export to GitHub, builds from
Slack through Zer0 (MCP), per-team Claude logins (Settings, admins), and a build worker that holds no
database credentials or secrets (B3). No labelled stubs remain.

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
uv run alembic current                       # → 0007_repo_changes (head)
cp .env.example .env                         # optional; every variable has a local default
```

## Run

```sh
CODE0_DEV_LOGIN=1 uv run python -m code0
```

This starts **two servers in one process**: the UI/API on http://127.0.0.1:8001 and the demos on
http://127.0.0.1:8002 (`CODE0_DEMOS_PORT`; `0` = no local demos server). Demo links point at the demos
origin, never at the UI origin.

Open http://127.0.0.1:8001/ — signed out you get the public **landing page** (what code0 does, how it
works, **Sign in with Zer0**; `/login` serves the same page, and deep links such as `/b/<id>` send you to
`/login?next=…`). The whole app uses one dark theme (no light variant, no theme switch, no web-font
download). With dev login on, the landing page also shows the **Dev sign-in** box (pick a role; `editor`
can start builds; the **Team** field signs you in as a member of another Zer0 team such as `acme`, and every
team without its own Claude login builds on the owner login) → type an idea →
answer the question cards → watch the build timeline → open the demo at `http://127.0.0.1:8002/apps/<build_id>/`
(`http://127.0.0.1:8001/apps/<build_id>/` redirects there).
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

## A living project (Phase 4)

**Human step — apply `0004_living_projects` to `code0`.** An existing local dev database needs the
Phase-4 migration once (build lineage columns, `exports`, `tenant_settings`, the worker claim columns),
or the live server answers 500 on the new fields:

```sh
uv run alembic upgrade head && uv run alembic current    # → 0004_living_projects (head)
```

**Iterate on a build.** Every finished build that has code shows **Ask for a change**: the
lineage as a chat history (the original idea, then each change request with its status and a link to
its page) and a box **"Describe a change"** + **Send change** (editors, 3–4000 characters, only on the
lineage's latest revision — older revisions say "Changes continue on revision N"). Sending opens the new
revision's page: "Revision 2 · ← Revision 1" (the link back) and the change request in quotes. The revision starts
from the previous revision's code (its `repo.bundle` becomes the new build's `base.bundle`), the agent
gets `prompts/iterate.md` with the request and the lineage's earlier requests, commits `iterate-N: …`
("Change saved" in the timeline) and gets its **own demo** at `/apps/<revision id>/` — the earlier
revision's demo is untouched. The home list marks revisions with "rev N". API:
`POST /api/builds/<id>/iterate {"request": "…"}` → 201 with the new revision (409 with a plain reason
when the build isn't finished, has no code, isn't the latest revision, another revision is running or
the team has no Claude login).

**Download repo.** A plain link on every finished build with code (viewers too):
`GET /api/builds/<id>/download.zip` → `<slug>-r<revision>.zip`, the working tree of `main` (no `.git`).

**Export to GitHub — `CODE0_GITHUB_TOKEN`.** **Export to GitHub** (editors) creates a private repo
`<CODE0_GITHUB_ORG>/<slug>-<root id>` (default org `smallTechOrg`) for the build's lineage and pushes
`main` + tag `code0-rev-<n>`; the page shows "Exporting…" (polled every 2 s), then "Exported to
smallTechOrg/<name>" with a link. A later revision pushes fast-forward to the same repo ("Export
again"); exporting an older revision after a newer one is refused ("A newer revision is already on
GitHub"). Without `CODE0_GITHUB_TOKEN` the button is disabled and says "GitHub export isn't set up
yet". The token is used only by the service, travels only in git's environment (never on a command
line, never logged) and never reaches a build worker. `CODE0_GITHUB_API_URL` points the export at
another GitHub API (tests use `tests/fixtures/fake_github.py`).

**Team Claude logins — Settings (admins).** Admins see **Settings** in the header → `/settings` →
**Claude login**: which login builds use ("This team's own Claude login (saved 3 Dec by Sai)" /
"smallTech's shared Claude login" (R2: a team without its own) / "smallTech's Claude login (set by the code0
operator)" (the owner tenant) / "No Claude login — builds can't start") and where it is
kept. Paste the output of `claude setup-token` (a password field; the token is never shown again),
**Save**, **Test login** (one tiny `claude -p` call with that login; at most once a minute) and
**Remove**. Editors and viewers opening `/settings` get "Only code0 admins can change settings" (403).
Where tokens live is `CODE0_CREDENTIALS_STORE`:

| Value | Effect |
|---|---|
| `env` (default) | the owner's login only (the logged-in CLI locally, `CLAUDE_CODE_OAUTH_TOKEN` on Cloud Run); Settings shows it and can't save a team login |
| `db` | each team's token is stored Fernet-encrypted in `tenant_settings`; the key is `CODE0_CREDENTIALS_KEY` (locally, when unset, generated once into `{CODE0_DATA_DIR}/credentials.key`, mode 0600 — keep it, or saved logins can't be read; required outside `CODE0_ENV=local`). Generate one: `uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `secretmanager` | Secret Manager secret `code0-claude-token-<tenant>` (production; code0 creates it on the team's first save — needs infra PR #96's grant, else the save answers 409 "code0 can't create this team's secret yet — ask the code0 operator to allow it.") |

(Round 2 R2) Any Zer0 team's admins have Settings. The team a person belongs to comes from their Zer0 ID
token; `CODE0_ZER0_TENANT` only names the **owner tenant**, whose login (its saved one, else
`CLAUDE_CODE_OAUTH_TOKEN`, else locally the logged-in CLI) is the **owner login**. A team with its own saved
login builds on it in its own build slot; every other team builds on the owner login, sharing one slot
with the owner tenant. Only when there is no owner login at all can such a team not start builds ("No
Claude login for this team yet — a code0 admin can add one in Settings.").

**Worker isolation (B3), locally too.** A build worker holds no database URL and no secrets: the
runner starts it with a one-time claim code (`CODE0_BUILD_CLAIM`), `CODE0_STORAGE=service` and
`CODE0_INTERNAL_URL`, and strips `CODE0_DATABASE_URL`, `CODE0_TEST_DATABASE_URL`,
`CODE0_SESSION_SECRET`, `CODE0_ZER0_CLIENT_SECRET`, `CODE0_GITHUB_TOKEN`, `CODE0_MCP_TOKEN`,
`CODE0_CREDENTIALS_KEY` and `CLAUDE_CODE_OAUTH_TOKEN` from its environment. The worker redeems the
claim at `POST /internal/builds/<id>/claim` for its per-build token (and its team's Claude token),
then talks only to the service's internal API and reads/writes only `builds/<id>/` through short-lived
signed URLs. Locally this is the same (the local runner applies it): `CODE0_INTERNAL_URL` defaults to
the service's own address; nothing to configure.

**Zer0 MCP (Round 2 R4) — code0 from Slack and from Claude (`CODE0_MCP_TOKEN`).** With `CODE0_MCP_TOKEN` set,
code0 serves MCP (Streamable HTTP, stateless, JSON responses) at `/mcp` for Zer0. Each call needs
`Authorization: Bearer <CODE0_MCP_TOKEN>` (else HTTP 401) **and** Zer0's signed `X-Zer0-Identity` (RS256 from
`CODE0_ZER0_ISSUER`'s JWKS, `aud` = `code0`, `tenant` = a Zer0 tenant id); every tool runs as that person in
that tenant, and their Zer0 role for code0 decides what they may do. A write tool also refuses an unlinked Slack
person and a replayed identity (`jti`). Unset `CODE0_MCP_TOKEN` → `/mcp` answers 404. Generate a token:
`uv run python -c "import secrets; print(secrets.token_urlsafe(32))"`.

| Tool | Role | What it does |
|---|---|---|
| `list_builds` | viewer | builds and repo changes of the team (`status`, `kind`, `mine`, `limit`) with links and `pr_url` |
| `get_status` | viewer | one build, repo change (plan, tests, pull request, `next_step`) or code question (`a_…`, its asker only); `get_build` is its alias for one round |
| `start_build` | editor | build an app from an idea (skips the questions) |
| `start_repo_change` | editor | plan a change to a GitHub repo of the team; a bare name means `<the team's org>/<name>` |
| `approve_repo_change` | editor | approve exactly the plan version the person saw (Zer0 shows a Confirm); code0 then changes, tests and opens a pull request — never a push to the default branch, never a merge |
| `publish_repo_change` | editor | open the pull request when the approver's GitHub access lapsed before it opened |
| `ask_code` | viewer | a read-only answer about a repo's code from a short `ask` worker execution (no secrets; `Read`/`Grep`/`Glob` only); answers inside the call or returns the question id |

A tool that needs GitHub borrows the person's `github:read` / write token from Zer0 (the token exchange:
`CODE0_GITHUB_SOURCE=zer0`, `CODE0_ZER0_CLIENT_SECRET`); an MCP identity is first exchanged for a 30-minute
delegation. Details: spec/api.md → "Round 2 R4 — Zer0 MCP tools".

**Try the tools locally with the fakes** (no real GitHub, no real Zer0; the same setup as
`tests/e2e/test_mcp_zer0.py`):

```sh
# 1. a fake GitHub seeded with a repo, and a fake Zer0 (identity signer + token exchange) connecting acme → acme-org
uv run python tests/fixtures/fake_github.py --port 8081 --token ghp_local_fake --root /tmp/code0-fake-gh \
    --seed acme-org/greeter=tests/fixtures/repo_pyapp &
uv run python tests/fixtures/fake_zer0_signer.py --port 8082 --client-secret local-fake-secret \
    --exchange-github-url http://127.0.0.1:8081 --connect acme=acme-org &
# 2. code0 pointed at them (a real or fake Claude CLI, as for any build)
CODE0_MCP_TOKEN=local-mcp-bearer CODE0_ZER0_ISSUER=http://127.0.0.1:8082 CODE0_ZER0_CLIENT_SECRET=local-fake-secret \
    CODE0_GITHUB_SOURCE=zer0 CODE0_GITHUB_API_URL=http://127.0.0.1:8081 CODE0_RUNNER=local CODE0_PORT=8010 uv run python -m code0
# 3. an identity (the fake signer mints one: ?tenant=&role=&sub=&linked=) and a call with the real MCP client
IDENTITY=$(curl -s 'http://127.0.0.1:8082/_fake/identity?tenant=acme&role=viewer' | uv run python -c "import json,sys; print(json.load(sys.stdin)['identity'])")
uv run python - <<EOF
import asyncio, httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
async def main():
    headers = {"Authorization": "Bearer local-mcp-bearer", "X-Zer0-Identity": "$IDENTITY"}
    async with httpx2.AsyncClient(headers=headers, timeout=300) as http:
        async with Client(streamable_http_client("http://127.0.0.1:8010/mcp", http_client=http), mode="legacy", cache=None) as c:
            r = await c.call_tool("ask_code", {"repo": "acme-org/greeter", "question": "Which file implements /api/greet?"})
            print(r.structured_content)
asyncio.run(main())
EOF
```

(Each identity is single-use for a write tool: mint a fresh one per call. Use a database and data dir meant for
experiments, not your dev one.)

**Zer0 registration (PENDING-HUMAN — spec/architecture.md → "R4 deploy plan").** code0 is in Zer0's **agent
registry** (`src/main/resources/agents.json` in the zer0 repo: code0's URL, MCP URL and sign-in redirect URI; the
zer0 PR of R4), not in `MCP_AGENTS`. Steps, in order: (1) `deploy/deploy.sh --apply` from the R4 commit (migration
`0008_code_asks`; no env/secret/IAM change); (2) merge the infra PR (secrets `zer0-mcp-token-code0` and
`zer0-oidc-secret-code0`), then **copy** the values of `code0-mcp-token` and `code0-zer0-client-secret` into them
— the same values, never new ones; (3) merge the zer0 PR and run zer0's **Deploy** workflow; (4) in
`/admin/t/<tenant>` give people `editor` (or `viewer`, enough for `ask_code` and status) on code0, and enable the
`code0 → github` link with `github:read` (plus `github:code.write` for changes). Then in Slack: "ask code0 what
the greeter repo's /api/greet returns", "change the heading in the greeter repo" → approve → a pull request.
See deploy/README.md → "Round 2 R4".

**Try it locally:** apply the migration; `CODE0_DEV_LOGIN=1 CODE0_CREDENTIALS_STORE=db uv run python -m
code0`; on a succeeded build type a change in **Ask for a change** → a new revision page opens and
builds; when it is ready both demos work, each at its own link. Press **Download repo**. With
`CODE0_GITHUB_TOKEN` (a token for a test org via `CODE0_GITHUB_ORG`) press **Export to GitHub**. Sign in
as `admin` → **Settings** → **Claude login** → paste a `claude setup-token` value → **Test login**.

### Phase 4 — pending human / deploy steps

- **PENDING-HUMAN:** apply `0004_living_projects` to the local dev DB `code0` (above).
- **PENDING-DEPLOY (B3):** deploy the new image and run `code0-migrate` for `0004_living_projects`
  (`deploy/deploy.sh --apply --only image,migrate,job,service`). The IAM plan (job without secrets and
  without VPC egress, job SA without bucket or secret roles, `code0-run` with
  `roles/iam.serviceAccountTokenCreator` on itself) is owned by Terraform
  (smallTechOrg/infra `product_code0.tf`); `deploy.sh` no longer touches IAM (its `iam` step exits 2).
  Then verify that
  `gcloud storage buckets get-iam-policy gs://code0-builds-ai-agent-boilerplate0` and
  `gcloud secrets get-iam-policy code0-database-url` / `code0-claude-oauth-token` list no `code0-worker`
  member, and re-run the Phase 2 deployed e2e (`test_real_build.py` with `CODE0_E2E_BASE_URL` +
  `CODE0_E2E_SESSION_COOKIE`).
- **PENDING-HUMAN (owner):** accept the remaining, narrower build-session reach after B3 (its own
  build's token and objects, its team's Claude token, the public internet; spec/architecture.md →
  Security notes).
- **PENDING-DEPLOY (team logins):** `CODE0_CREDENTIALS_STORE=secretmanager` on the service. Terraform
  (smallTechOrg/infra `product_code0.tf`) declares only the `code0-claude-token-smalltech` container; every other
  team's `code0-claude-token-<tenant>` secret is created by code0 on that team's first save, under the two custom
  roles of smallTechOrg/infra PR #96 (see "secretmanager" above). Without that grant the save answers 409.
  `deploy.sh` has no `secrets` step (it exits 2). **PENDING-HUMAN:** a team admin pastes that team's
  `claude setup-token` value on `/settings`.
- **PENDING-HUMAN (GitHub):** a smallTechOrg owner creates a fine-grained token (resource owner
  smallTechOrg; repository permissions Administration: read/write, Contents: read/write, Metadata: read)
  and stores it: `printf %s "$TOKEN" | gcloud secrets versions add code0-github-token --data-file=-`.
  **PENDING-DEPLOY:** `deploy.sh` mounts `code0-github-token` → `CODE0_GITHUB_TOKEN` on the service only
  (the secret container is Terraform's; without a version the mount is skipped).
- **PENDING-HUMAN (Zer0 MCP registration):** code0 is registered through Zer0's agent registry (Round 2 R4, above).
  **PENDING-DEPLOY:** Terraform creates the `code0-mcp-token` secret container; a human adds its value
  (a generated token, see above) as a version, and `deploy.sh` mounts it (`:latest`) as `CODE0_MCP_TOKEN`
  on the service only. `deploy.sh` does not create or generate secrets.

## GitHub via Zer0 — change an existing repo (Round 2 R3)

code0 has **no GitHub key of its own** in production. Every GitHub call uses a short-lived installation token
that **Zer0** lends for the signed-in person and their team's org (Zer0's GitHub App): at sign-in code0 stores
the person's Zer0 delegation (encrypted, ≤ 12 h) and exchanges it for a token whenever it needs one. So a person
must sign in again after the R3 deploy, and the team needs GitHub connected in Zer0.

What it gives you (editors):

- **Export to GitHub** pushes a finished build into a new private repo in **your team's** org (`acme-org/…`,
  no longer smallTechOrg only).
- **Change a repo** (home page, under New build): pick one of your team's repos, say what should change.
  code0 clones it (service side; the worker never holds a GitHub token), a planning session reads it and writes
  a **plan card** — files, the tests it will run, risks, a design mock and the pages it will screenshot — and
  waits. An editor presses **Approve plan** (or **Ask for changes**, up to 3 times). Then a change session works
  on branch `code0/<id>`, runs the repo's own tests (up to 2 fix rounds), takes before/after screenshots, and
  the service pushes **only** `code0/<id>` and opens a pull request: ready for review when the tests passed,
  a draft otherwise. The PR body carries the summary, tests, screenshots and a link back; code0 then watches CI
  and the preview deploy for 30 minutes. **code0 never merges and never pushes to your default branch.**
  Plans and PRs are in the build page (plan card, stage rail, pull request panel); the home list marks them
  "repo change" and puts "Needs your approval" in the needs-you strip.

Setup — local (two fakes, no real GitHub):

```sh
uv run python tests/fixtures/fake_github.py --port 8070 --token unused --root /tmp/fgh \
    --seed acme-org/greeter=tests/fixtures/repo_pyapp        # prints FAKE_GITHUB_URL=…
uv run python tests/fixtures/fake_zer0_exchange.py --port 8071 --client-secret dev-secret \
    --github-url http://127.0.0.1:8070 --connect acme=acme-org --connect smalltech=smallTechOrg
CODE0_DEV_LOGIN=1 CODE0_GITHUB_SOURCE=zer0 CODE0_GITHUB_API_URL=http://127.0.0.1:8070 \
    CODE0_ZER0_ISSUER=http://127.0.0.1:8071 CODE0_ZER0_CLIENT_SECRET=dev-secret uv run python -m code0
```

Dev sign-in with Team `acme` (role editor) → **Change a repo** lists `acme-org/greeter`. A dev-login person has a
stand-in subject the fake exchange accepts (the real Zer0 refuses it). `CODE0_GITHUB_SOURCE` is `zer0` (the
default, borrowed per person) or `pat` (**local only**: the old `CODE0_GITHUB_TOKEN`; any other `CODE0_ENV`
refuses to start). Screenshots and the plan mock need Chromium: `uv run playwright install chromium` once
(the Docker image bakes it in). `CODE0_REPO_MAX_MB` (default 500) refuses bigger repos.

Setup — in production, per team (a Zer0 admin; PENDING-HUMAN): in Zer0 connect GitHub for the team
(`/admin/t/<team>/connections`), then on **Agent links** add **code0 → github** with `github:read`,
`github:code.write` and `github:repo.create`, and enable it. People who change repos need the **editor** role on
code0. code0's Settings page shows the status (**GitHub** section, read-only). If something is missing, the
Change a repo card says what ("Connect GitHub for your team in Zer0 first.") and, for admins, where to fix it.

## Hardening (Phase 5)

**Human step — apply `0005_hardening` to `code0`.** An existing local dev database needs the Phase-5
migration once (expand-only: new nullable build columns, a `bundle_kind` check, a `root_build_id`
trigger), or the live server answers 500 on the new fields:

```sh
uv run alembic upgrade head && uv run alembic current    # → 0007_repo_changes (head)
```

**Two origins.** User-built demos run on their own origin so a demo's JavaScript can't reach code0's
session. Locally `python -m code0` serves the demos app on `CODE0_HOST:CODE0_DEMOS_PORT` (8002) in the
same process. In the cloud the demos are a separate service (`python -m code0 demos`, refuses
`CODE0_ENV=local`) with no secrets and no database: it asks code0's `/internal/demos/*` (authenticated
with a Google ID token from its service account) where a build's bundle is, and fetches it through a
5-minute signed URL. Demo responses carry a CSP `sandbox`. The API, `/internal/*` and non-GET `/auth`
routes refuse cross-site requests (origin guard).

**Scheduler tick and nudge.** `POST /internal/tick` (Cloud Scheduler, every minute, authenticated with
the scheduler service account's Google ID token) does the background work: persist expired usage limits,
the watchdog, dispatch queued and parked builds, intake card expiry and the next intake rounds, the
notification outbox, and (hourly) cancelling idle intakes and pruning old sessions and notifications.
Each `/api/*` request also **nudges** the same work, at most once per 5 s per process and never on the
request path. A build that queues also dispatches promptly (`dispatch_soon`).

**Production starts no in-process loops (R1-S).** With `CODE0_ENV=production` the service starts no
dispatcher, intake or outbox loop and no boot-time recovery, so a revision that no longer serves traffic
can never claim work with its own (possibly stale) environment. Work is driven only by a request that
Cloud Run routed to the serving revision: the tick, the nudge, an intake answer, a build's `finished`
call, starting a build or retrying intake. With `CODE0_ENV=local` (the default) all loops run in
process, so local use needs no scheduler.

**Pause = checkpoint and exit.** When Claude's usage limit stops a build, the worker saves its work and
exits instead of sleeping in a billed container: a final checkpoint bundle that includes uncommitted work
as `refs/code0/wip` (never on `main`, never in the real index). The build is **parked** (`paused` with
`parked_at` set); once the limit resets, the dispatcher starts a fresh worker that restores the bundle,
fetches the wip ref and continues, without spending a retry. A limit that lasts over a day fails the
build as `usage_limit_stuck`. A revision whose own bundle is missing falls back to its `base.bundle`.

**Settings added in Phase 5** (all optional locally; full list with defaults in `.env.example`):

| Variable | Meaning |
|---|---|
| `CODE0_DEMOS_URL` | public base URL of the demos origin; **required** with `CODE0_ENV=production`; must not share an origin with `CODE0_PUBLIC_URL`; unset locally = `http://127.0.0.1:<CODE0_DEMOS_PORT>` |
| `CODE0_DEMOS_PORT` | local demos server port (default 8002; `0` = none); ignored when `CODE0_DEMOS_URL` is set |
| `CODE0_DEMOS_SA_EMAIL` | service account whose Google ID tokens may call `/internal/demos/*` (unset = none accepted) |
| `CODE0_SCHEDULER_SA_EMAIL` | service account whose Google ID tokens may call `/internal/tick` (unset = none accepted) |
| `CODE0_GOOGLE_CERTS_URL`, `CODE0_GOOGLE_ISSUERS` | where and by whom Google ID tokens are verified (defaults are Google's) |
| `CODE0_DEMO_FIRST_HITS_PER_MIN` (6), `CODE0_DEMO_MAX_QUEUED` (12), `CODE0_DEMO_LOOKUPS_PER_MIN` (30) | demos app limits per client IP / queue: new demo starts per minute (429 beyond), demos waiting for a start slot (503 "busy" beyond), service lookups per minute (429 beyond) |
| `CODE0_JOB_TIMEOUT_S` | per-execution Cloud Run Job timeout (600..604800); unset = `CODE0_BUILD_MAX_HOURS` x 3600 + 1800 (23400) |
| `CODE0_INTAKE_IDLE_DAYS` (7) | an intake untouched this long is cancelled by the tick |
| `CODE0_DB_POOL_SIZE` (10), `CODE0_DB_MAX_OVERFLOW` (10), `CODE0_DB_POOL_TIMEOUT_S` (10) | database pool sizing |
| `CODE0_SSE_PER_USER` (4), `CODE0_SSE_MAX` (150) | open timeline streams per user / per process |
| `CODE0_INTERNAL_URL` | the service's own address for the worker and demos callbacks; default `http://127.0.0.1:<CODE0_PORT>` (cloud: the service URL; the demos service needs it in production) |

Other Phase 5 behaviour with no setting: intake uses a lease so two instances never run the same round,
user text is fenced in `<user_text>` in prompts, sessions last 12 h, timeline streams re-check the
session, every response carries a request id, and a retry always targets a lineage's latest revision.

## Test

```sh
uv run pytest -q                              # unit + integration: fake CLI, real Postgres (code0_test)
CODE0_REAL_CLAUDE=1 uv run pytest -q          # + small real-CLI tests (uses Pro quota)
uv run python scripts/spike_cli.py            # scaffold CLI spike: four "SPIKE … PASS" lines (~90 s)
uv run pytest tests/e2e/test_ui_fake.py -q    # headless-browser walks (Playwright, fake CLI + fake GitHub / Zer0; ports 8011, 8014, 8015, 8019)
uv run pytest tests/e2e/test_mcp_zer0.py -q  # the Zer0 MCP tools against a live server with the real MCP client (fakes; port 8020, own DB code0_r4_mcp_test)
uv run pytest tests/e2e/test_landing.py -q    # landing page + dark home at 375/1280 (Playwright; port 8017, own DB code0_r1l_e2e_test; screenshots to $CODE0_SHOTS_DIR when set)
```

Real end-to-end runs (real `claude` CLI + installed harness; they spend Claude quota, run them once per
gate):

```sh
CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_build.py -q -s  # a todo MVP (port 8012)
CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_hint_retry.py -q -s  # hint & retry (port 8013)
CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_iterate.py -q -s     # iterate (port 8014)
CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_build_iterate.py -q -s  # real build, then iterate (port 8016)
CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_repo_change.py -q -s    # real repo change on a fixture repo (port 8018)
CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_ask_code.py -q -s       # real ask_code on a fixture repo (port 8021)
```

`test_hint_retry.py` skips intake: it seeds a build whose brief demands an "unlock word" nobody has told
the agent, expects it to fail `agent_blocked` (≤ 15 min), retries it with a hint carrying a random word
and expects the demo's home page to show that word (≤ 3 h; usage-limit pauses extend it). Its database
`code0_3e_real_test` is recreated by the test.

`test_iterate.py` spends one build: it seeds a finished parent (the hand-written
`tests/fixtures/mvp_fastapi/` app as a one-commit repo, no `spec/`), asks for "an endpoint GET /api/ping
that returns JSON {"pong": "<random word>"} and show that word on the home page", and waits (≤ 3 h) for
revision 2 to succeed. It checks the new demo's `/api/ping` and home page, that the parent's demo has no
`/api/ping`, the revision's zip (original app module + `spec/roadmap.md`), that the parent's commit is
in the revision's history, and that the worker ran without DB env and with `CODE0_STORAGE=service`. Its
database `code0_4g_real_test` is recreated by the test.

`test_real_build_iterate.py` spends two builds (about 10 min when quota is free; up to 3 h per build,
usage-limit pauses extend it). The parent is built by code0 itself from a seeded brief (a FastAPI page
with a counter, no intake), then one change request ("Add GET /api/word returning JSON {"word": "<random
word>"} and show the word on the home page") runs as revision 2. It checks the lineage, the new demo's
`/api/word` and home page, that the parent's demo has no `/api/word`, that the parent's HEAD is in the
revision's history, a `claude_call kind=iterate` log line, and B3 for both workers. Its database
`code0_real_build_iter_test` is recreated by the test.

`test_real_repo_change.py` spends two sessions (plan, change): a repo change on `tests/fixtures/repo_pyapp`
served as `acme-org/greeter` by the fake GitHub, through the fake Zer0 exchange. It approves the plan and
expects a **non-draft** pull request with passing tests, the heading changed on branch `code0/<id>`, `main`
untouched, exactly one pushed ref, no GitHub or Zer0 secret in the worker's env or anywhere on disk, and
the other team's viewer getting 404. Its database `code0_r3_real_test` is recreated by the test.

`test_real_ask_code.py` spends one short session: a linked `acme` viewer asks `ask_code` about the fixture repo
(`acme-org/greeter` on the fake GitHub, through the fake Zer0 exchange) and expects an answer naming `greet/app.py`
and `Hello, Ada`, a `/blob/<sha>/` link, no GitHub or code0 secret in the worker's environment, one `claude_call`
of kind `ask`, and nothing in storage outside `asks/<id>/`. Its database `code0_r4_real_test` is recreated by the test.

Tests never read `.env`; they need the `code0_test` database (its name must end in `_test` — the
suite drops and recreates its `public` schema).

## Deploy (Google Cloud)

code0 runs at **https://code0.smalltech.in**. Terraform (`smallTechOrg/infra`,
`gcp/ai-agent-boilerplate0/product_code0.tf`) owns every GCP resource: the services `code0` and
`code0-demos`, the jobs `code0-worker` and `code0-migrate`, the bucket, the Artifact Registry repo, the
service accounts, IAM, secret containers, the `code0-tick` scheduler job and the domain mapping.
`deploy/deploy.sh` only builds the image and rolls it out (`gcloud run services|jobs update`, then the
migrate job and a read-only verify); it never creates anything. In production a page request on the
run.app host is redirected (302) to the custom domain. Runbook, human-only steps (Claude token, Zer0
client registration), rollback: [`deploy/README.md`](deploy/README.md).

```sh
deploy/deploy.sh            # dry run (default): prints every command, runs none (0 gcloud calls)
deploy/deploy.sh --apply    # image migrate job demos service verify (PENDING-DEPLOY: needs the infra PR applied)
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
Added in Phase 4: `builds/iterate.py` + `worker/iterate.py` + `prompts/iterate.md` (revisions),
`builds/internal_routes.py` + `builds/worker_ops.py` + `worker/api.py` (the worker's internal API, B3),
`export/` (GitHub export + Download repo), `tenants/` (team Claude logins), `zer0/` (the MCP surface),
`web/static/settings.*` (the Settings page).
See `spec/architecture.md` → Layout.
