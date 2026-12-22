# API Contract — code0

Two origins from Phase 5: the **service** (`http://localhost:8001` locally; `CODE0_PUBLIC_URL`) serves
everything below except the demos, which are served only by the **demos app** on its own origin
(`CODE0_DEMOS_URL`; locally `http://127.0.0.1:8002`) — section "Demos". The service refuses cross-site
browser calls to `/api/*`, `/internal/*` and non-GET `/auth/*` (403 `forbidden`, "Origin guard" below).
JSON bodies; errors use the envelope in
`spec/architecture.md` → Conventions. Auth columns: `public` (no session), `viewer`/`editor` (code0
session cookie with at least that role; missing session → 401 `unauthenticated`, low role → 403
`forbidden`), `admin` (Phase 4: role `admin`), `bridge` (`Authorization: Bearer <per-build token>`).
Every state-changing browser request (POST, PUT, DELETE) needs header `X-CSRF-Token` = the session's
CSRF token (403 `csrf` otherwise).

**Request body cap (app-wide):** a request body over 1 MiB on any path under `/api/`, `/auth/` or
`/internal/` → 413 `payload_too_large` ("That request is too large."), before any route runs. A
`Content-Length` over the cap is refused without reading the body; a body without a usable
`Content-Length` (chunked) is read at most 1 MiB + 1 byte, then refused or replayed to the route.
`/apps/` (the demo proxy) and the HTML pages are not capped (`BodySizeLimitMiddleware`,
`BODY_CAP_PREFIXES` in `main.py`). Phase 4 (4B): `/internal/blob/` is exempt
(`BODY_CAP_EXEMPT_PREFIXES`) — `PUT /internal/blob/{key:path}` carries multi-MB log chunks and
checkpoint bundles and enforces its own 2 GiB per-object cap (that route below); `/mcp` (4F) is
outside these prefixes and caps its own body at 256 KiB.

## Health

| Method | Path | Auth | Response |
|---|---|---|---|
| GET | `/health` (alias `/healthz`; Cloud Run reserves `/healthz`, so probe `/health` when deployed) | public | `{"ok": true, "db": "ok"\|"error", "claude_bin": bool}` (503 if db error). Round 2 R4 (R4-C, zer0 agent-standard §4) adds `"status": "ok"\|"error"` (`error` exactly when 503) and `"version": <CODE0_VERSION, else "dev">`; the old keys stay |

## Auth (slice 1A)

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| GET | `/login` | public | renders the landing page (Round 2 R1; same as signed-out `/`): "Sign in with Zer0" and, when enabled, the dev sign-in box; honours `?next=` (path-only) and the known `?error=` codes. (Before R1: a small sign-in card served by 1F.) |
| GET | `/auth/zer0/start?next=/path` | public | builds state, nonce, PKCE verifier; stores them in a signed, HttpOnly, 10-min cookie `code0_login`; 302 to Zer0 `authorization_endpoint` with `tenant=CODE0_ZER0_TENANT` (Round 2 R2: **no** `tenant` parameter — Zer0 uses the person's only tenant or shows its chooser) |
| GET | `/auth/zer0/callback?code&state` | public | verifies state cookie, exchanges code (client_secret_basic), verifies ID token (spec/capabilities/sign-in.md), upserts user, (Round 2 R3) exchanges the ID token for the person's Zer0 delegation and stores it encrypted (`github.delegations.exchange_at_sign_in` — never blocks the sign-in; outbound contract below), creates session, sets `code0_session` (HttpOnly, SameSite=Lax, Secure unless local; Phase 5: 12 h lifetime), 302 to `next` (path-only) or `/`. Error → 403 HTML page with plain reason. Round 2 R2: the user and session are in the ID token's `tenant` (a valid slug, else "This sign-in could not be verified. Try again."; no role → "You don't have access to code0 in <tenant>. Ask a Zer0 admin.") |
| GET | `/auth/dev` | public, only if dev login enabled (else 404) | dev form: email, name, role (Round 2 R2: + optional tenant) |
| POST | `/auth/dev` | same | form fields `email, name, role` → user `dev:<email>`, session, 302 `/`. Round 2 R2: optional `tenant` — empty → `CODE0_ZER0_TENANT`; else a valid slug (`^[a-z0-9][a-z0-9-]{1,30}$`) or 422 `validation` "Enter a team id: 2–31 lowercase letters, digits or dashes, starting with a letter or digit." (`detail.field = "tenant"`); the user is `dev:<email>` in that tenant |
| POST | `/auth/logout` | viewer | deletes session, clears cookie, 302 `/login` |
| GET | `/api/me` | viewer | `{"user": {"id","email","name","picture"}, "tenant", "role", "csrf_token", "dev": bool}`; Phase 3 adds `"prefs": {"notify_default": bool}`, `"notify_available": bool` (false when `CODE0_NOTIFIER=none`). Round 2 R2 adds `"owner_tenant": bool` (the session's tenant is `CODE0_ZER0_TENANT`) and `"claude_login": {"source": "tenant"\|"owner"\|"none", "shared": bool}` (`claude.policy.describe`: `tenant` = the team has its own saved login; `shared` = it builds on smallTech's owner login together with other teams) |

## Builds (slices 1C and 1D)

Build summary object (`BuildSummary`):
```
{id, title|null, idea_excerpt (≤120), status, stage|null, scope, created_by:{name,email},
 created_at, queued_at, started_at, finished_at, paused_seconds, paused_until|null,
 queue_position|null, needs_you: bool, demo_url|null ("<CODE0_DEMOS_URL>/apps/<id>/" when demo_status=ready)}
```
Phase 5: `demo_url`, `partial_demo_url` and `partial_demo.url` are **absolute** URLs on the demos origin,
`<CODE0_DEMOS_URL>/apps/<id>/` (`demos/urls.py`); so are the `demo_url` in Zer0 notifications and the MCP
tools. The `demo_ready` and `done` events' `detail.url` stays the path `/apps/<id>/`.
Build detail (`BuildDetail`) = summary + `{idea, brief, phase1_path, assumptions, failure_kind,
failure_reason, output_tail (failed only), result_summary, last_seq, cards: [Card], timers: Timers}`.
`Card = {id, source, round, ack, context, questions, status, answers, answered_by:{name}|null,
deadline_at, created_at, answered_at, error}` — `context` is the agent's reason on build cards and
always `null` on intake cards (their stored context is the internal `usage_limit:<n>` retry marker). `Timers = {total_s, active_s, paused_s, stages:
[{stage, started_at, ended_at|null, seconds}]}` computed by `builds/timers.py` from stage/paused events.

Phase 3 additions (slice 3A serialises them; defaults shown):
- BuildSummary + `{notify: false, retry_count: 0, partial_demo_url: null}`.
- BuildDetail + `{answer_timeout_min: <effective minutes>, answer_timeout_custom: bool, notify: false,
  retry_count: 0, max_retries: 3, can_retry: bool (failed ∧ retry_count < max), hints: [{hint, by_name,
  at, failure_kind, failure_reason}], partial_demo: null | {url: "<CODE0_DEMOS_URL>/apps/<id>/", sha, subject}}` (absolute since Phase 5, above).
  `partial_demo` comes from `demos.partial.describe()` (spec/data.md → "Partial demo").

Phase 4 additions (slice 4A):
- BuildSummary + `{revision: 1, root_build_id, parent_build_id: null, origin: "web"}`.
- BuildDetail + `{change_request: null, lineage: [{id, revision, change_request, status, created_at,
  created_by:{name}}] (oldest first, the whole lineage incl. this one), latest_revision_id,
  can_iterate: bool, exports: [{id, status, repo_full_name, repo_url, pushed_sha, error, created_at}]
  (this lineage, newest first, ≤ 5), github_available: bool, download_url: "/api/builds/<id>/download.zip" | null}`.

| Method | Path | Auth | Slice | Behaviour |
|---|---|---|---|---|
| POST | `/api/builds` | editor | 1C (3A, 4C) | body `{idea: str, scope?: "phase1"\|"full", skip_intake?: bool, notify?: bool, answer_timeout_min?: 5\|15\|30\|60\|120\|240\|480\|null}` → 201 `BuildDetail` (status `intake`); the first round runs on the intake executor (`intake.loop.submit`; Phase 5 — no `BackgroundTasks`). 422 `validation` on bad idea length or a timeout outside the list. `notify` defaults to the user's `notify_default` and is stored back as the new default (3A). 409 `conflict` "No Claude login for this team yet — a code0 admin can add one in Settings." when the tenant has no Claude credentials; 503 `unavailable` when the credential store can't be read (4C) |
| POST | `/api/builds/{id}/intake/retry` | editor | 1C | re-runs the round whose card is in `error` → 202 |
| GET | `/api/builds?status=&limit=50` | viewer | 1D | `{"builds": [BuildSummary]}` newest first, tenant-scoped |
| GET | `/api/builds/{id}` | viewer | 1D | `BuildDetail`; 404 `not_found` (other tenant also 404) |
| GET | `/api/builds/{id}/events?since=N` | viewer | 1D | `text/event-stream`. Replays events with `seq > max(N, Last-Event-ID)` then streams new ones (DB poll every 1 s). Each: `id: <seq>`, `event: highlight`, `data: {seq, kind, title, detail, created_at}`. `: ping` comment every 15 s. Closes 5 s after a terminal status event (or 5 s after replay when the build is already terminal). A finished build with nothing newer than N → `204 No Content` (stops EventSource reconnecting). Phase 5: every stream ends after 10 min (EventSource reconnects with `Last-Event-ID`); the session is re-checked every 60 s (expired, below viewer, other tenant → the stream ends); a user's 5th open stream closes their oldest; over `CODE0_SSE_MAX` (150) open streams per process → 503 `unavailable`, `Retry-After: 30` |
| POST | `/api/builds/{id}/questions/{card_id}/answer` | editor | 1D | body `{answers: [{question_id, selected: [label], other?: str}]}` or `{let_code0_decide: true}` → 200 `Card`. Labels must exist; ≥1 selection or `other` per question (422 otherwise); card not pending → 409 `conflict`. Works for intake and build cards (marks `answered`/`assumed`, writes highlight, build `waiting`→`running` for build cards) |
| POST | `/api/builds/{id}/cancel` | editor | 1D | intake/queued — and (Phase 5) a `paused` build parked with no worker (`parked_at` set) → `cancelled` at once, 200 BuildDetail; running/waiting/paused with a worker → `cancel_requested=true`, 202 BuildDetail (repeat requests are idempotent); already terminal → 409 `conflict` |
| GET | `/api/claude/status` | viewer | 1D (R2-D) | `{state, resets_at, message}` for the session's tenant. Round 2 R2: the state of the session tenant's **Claude login pool** (`claude_pool_status`; the shared `owner` pool for every team without its own login) + `login: "tenant"\|"owner"\|"none"` and `shared: bool` (as in `/api/me`); `login: "none"` → `{state: "ok", resets_at: null, message: ""}` |

**Round 2 R2 — tenant isolation (every row above).** Every `/api/builds/{id}…` route (and the Phase 3/4
ones below) loads the build with `auth.scope.load_build(session tenant, id)`: another tenant's build answers
**404 `not_found` "Build not found."**, byte-for-byte the same as an unknown id, before any Claude-login,
storage or CLI work. `queue_position` is the place in the build's **login pool** (the shared owner pool
counts other teams' queued builds — a number only). Creating, iterating and retrying check
`claude.policy.require_login(tenant, kind)`: a team without its own login is **allowed** on the owner login
(Round 2 R2 replaces the Phase 4 "No Claude login for this team yet" 409 for such teams); 409 `conflict`
now means either no owner login at all (`detail.reason = "no_claude_login"`, the same sentence) or a policy
refusal (`detail.reason = "claude_login_refused"`, the policy's sentence — none in R2's default policy).

## Phase 3 — away mode + recovery

| Method | Path | Auth | Slice | Behaviour |
|---|---|---|---|---|
| PUT | `/api/me/prefs` | viewer | 3B | body `{notify_default: bool}` → 200 `{prefs}` |
| POST | `/api/builds/{id}/notify` | editor | 3B | body `{enabled: bool}` → 200 `{notify}`. Only the build's creator or an admin (else 403 `forbidden`: notifications go to the creator). Switching on sets `notify_cursor = last_seq` (no notifications for earlier events). Allowed in any status |
| POST | `/api/builds/{id}/retry` | editor | 3D (4C, 4E) | body `{hint: str}` (3–2000 chars after trimming; `<user_text>` tags stripped with the shared `usertext.strip_user_tags`, spec/agent.md §4.7) → 202 `BuildDetail` (status `queued`). 409 `conflict`, checked in this order: (Phase 4) the tenant has no Claude login ("No Claude login for this team yet…"); another revision of the same lineage is not terminal yet ("Another revision of this build is still running: <id>", `detail.reason = "lineage_busy"` — iterate's lineage rule and lock); (Phase 5, L2, failed builds only) it is not its lineage's latest revision ("Retry the latest revision: <id>", `detail.reason = "not_latest"`); then the build is not `failed` ("Only a failed build can be retried") or `retry_count ≥ CODE0_MAX_RETRIES` ("This build has used its 3 retries — start a new build"); 422 `validation` on the hint — a raw hint longer than 8000 chars (4 × 2000) gets the same 422 before any cleaning and before the build row is locked. Effects: spec/data.md → Build lifecycle (retry back-edge) |

`GET /apps/{id}/…` (1E, extended by 3C; Phase 5: on the demos origin): a `failed` build — or one being
retried and not yet terminal — whose events contain a gated commit serves that commit (partial demo)
through the same on-demand start/proxy; without one, the "No demo for this build" page (404). A
`succeeded` build serves `main`.

## Phase 4 — iterate, export, tenant settings

| Method | Path | Auth | Slice | Behaviour |
|---|---|---|---|---|
| POST | `/api/builds/{id}/iterate` | editor | 4D | body `{request: str}` (3–4000 chars after trimming and `usertext.strip_user_tags`, as for the retry hint; a raw request over 4 × 4000 chars → 422 before any cleaning) → 201 `BuildDetail` of the **new** revision (status `queued`). 409 `conflict`, checked in this order: the tenant has no Claude login (before any lock or write); build not terminal; not the lineage's latest revision ("Iterate on the latest revision: <id>"); another revision of the lineage still running ("Another revision of this build is still running: <id>"); no code ("This build has no code to change yet." — Phase 5, H2: a build's code is its `repo.bundle`, else, for a revision, its `base.bundle`; spec/architecture.md → "A revision's code"). The unique `(root_build_id, revision)` constraint backstops a race → 409 "Another change to this build was just started — reload the page." A storage error while checking or copying the bundle → 503 (code `internal`, "code0 couldn't copy this build's code…"; the transaction rolls back, no revision row is left). The service copies the parent's code (`builds/<id>/repo.bundle`, or its `base.bundle` when it has no commit of its own) → `builds/<new>/base.bundle` before answering. The revision copies the parent's title/brief/phase1_path/assumptions/scope/answer timeout (brief falls back to the parent's `idea` when the parent has none) and takes the requester's `notify_default` as its `notify` without writing it back |
| GET | `/api/builds/{id}/download.zip` | viewer | 4E | `application/zip`, `Content-Disposition: attachment; filename="<slug>-r<revision>.zip"`: the working tree of the build's HEAD (`main`) under `<slug>/` — the content `git archive --format=zip --prefix=<slug>/ HEAD` would give, but built by code0 from git objects (spec/architecture.md → "GitHub export and download"): only regular files; symlinks, submodules, unsafe paths, any `.git` part and the top-level `.code0/` are left out. 404 `not_found` without code (Phase 5: a revision with no commit of its own downloads its `base.bundle`); 409 `conflict` "This repo is too big to download here." over 512 MiB uncompressed or 50 000 files (checked before a byte is streamed), or for a snapshot whose tree can't be listed; 503 `unavailable` when 4 downloads already run in this process ("Too many downloads are running right now. Try again in a minute."), storage can't be read, or the bundle can't be cloned |
| POST | `/api/builds/{id}/export/github` | editor | 4E (R2-C) | body `{}` → 202 `{export: {id, status: "pending", repo_full_name, repo_url, pushed_sha, error, created_at, finished_at}}` (the full export object); runs in the background (spec/architecture.md → "GitHub export"). Round 2 R2: for any tenant other than `CODE0_ZER0_TENANT` → 409 `conflict` "GitHub export for your team comes with GitHub via Zer0. Download the code instead." (`detail.reason = "export_owner_only"`), checked first after the tenant 404 (and `BuildDetail.github_available` is `false` for those tenants). 409 `conflict`: `CODE0_GITHUB_TOKEN` unset ("GitHub export isn't set up yet."), not terminal / no bundle, a newer revision of the lineage already pushed ("A newer revision is already on GitHub."), or an export of this lineage already pending/running (after stale ones — > 15 min — are expired). 503 `unavailable` when storage can't be read |
| GET | `/api/builds/{id}/exports/{export_id}` | viewer | 4E | `{id, status, repo_full_name, repo_url, pushed_sha, error, created_at, finished_at}`; `{id}` may be any build of the export's lineage (else 404). Expires the lineage's stale (> 15 min) pending/running exports first |
| GET | `/api/tenant/claude` | admin | 4C (R2-E) | `{store: "env"\|"db"\|"secretmanager", source: "tenant"\|"owner"\|"none", updated_at, updated_by:{name}\|null, check: {ok, at, message}\|null, problem: str\|null}` for the session's tenant. `problem` is a plain sentence when the store can't be read (e.g. a wrong credentials key) — the page still renders. Never the token. Round 2 R2 adds `shared: bool` (the team builds on smallTech's owner login with other teams) and `default_for_others: bool` (this is the owner tenant: its login is the default for every team without its own); `source` is `tenant` whenever the team has its own saved login (the owner tenant too), else the policy's `owner` / `none` |
| PUT | `/api/tenant/claude` | admin | 4C (R2-E) | body `{token: str}` (trimmed, then 20–1000 chars, no whitespace) → 200 (same shape as GET). Stored per spec/architecture.md → "Tenant Claude logins"; the provider cache is invalidated; the last "Test login" result is cleared. 409 `conflict` when the Secret Manager secret for the tenant can't be created (below; before R2: when it did not exist, "Ask the operator to provision the tenant's secret.") or the store is `env` (nothing to save); 503 `unavailable` when the store fails. Round 2 R2: any tenant's admin; with `secretmanager` a missing `code0-claude-token-<tenant>` is **created** first; only a refused creation (a 403 on the create, or on the first version add to a missing secret) answers 409 "code0 can't create this team's secret yet — ask the code0 operator to allow it." (`detail.reason = "missing_secret"`). The team's next builds and intake rounds run on its own login and its own build slot |
| DELETE | `/api/tenant/claude` | admin | 4C (R2-E) | removes the tenant's token → 200 (same shape; `source` falls back to `owner` for any team while an owner login exists, `none` only when there is no owner login — Round 2 R2; before R2: `owner` for the home tenant, else `none`); clears the last "Test login" result. 409 with the `env` store; 503 `unavailable` when the store fails. Round 2 R2: every tenant falls back to `owner` (`shared: true` for non-owner tenants) while an owner login exists; builds already dispatched keep the login they started on |
| POST | `/api/tenant/claude/check` | admin | 4C (R2-D) | one real `claude -p "Reply with exactly: OK"` (kind `credential_check`, the intake argv `cli.intake_argv` — no tools — 60 s) with the tenant's credential env → 200 `{ok, message}` (message: "Claude login works" / the `auth` failure sentence / "Claude didn't answer"). Recorded in `tenant_settings`. No login at all (source `none`) → 409 "No Claude login for this team yet…" without any CLI call; store failure → 503 `unavailable`. At most one per tenant per 60 s (429-style 409 `conflict` "Try again in a minute."). Round 2 R2: decided by `require_login(tenant, "check")` — a team on the shared owner login → 409 "Test login checks your team's own Claude login. Your team uses smallTech's shared login." (`detail.reason = "claude_login_refused"`) without any CLI call — only while an owner login exists; with none, such a team gets the "No Claude login for this team yet…" 409 (`no_claude_login`); the owner tenant tests the owner login |

Pages (4G): `/settings` — admin (others: 403 HTML page "Only code0 admins can change settings").

**Round 2 R3 changes to the rows above:** `POST /api/builds/{id}/export/github` — the owner-only 409 is
**gone**; every team exports into its own org with a token borrowed from Zer0 for the session user; the
"`CODE0_GITHUB_TOKEN` unset" 409 becomes the GitHub access errors below (checked first after the tenant 404,
before any row is written); `BuildDetail.github_available` = `github.access.available_hint(session user)`
(no network). For a `kind = 'repo_change'` build, `retry`, `iterate` and `export/github` answer 409 `conflict`
with `detail.reason = "repo_change"` ("Hint & retry isn't available for repo changes yet — start a new
change." / "Repo changes can't be iterated — start a new change on the repo." / "This is a change to an
existing repo — its code is in the pull request."), and `download.zip` answers 409 (same reason, "Repo changes
have no download — the code is on GitHub.").

## Round 2 R3 — GitHub via Zer0 and repo changes

**GitHub access errors** (any route that borrows a token; `detail.reason` = `github_<reason>`; `detail.zer0`
= Zer0's own sentence when it gave one, else absent):

| reason | status | message |
|---|---|---|
| `not_configured` | 409 | "GitHub via Zer0 isn't set up for this code0 yet." (no `CODE0_ZER0_ISSUER` / client secret) |
| `no_delegation` | 409 | "Sign out and sign in again so code0 can use GitHub for you." (no stored delegation, expired, or Zer0 `invalid_grant`) |
| `not_connected` | 409 | "Connect GitHub for your team in Zer0 first." (Zer0 `invalid_target`: no connection, no link or link disabled) |
| `scope` | 409 | "Your team's Zer0 admin needs to allow this for code0 on GitHub." (Zer0 `invalid_scope`: scope not ticked, or the person is not an editor of code0) |
| `unavailable` | 503 | "GitHub or Zer0 is unavailable right now. Try again in a minute." |
| `refused` | 409 | "code0 couldn't get GitHub access for you." |

Build objects (Round 2 R3):
- BuildSummary + `{kind: "mvp" | "repo_change", repo: null | {full_name, state, pr?: {number, url, draft}}}` (`pr`
  only once a pull request exists — the builds list links to it; `needs_you` is also true for a build in
  `awaiting_approval`; `demo_url` is always null for repo changes).
- BuildDetail + `{repo_change: null | RepoChange}` where
  ```
  RepoChange = {repo_full_name, repo_url, base_branch, base_sha, branch, request,
    state: "planning"|"awaiting_approval"|"working"|"testing"|"publishing"|"pr_open"|"failed"|"cancelled",
    plan: RepoPlan | null, plan_version, plan_mock_url: str | null, plan_note: str | null,
    detected_test: {command, rule} | null,
    feedback: [{text, by_name, at, plan_version}], revisions_left: 0..3,
    approved_by: {name} | null, approved_at, approved_plan_version,
    can_approve: bool,               # editor ∧ state awaiting_approval
    tests: TestRun | null, summary: str | null, risks: [str],
    shots: [{label, path, before_url, after_url}], shots_note: str | null,
    pr: {number, url, draft, state: "open"} | null,   # state is as opened; code0 doesn't track merge/close
    preview_url, ci: {...} | null, watch_note,
    publish_error: str | null, can_publish: bool,     # editor ∧ state publishing (a click while a publish runs returns the current state)
    watching: bool}                                   # a PR exists and the CI / preview watcher still has a look to take
  ```
  `RepoPlan` and `TestRun` exactly as spec/agent.md §4.11 (the plan's `mock_html` is **never** returned — only
  `plan_mock_url`). Every `*_url` of a picture is absolute on `CODE0_PUBLIC_URL`: `/shots/<id>/<shots_key>/<name>`.

| Method | Path | Auth | Slice | Behaviour |
|---|---|---|---|---|
| GET | `/api/github/status` | viewer | R3-C | `{available: bool, source: "zer0"\|"pat", account: str\|null, reason: null\|<GitHub access reason>, message: str\|null, zer0_message: str\|null}` for the **session user** in the session tenant: one `github:read` borrow (cached 60 s per user). Never a token. Always 200 (problems are in `reason`/`message`) |
| GET | `/api/github/repos?q=` | editor | R3-C | `{account, repos: [{full_name, name, private, description (≤ 200), default_branch, pushed_at, html_url}], total}` — the repos Zer0's App installation on the team's org can see (`GET /installation/repositories`, ≤ 10 pages of 100), archived ones left out, `q` (≤ 100 chars) a case-insensitive substring of `full_name`, newest `pushed_at` first, ≤ 100 returned. GitHub access errors as above |
| POST | `/api/changes` | editor | R3-E | body `{repo: "owner/name", request: str, notify?: bool}`. `repo` must match `^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$` (else 422 `validation`, `detail.field "repo"`); `request` 10–4000 chars after trimming and `usertext.strip_user_tags` (a raw request over 16 000 chars → 422 before any cleaning). Order of checks: validation → `claude.policy.require_login(tenant, "repo")` (409 as for builds) → ≤ 5 unfinished repo changes in the tenant (409 `conflict` "Your team already has 5 repo changes in progress — finish or cancel one first.", `detail.reason "too_many_changes"`) → borrow `github:read` for the session user (errors above) → `GET /repos/{repo}`: 404, or `owner` ≠ the token's `github_account` → **404 `not_found` "Repo not found in your team's GitHub."**; archived → 409 `repo_archived` "This repository is archived."; `size == 0` → 409 `repo_empty` "This repository is empty — there is nothing to change yet."; `size` over `CODE0_REPO_MAX_MB` → 409 `repo_too_big` "This repository is too big for code0 (over <CODE0_REPO_MAX_MB> MB)." (default 500) → the clone into `builds/<new id>/base.bundle` (spec/architecture.md → "Service-side clone"; ≤ 150 s, inside this request; a third concurrent clone → 503 "code0 is copying other repositories right now. Try again in a minute."; a clone/storage failure → 503 `unavailable` "code0 couldn't copy the repository. Try again in a minute.", nothing kept) → one transaction: `builds` row (`kind repo_change`, status `queued`, `notify` = body or the user's `notify_default`, stored back as the default) + `repo_changes` row + `queued` status event "Queued — code0 will read the repository and write a plan" → 201 `BuildDetail` |
| POST | `/api/builds/{id}/plan/approve` | editor | R3-E | body `{plan_version: int}` → 202 `BuildDetail` (status `queued`, state `working`). 404 for another tenant / unknown id (R2 rule) and for a non-repo-change build ("Build not found."); 409 `conflict`, in order: not `awaiting_approval` ("This plan isn't waiting for approval.", `detail.reason "not_awaiting"`); `plan_version` ≠ the stored one ("The plan changed — reload the page to see the new one.", `detail.reason "plan_changed"`); `require_login(tenant, "repo")`; a `github:code.write` borrow for the approver fails (GitHub access errors). Effects: `approved_by/at`, `approved_plan_version`, `acting_user_id` = the approver, `next_session = change`, event `approved`, `awaiting_approval → queued`, dispatch nudge |
| POST | `/api/builds/{id}/plan/revise` | editor | R3-E | body `{feedback: str}` (3–2000 chars after trimming and `strip_user_tags`; raw > 8000 → 422) → 202 `BuildDetail` (state `planning`). 409: not `awaiting_approval`; 3 revisions used ("This plan has been revised 3 times — approve it or start a new change.", `detail.reason "revisions_used"`); `require_login`. Effects: feedback appended, event `plan_revision`, `next_session = plan`, `→ queued` |
| POST | `/api/builds/{id}/publish` | editor | R3-G | body `{}` — "Try again" for a stuck publish: only in `publishing` (else 409 "Nothing to publish."); runs `repo.publish.run_once(id, user_id=<session user>, budget_s=120)` **inside this request** with the clicker's delegation (who becomes `acting_user_id` when their borrow works; GitHub access errors as above) → 200 `BuildDetail` (now `succeeded`, or still `publishing` with `publish_error`); a publish already running → 200 with the current state |
| POST | `/api/builds/{id}/cancel` | editor | (R3-E) | unchanged route; additionally `awaiting_approval` and `publishing` → `cancelled` at once (200; a publish in flight stops before opening the PR — a branch already pushed stays on GitHub; if the cancel lands after the PR opened, the PR is recorded on the change and a note event says "Pull request #N was opened before the cancel landed — close it on GitHub if unwanted.") |

**Public screenshots** (R3-G; not under `/api/`, no session, no origin guard): `GET
/shots/{build_id}/{key}/{name}` → `image/png` (spec/architecture.md → "Screenshots and the mock"); any miss → 404
plain page, identical for every reason.

**Internal (R3; bridge token of the build; 409 unless the build holds its slot — `running`/`waiting`):**

| Method | Path | Behaviour |
|---|---|---|
| POST | `/internal/builds/{id}/repo-plan` | (R3-E) body `{plan: RepoPlan, detected_test: {command, rule}, mock_key: "builds/<id>/shots/mock-<v>.png" \| null, mock_note: str \| null}` (≤ 1 MiB). Only for a `repo_change` build whose `next_session = plan` (else 409). The service re-validates `plan` (422 `validation` with the error list — the worker treats it as its repair round), checks `mock_key` is `mock-<plan_version+1>.png` under the build's own prefix and exists (else stores `plan_mock_key = null` with note "The mock picture was missing."), stores the plan (`plan_version + 1`), writes the `needs_you` event `{plan: true, plan_version}`, transitions `running → awaiting_approval` (retires the token, frees the slot) → 200 `{plan_version}`. The worker then calls `/finished` (retired token) |
| POST | `/internal/builds/{id}/repo-result` | (R3-F) body `{result: RepoResult}`. Only for a `repo_change` build whose `next_session = change`. `result.head_sha` must equal the build's last checkpoint head (`POST …/checkpoint`) — else 409 "The work wasn't saved yet." (the worker re-uploads and retries); shot keys must be `builds/<id>/shots/{before,after}-<n>.png` and exist (missing ones dropped, `shots_note` says so). Stores `result`, cancels pending build cards, transitions `running`/`waiting → publishing` (retires the token, frees the slot), sets `next_publish_at = now` → 200 `{}`. The worker then calls `/finished` with a 300 s timeout, during which the service runs the first publish. **Header `X-Code0-Result-Key`** (the per-claim key from the claim response's `result_key`; HMAC of the session secret over the build id and the claim's bridge-token hash; held in the worker's memory only) is required besides the bearer token — wrong or missing → 401, nothing changes. A build with `cancel_requested` is **cancelled, never published**: 409 `conflict`, `detail.reason "cancelled"` (the worker treats it as the build having ended) |
| POST | `/internal/builds/{id}/finished` | unchanged contract; Round 2 R3: for a `publishing` build it first runs `repo.publish.run_once(id, budget_s=240)` (errors are recorded on the change, never in the response), then the dispatcher and the notify sweep as before; the retired token is accepted for 1 h after `finished_at`, and for a build parked in `awaiting_approval` / `publishing` (no `finished_at`) for 1 h after its status change |
| POST | `/internal/builds/{id}/claim` | Round 2 R3: `WorkerBuild` + `{kind, result_key (repo changes only; see repo-result), repo_change: null \| {session: "plan"\|"change", repo_full_name, base_branch, base_sha, branch, request, feedback: [str], plan: RepoPlan \| null (the approved version, change sessions only), plan_version, test_command: str \| null, previous_plan_summary?: str}}` (`previous_plan_summary` only for a plan session that revises an earlier plan); `config` + `{repo_plan_max_min: 30}`. Claude env, token and every other field unchanged |
| POST | `/internal/builds/{id}/transition` | Round 2 R3: `{to: "succeeded"}` from a `repo_change` build → `{applied: false, status}` (a repo change succeeds only by publishing); every other `to` unchanged |

## Zer0 MCP surface (slice 4F)

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| POST, GET | `/mcp` | `Authorization: Bearer <CODE0_MCP_TOKEN>` (service auth, constant-time compare; wrong/missing → HTTP 401) **and** `X-Zer0-Identity` per call (zer0 `spec/identity.md` §A) | MCP Streamable HTTP, stateless, JSON responses (what Zer0's `McpClient` speaks). `CODE0_MCP_TOKEN` unset → 404. Body over 256 KiB → 413 `payload_too_large`. Identity failures are **tool results** with `isError: true` and a plain reason, never JSON-RPC errors; `tools/list` is unfiltered |

Tools (all scoped to the identity's tenant, which must equal `CODE0_ZER0_TENANT`; Round 2 R2: any valid
tenant slug — `list_builds` / `get_build` see only that tenant's builds, another tenant's id is "No such
build." like an unknown one, and `start_build` creates the build in that tenant on its Claude login pool,
refused only by `require_login(tenant, "mcp")`). **Round 2 R4** adds five tools, changes `list_builds`, makes
`get_build` an alias of `get_status` and includes repo changes everywhere — next section; the rows below are the
Phase 4 / R2 contract):

| Tool | Role | Annotations | Input | Result (text: one human sentence + a JSON block) |
|---|---|---|---|---|
| `list_builds` | viewer | `readOnlyHint: true` | `{status?: "active"\|"succeeded"\|"failed"\|"all" = "all", mine?: bool = false, limit?: 1–20 = 10}` | `[{id, title, status, stage, revision, created_by, created_at, url, demo_url}]` newest first; `created_by` is the creator's **name** only (never an email); `failed` = status `failed` only (cancelled builds show under `all`); `mine` = created by the identity's (`tenant`, `sub`) |
| `get_build` | viewer | `readOnlyHint: true` | `{build_id}` | `{id, title, status, stage, needs_you, queue_position, timers:{total_s, active_s}, failure_reason, url, demo_url, partial_demo_url}`; unknown id → isError "No such build" |
| `start_build` | editor | none (Zer0 asks the person to confirm) | `{idea: 10–4000 chars, scope?: "phase1"\|"full" = "phase1"}` | `{build_id, url, status}`. Always "Just build it" (no intake rounds in Slack), `notify = true`, `origin = "mcp"`; the person's `notify_default` is not changed. Refused (isError), in this order, for `linked: false` identities ("Link your Slack account to Zer0 first — Zer0 sent you a one-time link." — a missing `linked` claim means unlinked, and a `slack:` subject is never linked), below editor ("You need editor access to code0 to start builds. Ask a Zer0 admin."), bad arguments, a replayed `jti` ("That request was already used once. Ask Zer0 again."), or a tenant without a Claude login. The `jti` is consumed before the Claude-login check |

Refusal reasons for identity: missing header ("code0 needs to know who is asking — ask through Zer0"),
invalid/expired ("Your Zer0 identity couldn't be verified. Try again." — incl. an `aud` that is not
exactly the string `code0`, and an unknown `kid` when a refetch already ran in the last 10 s; Round 2 R2:
also a missing or invalid `tenant` claim, decision `invalid:bad_tenant`), wrong
tenant ("code0 here serves smalltech only" — **removed in Round 2 R2**), no role ("You don't have access to code0. Ask a Zer0
admin."; the role is `roles[0]` only). There is no legacy mode: code0 always behaves as
`REQUIRE_IDENTITY=true`, and with no issuer configured every tool call is refused ("code0's Zer0 link
isn't configured") and logged.

## Round 2 R4 — Zer0 MCP tools (slices R4-B, R4-C, R4-D)

Same endpoint, bearer, identity verification and refusal style as "Zer0 MCP surface" above (an identity
refusal is a tool result with `isError: true` and one plain sentence; a wrong bearer is HTTP 401). Every tool is
scoped to the identity's tenant and acts as the person keyed by (`tenant`, `sub`). Every result is one human
sentence + a JSON block in `content`, and the same data as `structuredContent`; refusals carry no
`structuredContent`. Design: spec/architecture.md → "Zer0 MCP (Round 2 R4)".

**Rules for every tool** (checked in this order; the first that fails is the result):
1. identity (above) → 2. `linked: true` for writes and for `ask_code` ("Link your Slack account to Zer0 first —
   Zer0 sent you a one-time link."; the Phase 4 `start_build` order) → 3. role (`viewer`+ for reads and
   `ask_code`, `editor`+ for writes) → 4.
   arguments: any argument the tool does not declare → "Unknown argument: <name>." (zer0 agent-standard §3), then
   the tool's own checks → 5. **`jti`** consumed for every write and for `ask_code` (a replay → "That request was
   already used once. Ask Zer0 again."; consumed before any later check, so a refused call can't be replayed) →
   6. the tool's checks below.
- Role refusals: viewer on `start_build` → "You need editor access to code0 to start builds. Ask a Zer0 admin."
  (unchanged); viewer on `start_repo_change` / `approve_repo_change` / `publish_repo_change` → "You need editor
  access to code0 to change repos. Ask a Zer0 admin."; no role → "You don't have access to code0. Ask a Zer0
  admin.".
- **GitHub for the person** (`start_repo_change`, `approve_repo_change`, `publish_repo_change`, `ask_code`): the
  person's stored delegation when it has > 10 min left, else this call's `X-Zer0-Identity` exchanged for a
  30-minute delegation (spec/architecture.md → "GitHub for a person on MCP"). GitHub access errors become these
  sentences (`<z>` = " Zer0 says: " + Zer0's own sentence, when it gave one):

  | reason | MCP sentence |
  |---|---|
  | `not_configured` | "GitHub via Zer0 isn't set up for this code0 yet." |
  | `no_delegation` | "code0 couldn't get GitHub access for you from Zer0. Ask again." |
  | `not_connected` | "Connect GitHub for your team in Zer0 first.<z>" |
  | `scope` | "Your team's Zer0 admin needs to allow this for code0 on GitHub.<z>" |
  | `unavailable` | "GitHub or Zer0 is unavailable right now. Try again in a minute." |
  | `refused` | "code0 couldn't get GitHub access for you." |
- An unexpected exception → "code0 hit an internal error. Try again in a minute." (logged `mcp_tool_failed`).
  This sentence, the `unavailable` one and a transport failure are the only outcomes Zer0 treats as "code0
  unavailable" (its fallback rule); everything else is a refusal Zer0 relays.
- `repo` arguments (`start_repo_change`, `ask_code`): `owner/name` matching R3's `POST /api/changes` pattern, or a
  bare `name` (`^[A-Za-z0-9._-]{1,100}$`) meaning `<the borrowed token's github_account>/<name>`; anything else →
  "Give the repo as owner/name, or just its name in your team's GitHub organisation.". A repo outside the
  team's org → "Repo not found in your team's GitHub." (no clone).
- Logs: one `event=auth` line per call (`sub`, `tenant`, `tool`, `decision`; `role` on allowed calls;
  `build_id` / `ask_id` when one was created or acted on). Never the identity token, a delegation or a GitHub
  token.

**Server `instructions`** (R4-C): "code0 builds apps from ideas, changes a team's GitHub repositories through
pull requests a person reviews, and answers questions about a repository's code. Every tool acts for the asking
person in their team."

| Tool | Role | Annotations | Input (`additionalProperties: false`) | Result `structuredContent` |
|---|---|---|---|---|
| `list_builds` (R4-C, changed) | viewer | `readOnlyHint: true` | `{status?: "active"\|"succeeded"\|"failed"\|"all" = "all", kind?: "all"\|"apps"\|"changes" = "all", mine?: bool = false, limit?: 1–50 = 20}` | `{builds: [{id, kind: "mvp"\|"repo_change", title, status, stage, state: <repo_change.state>\|null, repo: str\|null, revision, created_by, created_at, url, demo_url, pr_url}], total, truncated}` newest first; `total` = all matches; `truncated` = `total > len(builds)`; `limit` out of range → "limit must be a whole number from 1 to 50."; names only, never emails (unchanged); R3's "mvp only" filter is gone |
| `get_status` (R4-C; `a_` ids R4-D) | viewer | `readOnlyHint: true` | `{id: str ≤ 64}` — a build or change id (`b_…`) or a code question id (`a_…`) | by kind, below. Unknown id, another tenant's id → "No such build." (`b_…`); a question of another person or tenant, or unknown → "No such question." (`a_…`); any other shape → "No such build." |
| `get_build` (kept, alias) | viewer | `readOnlyHint: true` | `{build_id}` | exactly `get_status {id: build_id}` for `b_` ids (description says "Same as get_status; kept for older threads.") |
| `start_build` | editor | — | unchanged | unchanged |
| `start_repo_change` (R4-B) | editor | `readOnlyHint: false` | `{repo: str ≤ 140, request: str (10–4000 after trimming and strip_user_tags; raw > 16 000 → the length sentence)}` | `{change_id, url, status: "queued", state: "planning", repo}` |
| `approve_repo_change` (R4-B) | editor | `readOnlyHint: false` | `{change_id: str ≤ 64, plan_version: int ≥ 1}` | `{change_id, url, status: "queued", state: "working", approved_plan_version}` |
| `publish_repo_change` (R4-B) | editor | `readOnlyHint: false` | `{change_id: str ≤ 64}` | `{change_id, url, status, state, pr: {number, url, draft}\|null, publish_error: str\|null}` |
| `ask_code` (R4-D) | viewer | `readOnlyHint: true` | `{repo: str ≤ 140, question: str (5–2000 after trimming and strip_user_tags; a raw question over 8000 characters is refused before any cleaning with "Ask the question in 5–2000 characters.")}` | `{ask_id, repo, status: "answered"\|"queued"\|"running"\|"failed", answer: str\|null, files: [{path, line: int\|null, url}], base_sha, error: str\|null}` |

Tool descriptions (what Zer0's model reads — they decide routing; verbatim in `TOOL_SPECS`):
- `list_builds`: "List this team's code0 builds and repo changes, newest first: id, kind, title, status, who
  started it, when, and links to the code0 page, the demo and the pull request."
- `get_status`: "Show one code0 build, repo change or code question by its id (b_… or a_…): status, what it needs
  next, the plan of a change waiting for approval, and links to the code0 page, the demo, the pull request, the
  repo's preview and the answer."
- `start_repo_change`: "Change an existing GitHub repository of the asking person's team. code0 reads the repo
  and writes a plan; the person approves it in code0 or by asking Zer0 to approve it; then code0 makes the change
  on its own branch, runs the repo's tests and opens a pull request. It never pushes to the main branch and never
  merges. Give the repo as owner/name (or just its name) and the change in the person's words."
- `approve_repo_change`: "Approve the plan of a code0 repo change so code0 starts the work. Needs the change id and
  the plan_version from get_status: only the plan version the person saw is approved."
- `publish_repo_change`: "Open the pull request of a finished code0 repo change that is waiting to publish (for
  example when code0's GitHub access for the approver ran out)."
- `ask_code`: "Answer a question about the code in one of the team's GitHub repositories: what it does, how
  something works, where something is implemented. Read-only: code0 reads the default branch and answers with
  file references. Takes up to about three minutes; if it needs longer it returns an id to check with
  get_status."

**`get_status` results:**
- **Build** (`kind "mvp"`): R3's `get_build` fields `{id, title, status, stage, needs_you, queue_position, timers:
  {total_s, active_s}, failure_reason, url, demo_url, partial_demo_url}` + `{kind: "mvp", next_step}`. Sentence:
  "<title> is <status>." (+ " It needs someone to answer questions in code0." when a card is pending).
- **Change** (`kind "repo_change"`): `{id, kind, title, repo, base_branch, status, state, next_step, request,
  plan: null | {version, summary, approach (≤ 1500 chars), files: [{path, change, why}], risks, questions,
  test_command, ui_change, pages: [{path, label}]}, plan_mock_url, revisions_left, can_approve, approved_by:
  {name}\|null, approved_plan_version, tests: null | {status, command, passed, failed}, summary, pr: null |
  {number, url, draft}, ci, preview_url, publish_error, can_publish, failure_reason, url}` — from
  `repo.service.describe` (never `mock_html`, never a test tail). `can_approve` / `can_publish` use the
  identity's role. Sentences: "<title>: code0 is reading the repo and writing a plan." / "…: plan version <v> is
  waiting for approval — <summary>." / "…: code0 is making the change." / "…: code0 is running the repo's tests."
  / "…: code0 is opening the pull request." (+ " It needs someone: <publish_error>" when set) / "…: pull request
  #<n> is open (<ready for review|a draft — the tests didn't pass>)." / "…: failed — <failure_reason>" / "…: was
  cancelled.".
- **Question** (`kind "ask"`, the asker only): `{id, kind: "ask", repo, question, status, answer, files, base_sha,
  error, created_at}`. Sentences: "code0's answer about <repo>:" + the answer / "code0 is still reading <repo>.
  Ask again in a minute." / "code0 couldn't answer: <error>".
- `next_step` ∈ `answer_questions` (a pending card: "answer in code0 at <url>"), `approve_plan` (change in
  `awaiting_approval`), `publish` (change in `publishing` with `publish_error`), `wait` (queued / running /
  testing / publishing without an error), `none` (terminal).

**`start_repo_change`** — after the common rules: `repo.service.start_change(session, user, repo, request,
notify=True, origin="mcp")` (R3's checks in R3's order, the clone inside the call, ≤ 150 s), which does **not**
write the person's `notify_default` for `origin = "mcp"`. Refusals are R3's sentences (`POST /api/changes`) except
the GitHub ones (table above): e.g. "Your team already has 5 repo changes in progress — finish or cancel one
first.", "This repository is archived.", "This repository is empty — there is nothing to change yet.", "This
repository is too big for code0 (over 500 MB).", "code0 is copying other repositories right now. Try again in a
minute.", the policy's "No Claude login for this team yet — a code0 admin can add one in Settings.". Sentence on
success: "Started change <id> on <repo>. code0 is reading the repo and will message you in Slack when the plan is
ready to approve."

**`approve_repo_change`** — loads the build through the tenant-checked loader; not a `repo_change` of this
tenant, or unknown → "No such change." (byte-identical in every case). Then `repo.service.approve_plan(session,
build, user, plan_version)` with R3's checks; MCP wording: `not_awaiting` → "This plan isn't waiting for
approval."; `plan_changed` → "The plan changed — check the change's status for the new version."; GitHub errors
(the approver's `github:code.write` borrow) as above; nothing changes on any refusal. Sentence: "Approved plan
version <v> of <id>. code0 is making the change and will message you when the pull request is open."

**`publish_repo_change`** — "No such change." as above; not `publishing` → "Nothing to publish."; then
`repo.publish.run_once(id, user_id=<the person>, budget_s=120)` inside the call (the person becomes
`acting_user_id` when their borrow works — R3's "Try again" rule). Outcomes: `opened` → "Opened pull request #<n>:
<url>"; `busy` → "code0 is already opening the pull request. Ask for the status in a minute."; `error` → isError
with the stored `publish_error` sentence (GitHub access errors use the MCP sentences); `refused` → isError with
the failure sentence; `cancelled` → "This change was cancelled.".

**`ask_code`** — after the common rules: `require_login(tenant, "ask")` (policy sentence); the team's Claude pool
`limited` with `resets_at` in the future → "code0's Claude login is at its usage limit until ~<HH:MM>. Try again
then."; ≥ 2 unanswered questions of the team, or ≥ 4 in this process → "code0 is answering other code questions
for your team right now. Try again in a minute."; ≥ 30 questions of the team in the last hour → "Your team has
asked code0 30 code questions in the last hour. Try again later."; GitHub for the person + `github:read` borrow;
the repo checks of R3 (`not found`, archived, empty, too big — same sentences); the snapshot (≤ 90 s, the R3 clone
semaphore: a third concurrent clone → "code0 is copying other repositories right now. Try again in a minute.";
failure → "code0 couldn't copy the repository. Try again in a minute."); the question row; the worker execution
started (a runner error → the question `failed` and "code0 couldn't start reading the repository. Try again in a
minute."). Then it waits until the question is answered or failed or **170 s** have passed since the call began
(polling every 2 s): answered → "code0's answer about <repo>:" + the answer; failed → isError with the stored
sentence; still open → not an error, status `queued`/`running`, sentence "code0 is still reading <repo>. Ask me
again in a minute for the answer to <ask_id>." An empty answer is stored as "(empty answer)". Each `files[].url` = `<repo_url>/blob/<base_sha>/<path>` (each path
segment percent-encoded) + `#L<line>` when a line was cited.

## Internal — code questions (Round 2 R4, slice R4-D; called by `python -m code0.worker ask <id>`)

Both answer only for the ask in the path; the claim code / ask token is bound to one ask id. Bodies ≤ 256 KiB
(413 above). Nothing here is tenant-scoped by session; another ask's code or token → 403 / 401 exactly like a
wrong one.

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| POST | `/internal/asks/{id}/claim` | `Authorization: Bearer <claim code>` (one-time, from `CODE0_ASK_CLAIM`, 15 min) | Body `{execution: "cloudrun:<name>"\|"local:<pid>"}`. Valid only while the ask is `queued`, the code unused and unexpired, and `runner_ref` unset or naming `execution`. Mints the ask token (SHA-256 stored), clears the claim, `queued → running`, `started_at = now` → 200 `{token, ask: {id, repo_full_name, base_branch, base_sha, question}, claude_env: {..}, config: {ask_model, ask_effort, max_turns: 40, session_timeout_s: 420, internal_url}, tree: {url, headers, expires_at}}` (`tree` = a GET grant for `asks/<id>/tree.tar.gz`, TTL 900 s; `claude_env` = `PoolCredentialProvider.env_for_pool(code_asks.claude_pool)`). Refused → 403 `forbidden` with no hint; a pool whose login is gone → the ask `failed` with the `auth` sentence, committed, then 403; a credential store that can't be read → 503 (the claim stays redeemable) |
| POST | `/internal/asks/{id}/answer` | `Authorization: Bearer <ask token>` | Body `{answer: str ≤ 20 000, files: [{path: str ≤ 300, line: int\|null}] ≤ 20}` **or** `{failure_kind: "usage_limit"\|"auth"\|"timeout"\|"too_big"\|"crashed"\|"internal", resets_at?: ISO-8601}`. Only while `running` (else 409 `conflict`); wrong/missing token → 401. The service redacts (spec/architecture.md → "Answer hygiene"), clips the answer to 3000 chars, drops file paths that are absolute, have a `..` path segment, contain `\`/NUL or are over 300 chars, stores the answer or the failure sentence (spec/agent.md §4.12), `→ answered` / `failed`, `finished_at = now`, retires the token → 200 `{}` |

## Internal — ask bridge + worker nudge (slice 1D/2B; called by `code0.askbridge` and the worker)

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| POST | `/internal/builds/{id}/questions` | bridge | body = the `ask_user` tool input (spec/agent.md §5) → 201 `{card_id, deadline_at}`; card source `build`, build → `waiting`, highlight `needs_you`. 409 if build not running |
| GET | `/internal/builds/{id}/questions/{card_id}` | bridge | `{status, answers, answered_by_name}` |
| POST | `/internal/builds/{id}/questions/{card_id}/assume` | bridge | if still pending: defaults → `assumed`, highlight `assumed`, build → `running`; returns the card status/answers (idempotent) |
| POST | `/internal/builds/{id}/finished` | bridge (also a just-ended build) | slice 2B. Called by the worker on a terminal outcome (best effort, 3 tries) so the next queued build starts even when the service was scaled to zero. No body. Accepts the build's live token, or its retired token (stored `retired:<sha256>` at the terminal transition) for 1 h after `finished_at`; anything else → 401 `unauthenticated`. Runs the dispatcher (expired limits reset, then one queued build per free tenant; Round 2 R2: per free login pool) → 200 `{"started": <n>}` — the number of builds started (0 when nothing could start); never build ids, which may belong to other tenants. Never changes the calling build; repeat calls are harmless |

Phase 3 (3B): `/finished` also runs one bounded notification sweep (`outbox.sweep(budget_s=5,
build_id=<caller>)`: ≤ 5 s, the calling build's due rows enqueued and sent first, then everyone else's)
before answering, so a scaled-to-zero service sends the `succeeded`/`failed` notification while the
request holds CPU. A sweep error is logged (`notify_sweep_failed`) and never changes the response.

### Phase 4 — the worker's whole interface (slice 4B, B3 structural fix)

From 4B the worker has **no** database or storage credentials; these endpoints are everything it can
do. All but `claim` and the blob routes take `Authorization: Bearer <bridge token>` and act only on the
build in the path (a token for another build → 401 `unauthenticated`); all answer 409 `conflict` once
the build is terminal (its token is retired), except `finished` (retired token accepted for 1 h) and
`GET …/state` (retired token accepted, with no time window). The write endpoints (heartbeat, events,
session, claude-status, transition, storage grants) also answer 409 unless the build holds its tenant
slot (`running`/`waiting`/`paused`; Round 2 R2: its login pool's slot — same statuses); the ask bridge's
question endpoints answer 401 in that case. Round 2 R2: nothing here is tenant-scoped by session — a
bridge token or claim code is bound to one build id, so another tenant's (or another build's) token on a
build answers 401 / 403 exactly as before; R2-C proves it per endpoint.
Re-queueing an interrupted build and a hint & retry clear `bridge_token_hash`, so no bridge token is
valid until the next claim. Bodies are JSON unless stated.

| Method | Path | Behaviour |
|---|---|---|
| POST | `/internal/builds/{id}/claim` | `Authorization: Bearer <claim code>` (one-time, from `CODE0_BUILD_CLAIM`). Body `{execution: "cloudrun:<name>"\|"local:<pid>"}`. Valid only while the build holds its slot, the code is unused and unexpired (15 min), and `runner_ref` is unset or names `execution` (the old `worker/token.py` guard, now server-side). Mints the bridge token (hash stored), clears the claim, refreshes `heartbeat_at`, clears `retry_pending` (returned below) → 200 `{token, build: WorkerBuild, claude_env: {..}, config: {answer_timeout_min, build_model, build_effort, harness_mode, build_max_hours, internal_url}}` (`config.internal_url` is the URL the worker's ask bridge calls). Refused → 403 `forbidden`, no hint which check failed (the worker exits 1 without touching the build). A tenant with no Claude login (source `none`) → the service fails the build (`failure_kind = auth`, plain reason pointing at Settings), commits, then refuses with 403; a credential store that can't be read → 503 `unavailable` (rolled back: the claim stays redeemable). `WorkerBuild = {id, tenant, title, brief, idea, phase1_path, assumptions, scope, status, claude_session_id, resume_attempts, paused_seconds, retry: null \| {attempt, hint, failure_kind, failure_reason}, revision, parent_build_id, change_request, lineage_requests: [{revision, change_request, status}], after_limit: bool}` (Phase 5: `after_limit` = this start resumes a build parked by a usage-limit pause; the claim clears `parked_at`; spec/agent.md §4.10) (`idea` is the fallback when `brief` is empty). `claude_env` = `ClaudeCredentialProvider.env_for(tenant)` — the only way Claude credentials reach a worker. Round 2 R2: `claude_env` = `PoolCredentialProvider.env_for_pool(builds.claude_pool)` (the login the dispatcher started the build on); a pool whose login is gone (`NoClaudeLogin`) → the build fails `auth` with that plain reason, committed, then 403 — the response shape is unchanged and never names the pool |
| POST | `/internal/builds/{id}/heartbeat` | → 200 `{status, cancel_requested}`; stores `heartbeat_at` (at most once per 30 s). The worker calls it every 5 s (cancel latency ≤ 5 s) |
| POST | `/internal/builds/{id}/events` | `{events: [{idem, kind, title, detail}], stage?: str}` (≤ 1000 events; `idem` 1–200 chars, the worker uses `<execution>:<uuid4 per worker run>:<n>`) → appends in order through `events.append`, skipping any `idem` already stored; `stage` updates `builds.stage` → 200 `{last_seq}`. Kinds the worker may write: the stream highlights (spec/agent.md §6) plus `note`, `resumed`; `status`, `needs_you`, `answered`, `assumed`, `demo_ready`, `done`, `failed`, `cancelled`, `retry` are server-only (422) |
| GET | `/internal/builds/{id}/events?since=0` | `{events: [{seq, kind, title, detail}]}` — seeds the highlight extractor on resume |
| GET | `/internal/builds/{id}/state` | `{status, last_seq, stage, resume_attempts, claude_session_id}`; also answers to the build's retired token (no time window) |
| POST | `/internal/builds/{id}/session` | `{claude_session_id}` → 204 |
| POST | `/internal/builds/{id}/claude-status` | `{state: "near_limit"\|"limited", resets_at, message, shape, rate_limit_type}` → applied to the **build's** tenant (`limits.apply_signal`); the worker cannot name a tenant. `resets_at` is clamped to `[now, now + 8 days]`; `limited` without `resets_at` → now + 5 h. Round 2 R2: applied to the build's **login pool** (`limits.apply_pool_signal(builds.claude_pool)`); for a build on the shared `owner` pool whose tenant is not `CODE0_ZER0_TENANT` the pool row's `resets_at` is clamped to `[now, now + 5 h]`; the 5 h default for a missing `resets_at` applies only to `limited` (a `near_limit` report without one keeps `resets_at` null). The `paused` transition below writes the pool row the same way and also clamps that build's own `paused_until` to pause start + 5 h (owner-tenant and own-login builds keep the 8-day clamp) |
| POST | `/internal/builds/{id}/transition` | `{to: "paused", resets_at, paused_until, shape, rate_limit_type, message}` → 200 `{applied, paused_budget_s}` (`applied: false` + budget 0 → the worker fails `usage_limit_stuck`); `resets_at` and `paused_until` (default `resets_at` + 60 s) are clamped to `[now, now + 8 days]`; the server writes the `paused` highlight with its own title ("Paused: Claude usage limit, resumes ~HH:MM" — a `title` in the body is ignored); `{to: "running", paused_seconds}` (after a pause) ; `{to: "succeeded", result_summary}` (sets `demo_status=ready`, writes `demo_ready` + `done`); `{to: "failed", failure_kind, reason, output_tail}`; `{to: "cancelled"}` (only if `cancel_requested`). Terminal transitions retire the token exactly as before. Same rules as the Phase 1–3 worker code, moved into `builds/worker_ops.py`. Phase 5: every `to` goes through `builds.lifecycle.transition` (spec/data.md → allowed edges; a disallowed edge → `{applied: false, status}`, nothing written); `paused` is allowed only from `running`/`waiting` and its answer adds `exit: true`; new `{to: "parked"}` (H3) — only from `paused`: sets `parked_at`, clears `runner_ref`, `heartbeat_at`, the bridge token (NULL) and the claim → `{applied: true, status: "paused"}`, after which the worker exits 0 (its token no longer works); `{to: "running", paused_seconds}` stays accepted from a paused, non-parked build (previous-image workers during a deploy); `succeeded` is allowed only from `running`/`waiting`, cancels pending build cards and sets `bundle_kind = 'repo'` |
| POST | `/internal/builds/{id}/storage/grants` | `{ops: [{method: "GET"\|"PUT", key, create_only?: bool}]}` (≤ 10 ops) → 200 `{grants: [{key, method, url, headers, expires_at, exists}]}`. Every `key` must pass `validate_key` and start with `builds/<id>/` (else 403 `forbidden`, nothing granted). TTL `CODE0_SIGNED_URL_TTL_S` (900). GCS: V4 signed URLs (every PUT signs `x-goog-content-length-range: 0,2147483648`; `create_only` → also signed header `x-goog-if-generation-match: 0`); local: the blob routes below, on the base URL of this grants request. A storage error → 503 |
| GET, PUT | `/internal/blob/{key:path}?m=&exp=&c=&sig=` | local storage only: answers 404 unless the service's storage is a `LocalBucket`. `c` = `create_only` (`0`/`1`); `sig` = HMAC-SHA256 over `m|key|exp|c` with a per-process random key; wrong method/key/expiry/signature → 403 `forbidden` "This storage link is invalid or has expired."; PUT with `c=1` on an existing key → 412 `precondition_failed`. Streams bodies (file writes off the event loop). **Body cap:** exempt from the app-wide 1 MiB cap; one object is capped at 2 GiB — a larger declared `Content-Length`, or a stream that passes 2 GiB, → 413 `payload_too_large`, nothing stored |
| POST | `/internal/builds/{id}/finished` | unchanged (2B/3B) |
| POST | `/internal/builds/{id}/checkpoint` | (Phase 5, H5/H2) `{head: "<sha>"}` (4–64 hex) after the worker's uploader stored `builds/<id>/repo.bundle` → 204; sets `bundle_kind = 'repo'`. Slot-holding rule as the other write endpoints |

The ask bridge's three question endpoints are unchanged. Phase 5: the worker's client sends
`X-Request-Id: <build_id>.<run uuid8>.<call n>` on every call (logged on both sides).

## Phase 5 — internal callers, tick, origin guard

**Internal-caller auth** (`auth/google_idtoken.verify_internal_caller`): `Authorization: Bearer <Google ID
token>` — RS256 against `CODE0_GOOGLE_CERTS_URL`, `iss` ∈ `CODE0_GOOGLE_ISSUERS`, `aud` exactly
`CODE0_INTERNAL_URL` (a list is refused), `exp`/`iat` with 60 s leeway, `email_verified` true, `email` =
the role's SA (`CODE0_DEMOS_SA_EMAIL` for `demos`, `CODE0_SCHEDULER_SA_EMAIL` for `scheduler`; unset →
refused). With `CODE0_ENV=local` the per-process local token is also accepted for either role. Anything
else → 401 `unauthenticated` ("Not allowed."), never saying which check failed; logged
`internal_auth` (role, decision, email when verified — never the token).

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| GET | `/internal/demos/{id}?bundle=0\|1` | internal caller, role `demos` | What the demos origin serves for build `{id}` (`demos.partial.demo_ref`): 200 `{"build_id", "ref": null \| "<sha>", "kind": "main" \| "partial", "bundle": null \| {"url", "headers", "expires_at"}}` — `bundle` only with `bundle=1`: a GET grant for the build's code key, TTL 300 s (GCS V4 signed URL; local `/internal/blob/…` HMAC URL on this request's base URL). 404 `not_found` when the build has no demo now (unknown id, not demoable, no gated commit). Invalid id shape → 404. 503 `unavailable` when storage can't sign. Over 120 calls/min per process → 429 `rate_limited`, `Retry-After`. Never returns tenant, title or any other build data |
| POST | `/internal/tick` | internal caller, role `scheduler` | No body. `run_tick(budget_s=240, wait_intake=True)` (spec/architecture.md → "Background work while scaled to zero") → 200 `{"dispatched", "expired_cards", "intake_started", "sent", "cancelled_idle", "pruned", "ms", "skipped": bool}` — counts only, never ids. `skipped: true` when another tick of this process was still in steps 1–7 (the call then only waits for in-flight intake rounds) |

**Origin guard** (`OriginGuardMiddleware`, before routing; paths under `/api/`, `/internal/`, and non-GET
`/auth/`): 403 `forbidden` "This request came from another site." when `Sec-Fetch-Site` is `cross-site` or
`same-site`, or `Origin` is present and not code0's own origin (`Origin: null` included), or the
`Referer`'s origin is the demos origin. Requests without `Sec-Fetch-*` / `Origin` (servers, the worker,
Cloud Scheduler, Zer0, curl) and `Sec-Fetch-Site: same-origin` / `none` pass. HTML pages, `/static/*`,
`/health`, `/mcp` are not guarded (`/mcp` has its own bearer). Round 2 R1: "code0's own origin" is the
origin of `CODE0_PUBLIC_URL` (`https://code0.smalltech.in` in production) **or** of `CODE0_INTERNAL_URL`
(the run.app URL) **or** the request's own scheme+host (`_own_origin`). On Cloud Run that last one is
`http://<host>` (uvicorn trusts forwarded headers only from 127.0.0.1), so it never matches an `https`
browser `Origin` there; the two configured origins are what count (spec/architecture.md → "Origin guard on
the service").

**Canonical host** (Round 2 R1, `CanonicalHostMiddleware`, production only): a `GET`/`HEAD` on a host other
than `CODE0_PUBLIC_URL`'s, to a path not under `/api/`, `/internal/`, `/mcp`, `/health`, `/healthz`,
`/static/`, `/apps/`, `/favicon.ico`, `/auth/zer0/callback` → **302** `Location: <CODE0_PUBLIC_URL><path>[?<query>]`,
`Cache-Control: no-store`. Nothing else is redirected; every API and internal route answers on both hosts.

## Outbound contracts (code0 → other systems)

### Zer0 notify (slice 3B) — **PENDING-HUMAN: Zer0 must implement this endpoint**

Zer0's spec has no agent → person notification endpoint yet; this is the contract code0 is built
against (`notify/zer0.py`) and tested against (`tests/fixtures/fake_zer0_notify.py`).

```
POST {CODE0_ZER0_NOTIFY_URL}            default: {CODE0_ZER0_ISSUER}/api/agents/notify
Authorization: Basic base64(urlenc(client_id) ":" urlenc(client_secret))   # code0's OIDC client credentials,
                                                                           # exactly as for Zer0's token endpoint
Content-Type: application/json
{
  "v": 1,
  "agent": "code0",                     # must equal the authenticated client_id
  "tenant": "smalltech",                # must be in the client's tenant scope
  "recipient_sub": "u_8f3a…",           # Zer0 sub (a "slack:<team>:<user>" sub is also accepted)
  "kind": "needs_you" | "succeeded" | "failed",
  "title": "≤ 150 chars, plain text",
  "text": "≤ 1000 chars, plain text, no markup",
  "url": "https://<code0>/b/<build_id>",                # the build page
  "demo_url": "https://<code0-demos>/apps/<build_id>/" | null,   # Phase 5: the demos origin
  "deadline_at": "2026-12-04T15:10:00Z" | null,          # needs_you only
  "dedupe_key": "code0:<build_id>:<event_seq>",
  "ref": "<build_id>"                   # 2026-12-22: Zer0 answers in the Slack thread it started this build from (DM otherwise)
}
```

Zer0 behaviour expected: verify the client (401 `invalid_client` otherwise); the recipient must be a
member of `tenant` with at least `viewer` on the agent; deliver as a Slack DM to the recipient's linked
Slack account(s) in that tenant's workspace (`slack_user_link`; for a `slack:` sub, that Slack user),
with the title, text and a button/link to `url` (and `demo_url`), rendering `deadline_at` as local time;
ignore a `dedupe_key` seen in the last 24 h (answer as for the first). Responses:
- `202 {"delivered": true}` — sent (or a duplicate of a sent one);
- `200 {"delivered": false, "reason": "no_slack_link" | "no_access" | "unknown_recipient"}` — permanent,
  code0 marks `failed` and does not retry;
- `400` (bad body), `403`, `404` and any other `4xx` except `408`/`429` → permanent; `401` → permanent and
  logged at ERROR as `notify_unauthorized` (misconfiguration);
- `3xx` → permanent (`http_<code>`): code0 never follows a redirect, so the Authorization header never
  leaves for another URL;
- `408` / `429` / `5xx` / timeout / connection error / a 2xx body that is not `{"delivered": bool}` →
  code0 retries (spec/data.md → notifications).

code0's side of each call: 10 s timeout per phase (connect, read, write) and a 20 s TOTAL wall-clock cap
per send (lowered to the sweep budget left when that is shorter), always below the outbox's 60 s claim
lease; an overrun is a transient `timeout`. The response body is read up to 64 KB (larger → transient
`bad_response`).

### GitHub REST API (slice 4E)

`HttpGitHubClient` (base `CODE0_GITHUB_API_URL`, default `https://api.github.com`; headers
`Authorization: Bearer <CODE0_GITHUB_TOKEN>`, `Accept: application/vnd.github+json`,
`X-GitHub-Api-Version: 2022-11-28`): `POST /orgs/{org}/repos` `{name, private: true, description,
has_issues: true, has_wiki: false, auto_init: false}` (201 → `{full_name, html_url, clone_url,
default_branch}`; 422 "name already exists" → name taken); `GET /repos/{owner}/{repo}` (200 / 404).
Push: `git push --porcelain --no-verify <clone_url> <sha>:refs/heads/main <sha>:refs/tags/code0-rev-<n>`
(no force) with the token only in the git environment (`GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_<i>`/
`GIT_CONFIG_VALUE_<i>`: `credential.helper=`, `http.followRedirects=false`, and
`http.<git origin>.extraHeader` = `Authorization: Basic <base64("x-access-token:<token>")>`, scoped to
the git host — `https://github.com/` for `https://api.github.com`, the API's own origin otherwise), never
in the URL or argv. git runs with a scrubbed env (no system/global config, no prompts, no hooks).
The fake (`tests/fixtures/fake_github.py`) implements the two REST calls and serves bare repos over git
smart-HTTP as `clone_url`.

### Zer0 token exchange (Round 2 R3, slice R3-C) — Zer0 implements it today (identity.md C.1/C.5)

```
POST {token_endpoint}                       # from {CODE0_ZER0_ISSUER}/.well-known/openid-configuration (cached ≤ 1 h)
Authorization: Basic base64(urlenc(CODE0_ZER0_CLIENT_ID) ":" urlenc(CODE0_ZER0_CLIENT_SECRET))
Content-Type: application/x-www-form-urlencoded
Accept: application/json

# (1) at sign-in: ID token → delegation
grant_type=urn:ietf:params:oauth:grant-type:token-exchange
&subject_token=<the ID token just verified>
&subject_token_type=urn:ietf:params:oauth:token-type:jwt
&requested_token_type=urn:zer0:params:oauth:token-type:delegation
→ 200 {"access_token": "z0d_…", "issued_token_type": "urn:zer0:params:oauth:token-type:delegation",
       "token_type": "N_A", "expires_in": 43200}

# (1b) Round 2 R4, at an MCP call that needs GitHub and finds no stored delegation with > 10 min left:
#      the call's X-Zer0-Identity → delegation (identity.md C.1: "an MCP identity header (no nonce) gives 30 minutes")
grant_type=urn:ietf:params:oauth:grant-type:token-exchange
&subject_token=<the X-Zer0-Identity JWT just verified>
&subject_token_type=urn:ietf:params:oauth:token-type:jwt
&requested_token_type=urn:zer0:params:oauth:token-type:delegation
→ 200 {… same shape …, "expires_in": 1800}
#      Zer0 refuses it (400 invalid_grant) for an unlinked Slack subject, a reused jti or an expired token.

# (2) per GitHub operation: delegation → GitHub installation token
grant_type=urn:ietf:params:oauth:grant-type:token-exchange
&subject_token=<z0d_…>                      # locally only: "dev:<tenant>:<sub>" for a dev-login user
&subject_token_type=urn:zer0:params:oauth:token-type:delegation
&requested_token_type=urn:ietf:params:oauth:token-type:access_token
&audience=github
&scope=github:read                          # or "github:code.write", or "github:repo.create" (space-separated if several)
→ 200 {"access_token": "<ghs_…>", "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
       "token_type": "Bearer", "expires_in": <≤ 3600>, "scope": "github:read", "github_account": "<org login>"}
```

Errors: 401 `{"error": "invalid_client", …}` (logged at ERROR `zer0_exchange_unauthorized` — misconfiguration);
400 `{"error": "invalid_grant" | "invalid_target" | "invalid_scope" | "invalid_request" |
"temporarily_unavailable", "error_description": "<plain sentence>"}` → the GitHub access reasons above
(`invalid_grant` → `no_delegation`, `invalid_target` → `not_connected`, `invalid_scope` → `scope`,
`temporarily_unavailable` → `unavailable`, others → `refused`). code0's side: 10 s timeout per phase, no
redirects followed (a 3xx → `unavailable`), proxy env ignored, response read up to 64 KB; a 200 whose body
lacks a string `access_token`, an integer `expires_in` or (for `audience=github`) a `github_account` matching
`^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$` → `refused`. Tokens never logged, stored (except the encrypted
delegation) or returned. The fake: `tests/fixtures/fake_zer0_exchange.py`.

### GitHub REST + git (Round 2 R3 additions; borrowed token; service only)

Same client, headers and no-redirect rule as slice 4E (`Authorization: Bearer <borrowed token>`):
- `GET /installation/repositories?per_page=100&page=N` → `{total_count, repositories: [repo]}` (N = 1…10, stop
  when a page has < 100).
- `GET /repos/{owner}/{repo}` → repo JSON incl. `id`, `owner.login`, `private`, `size` (KB), `archived`,
  `default_branch`, `pushed_at`, `description`, `clone_url`, `html_url`.
- `POST /repos/{owner}/{repo}/pulls` `{title, head: "code0/<id>", base: "<default branch>", body, draft,
  maintainer_can_modify: false}` → 201 `{number, html_url, draft, state, merged, head: {ref, sha}, base: {ref}}`;
  422 "A pull request already exists" → find it instead; 422 on `base` → the base-branch error.
- `GET /repos/{owner}/{repo}/pulls?head=<owner>:code0/<id>&state=all` → list (the first is used).
- `PATCH /repos/{owner}/{repo}/pulls/{n}` `{body}` → 200 (body only — never `state`, `base`, `draft`).
- `GET /repos/{owner}/{repo}/commits/{sha}/check-runs?per_page=100` → `{check_runs: [{name, status, conclusion}]}`.
- `GET /repos/{owner}/{repo}/commits/{sha}/status` → `{statuses: [{context, state, target_url}]}`.
- `GET /repos/{owner}/{repo}/deployments?sha={sha}&per_page=10` → `[{id, environment, production_environment}]`;
  `GET /repos/{owner}/{repo}/deployments/{id}/statuses?per_page=10` → `[{state, environment_url, target_url}]`.
- git: `git clone --bare --single-branch --branch <default> --no-tags <clone_url>` (read token) and `git push
  --porcelain --no-verify <clone_url> <head>:refs/heads/code0/<id>` (code.write token), auth only through
  `GIT_CONFIG_*` exactly as above.
No other path is called: in particular no merge (`PUT …/pulls/{n}/merge`), no `DELETE /repos/…`, no repo
`PATCH`, no branch protection, no `git push` to any other ref (static test `tests/unit/repo/test_no_merge.py`).

## Demos (slice 1E; Phase 5: the demos origin)

On the **demos origin** (`CODE0_DEMOS_URL`; the demos app, `demos/app.py`):

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| ANY | `/apps/{id}` | public | 307 → `/apps/{id}/` |
| ANY | `/apps/{id}/{path:path}` | public | on-demand start + streaming reverse proxy (spec/capabilities/demo-serving.md). While starting — or queued for a start slot (Phase 5) — HTML requests get the "Starting demo…" page (200, `Refresh: 2`), others get 503 `demo_starting` with `Retry-After: 2`. Phase 5 (checks in this order, spec/architecture.md → "Demo start control"): a "no demo" answer is cached per build for 30 s (at most 4096 builds; source errors never cached) — a cached hit gets the plain 404 page, no source call, and does not count against the lookup budget; a new start beyond `CODE0_DEMO_FIRST_HITS_PER_MIN` per client IP → 429 page / `rate_limited`; a request needing a source lookup (no running/starting demo for that build, not a cached "no demo") beyond `CODE0_DEMO_LOOKUPS_PER_MIN` per client IP → 429 page / `rate_limited` with `Retry-After: 60`, source not called; more than `CODE0_DEMO_MAX_QUEUED` starts waiting → 503 "Demos are busy right now" page (`Retry-After: 30`); the service unreachable or refusing the demos app → 503 page "Demos are unavailable right now" |
| GET | `/health` | public | `{"ok": true, "running": <n>, "starting": <n>}` (no DB) |
| ANY | anything else | public | 404 plain page |

Every demos-origin response carries `Content-Security-Policy: sandbox allow-scripts allow-forms
allow-popups allow-popups-to-escape-sandbox allow-modals allow-downloads allow-same-origin;
frame-ancestors 'none'` (spec/architecture.md → "Demos on their own origin" explains `allow-same-origin`).

On the **service origin** (Phase 5): ANY `/apps/{id}` and `/apps/{id}/{path}` → 307 to
`<CODE0_DEMOS_URL>/apps/{id}/{path}` with the same query; an invalid id → the plain 404 page. The service
never serves demo content.

## Pages (slice 1F)

| Path | Auth | Page |
|---|---|---|
| `/login` | public | sign-in (Round 2 R1: the landing page, spec/ui.md → "Screen 1 — Landing and sign-in") |
| `/` | viewer → home: idea form, Claude status pill, builds list. Signed out: until Round 2 R1 302 `/login`; **from R1 200 with the landing page** (`no-store`) | home / landing |
| `/b/{id}` | viewer | build page |
| `/settings` | admin (else 403 page) | tenant settings: Claude login (Phase 4, 4G) |
| `/static/*` | public | CSS/JS |
