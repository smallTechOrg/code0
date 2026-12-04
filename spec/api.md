# API Contract — code0

Single origin, `http://127.0.0.1:8001` locally. JSON bodies; errors use the envelope in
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
`BODY_CAP_PREFIXES` in `main.py`). Phase 4 (4B): `PUT /internal/blob/{key:path}` carries multi-MB log
chunks and checkpoint bundles, so 4B must exempt `/internal/blob/` from this cap (or give it its own
larger limit) — see that route below.

## Health

| Method | Path | Auth | Response |
|---|---|---|---|
| GET | `/healthz` | public | `{"ok": true, "db": "ok"\|"error", "claude_bin": bool}` (503 if db error) |

## Auth (slice 1A)

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| GET | `/login` | public | login page (served by 1F): "Sign in with Google" (Zer0) and, when enabled, "Dev sign-in" |
| GET | `/auth/zer0/start?next=/path` | public | builds state, nonce, PKCE verifier; stores them in a signed, HttpOnly, 10-min cookie `code0_login`; 302 to Zer0 `authorization_endpoint` with `tenant=CODE0_ZER0_TENANT` |
| GET | `/auth/zer0/callback?code&state` | public | verifies state cookie, exchanges code (client_secret_basic), verifies ID token (spec/capabilities/sign-in.md), upserts user, creates session, sets `code0_session` (HttpOnly, SameSite=Lax, Secure unless local), 302 to `next` (path-only) or `/`. Error → 403 HTML page with plain reason |
| GET | `/auth/dev` | public, only if dev login enabled (else 404) | dev form: email, name, role |
| POST | `/auth/dev` | same | form fields `email, name, role` → user `dev:<email>`, session, 302 `/` |
| POST | `/auth/logout` | viewer | deletes session, clears cookie, 302 `/login` |
| GET | `/api/me` | viewer | `{"user": {"id","email","name","picture"}, "tenant", "role", "csrf_token", "dev": bool}`; Phase 3 adds `"prefs": {"notify_default": bool}`, `"notify_available": bool` (false when `CODE0_NOTIFIER=none`) |

## Builds (slices 1C and 1D)

Build summary object (`BuildSummary`):
```
{id, title|null, idea_excerpt (≤120), status, stage|null, scope, created_by:{name,email},
 created_at, queued_at, started_at, finished_at, paused_seconds, paused_until|null,
 queue_position|null, needs_you: bool, demo_url|null ("/apps/<id>/" when demo_status=ready)}
```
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
  at, failure_kind, failure_reason}], partial_demo: null | {url: "/apps/<id>/", sha, subject}}`.
  `partial_demo` comes from `demos.partial.describe()` (spec/data.md → "Partial demo").

Phase 4 additions (slice 4A):
- BuildSummary + `{revision: 1, root_build_id, parent_build_id: null, origin: "web"}`.
- BuildDetail + `{change_request: null, lineage: [{id, revision, change_request, status, created_at,
  created_by:{name}}] (oldest first, the whole lineage incl. this one), latest_revision_id,
  can_iterate: bool, exports: [{id, status, repo_full_name, repo_url, pushed_sha, error, created_at}]
  (this lineage, newest first, ≤ 5), github_available: bool, download_url: "/api/builds/<id>/download.zip" | null}`.

| Method | Path | Auth | Slice | Behaviour |
|---|---|---|---|---|
| POST | `/api/builds` | editor | 1C (3A, 4C) | body `{idea: str, scope?: "phase1"\|"full", skip_intake?: bool, notify?: bool, answer_timeout_min?: 5\|15\|30\|60\|120\|240\|480\|null}` → 201 `BuildDetail` (status `intake`); first round requested in the background. 422 `validation` on bad idea length or a timeout outside the list. `notify` defaults to the user's `notify_default` and is stored back as the new default (3A). 409 `conflict` "No Claude login for this team yet — a code0 admin can add one in Settings." when the tenant has no Claude credentials (4C) |
| POST | `/api/builds/{id}/intake/retry` | editor | 1C | re-runs the round whose card is in `error` → 202 |
| GET | `/api/builds?status=&limit=50` | viewer | 1D | `{"builds": [BuildSummary]}` newest first, tenant-scoped |
| GET | `/api/builds/{id}` | viewer | 1D | `BuildDetail`; 404 `not_found` (other tenant also 404) |
| GET | `/api/builds/{id}/events?since=N` | viewer | 1D | `text/event-stream`. Replays events with `seq > max(N, Last-Event-ID)` then streams new ones (DB poll every 1 s). Each: `id: <seq>`, `event: highlight`, `data: {seq, kind, title, detail, created_at}`. `: ping` comment every 15 s. Closes 5 s after a terminal status event (or 5 s after replay when the build is already terminal). A finished build with nothing newer than N → `204 No Content` (stops EventSource reconnecting) |
| POST | `/api/builds/{id}/questions/{card_id}/answer` | editor | 1D | body `{answers: [{question_id, selected: [label], other?: str}]}` or `{let_code0_decide: true}` → 200 `Card`. Labels must exist; ≥1 selection or `other` per question (422 otherwise); card not pending → 409 `conflict`. Works for intake and build cards (marks `answered`/`assumed`, writes highlight, build `waiting`→`running` for build cards) |
| POST | `/api/builds/{id}/cancel` | editor | 1D | intake/queued → `cancelled` at once; running/waiting/paused → `cancel_requested=true`, 202 |
| GET | `/api/claude/status` | viewer | 1D | `{state, resets_at, message}` for the session's tenant |

## Phase 3 — away mode + recovery

| Method | Path | Auth | Slice | Behaviour |
|---|---|---|---|---|
| PUT | `/api/me/prefs` | viewer | 3B | body `{notify_default: bool}` → 200 `{prefs}` |
| POST | `/api/builds/{id}/notify` | editor | 3B | body `{enabled: bool}` → 200 `{notify}`. Only the build's creator or an admin (else 403 `forbidden`: notifications go to the creator). Switching on sets `notify_cursor = last_seq` (no notifications for earlier events). Allowed in any status |
| POST | `/api/builds/{id}/retry` | editor | 3D | body `{hint: str}` (3–2000 chars after trimming; `<user_text>` tags stripped with the shared `usertext.strip_user_tags`, spec/agent.md §4.7) → 202 `BuildDetail` (status `queued`). 409 `conflict` when the build is not `failed` ("Only a failed build can be retried") or `retry_count ≥ CODE0_MAX_RETRIES` ("This build has used its 3 retries — start a new build"); 422 `validation` on the hint — a raw hint longer than 8000 chars (4 × 2000) gets the same 422 before any cleaning and before the build row is locked. Effects: spec/data.md → Build lifecycle (retry back-edge) |

`GET /apps/{id}/…` (1E, extended by 3C): a `failed` build — or one being retried and not yet terminal —
whose events contain a gated commit serves that commit (partial demo) through the same on-demand
start/proxy; without one, the "No demo for this build" page (404). A `succeeded` build serves `main`.

## Phase 4 — iterate, export, tenant settings

| Method | Path | Auth | Slice | Behaviour |
|---|---|---|---|---|
| POST | `/api/builds/{id}/iterate` | editor | 4D | body `{request: str}` (3–4000 chars after trimming and `usertext.strip_user_tags`, as for the retry hint; a raw request over 4 × 4000 chars → 422 before any cleaning) → 201 `BuildDetail` of the **new** revision (status `queued`). 409 `conflict`: build not terminal, no `repo.bundle` ("This build has no code to change yet"), not the lineage's latest revision ("Iterate on the latest revision: <id>"), another revision of the lineage still running, or the tenant has no Claude login. The service copies `builds/<id>/repo.bundle` → `builds/<new>/base.bundle` before answering |
| GET | `/api/builds/{id}/download.zip` | viewer | 4E | `application/zip`, `Content-Disposition: attachment; filename="<slug>-r<revision>.zip"`: `git archive --format=zip --prefix=<slug>/ HEAD` of the build's `repo.bundle` (working tree of `main`, no `.git`). 404 `not_found` without a bundle |
| POST | `/api/builds/{id}/export/github` | editor | 4E | body `{}` → 202 `{export: {id, status: "pending"}}`; runs in the background (spec/architecture.md → "GitHub export"). 409 `conflict`: not terminal / no bundle, an export of this lineage already pending/running, a newer revision of the lineage already pushed ("A newer revision is already on GitHub"), or `CODE0_GITHUB_TOKEN` unset ("GitHub export isn't set up yet") |
| GET | `/api/builds/{id}/exports/{export_id}` | viewer | 4E | `{id, status, repo_full_name, repo_url, pushed_sha, error, created_at, finished_at}` |
| GET | `/api/tenant/claude` | admin | 4C | `{store: "env"\|"db"\|"secretmanager", source: "tenant"\|"owner"\|"none", updated_at, updated_by:{name}\|null, check: {ok, at, message}\|null}` for the session's tenant. Never the token |
| PUT | `/api/tenant/claude` | admin | 4C | body `{token: str}` (20–1000 chars, no whitespace) → 200 (same shape as GET). Stored per spec/architecture.md → "Tenant Claude logins"; the provider cache is invalidated. 409 `conflict` when the Secret Manager secret for the tenant does not exist ("Ask the operator to provision the tenant's secret") |
| DELETE | `/api/tenant/claude` | admin | 4C | removes the tenant's token → 200 (source falls back to `owner` for the home tenant, else `none`) |
| POST | `/api/tenant/claude/check` | admin | 4C | one real `claude -p "Reply with exactly: OK"` (kind `credential_check`, `--tools ""`, 60 s) with the tenant's credential env → 200 `{ok, message}` (message: "Claude login works" / the `auth` failure sentence / "Claude didn't answer"). Recorded in `tenant_settings`. At most one per tenant per 60 s (429-style 409 `conflict` "Try again in a minute") |

Pages (4G): `/settings` — admin (others: 403 HTML page "Only code0 admins can change settings").

## Zer0 MCP surface (slice 4F)

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| POST, GET | `/mcp` | `Authorization: Bearer <CODE0_MCP_TOKEN>` (service auth, constant-time compare; wrong/missing → HTTP 401) **and** `X-Zer0-Identity` per call (zer0 `spec/identity.md` §A) | MCP Streamable HTTP, stateless, JSON responses (what Zer0's `McpClient` speaks). `CODE0_MCP_TOKEN` unset → 404. Identity failures are **tool results** with `isError: true` and a plain reason, never JSON-RPC errors; `tools/list` is unfiltered |

Tools (all scoped to the identity's tenant, which must equal `CODE0_ZER0_TENANT`):

| Tool | Role | Annotations | Input | Result (text: one human sentence + a JSON block) |
|---|---|---|---|---|
| `list_builds` | viewer | `readOnlyHint: true` | `{status?: "active"\|"succeeded"\|"failed"\|"all" = "all", mine?: bool = false, limit?: 1–20 = 10}` | `[{id, title, status, stage, revision, created_by, created_at, url, demo_url}]` newest first; `mine` = created by the identity's (`tenant`, `sub`) |
| `get_build` | viewer | `readOnlyHint: true` | `{build_id}` | `{id, title, status, stage, needs_you, queue_position, timers:{total_s, active_s}, failure_reason, url, demo_url, partial_demo_url}`; unknown id → isError "No such build" |
| `start_build` | editor | none (Zer0 asks the person to confirm) | `{idea: 10–4000 chars, scope?: "phase1"\|"full" = "phase1"}` | `{build_id, url, status}`. Always "Just build it" (no intake rounds in Slack), `notify = true`, `origin = "mcp"`. Refused (isError) for `linked: false` identities ("Link your Slack account to Zer0 first — Zer0 sent you a one-time link"), below editor ("You need editor access to code0 to start builds. Ask a Zer0 admin."), a replayed `jti`, or a tenant without a Claude login |

Refusal reasons for identity: missing header ("code0 needs to know who is asking — ask through Zer0"),
invalid/expired ("Your Zer0 identity couldn't be verified. Try again."), wrong tenant ("code0 here
serves smalltech only"), no role ("You don't have access to code0. Ask a Zer0 admin."). No issuer
configured → every tool call is refused ("code0's Zer0 link isn't configured") and logged.

## Internal — ask bridge + worker nudge (slice 1D/2B; called by `code0.askbridge` and the worker)

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| POST | `/internal/builds/{id}/questions` | bridge | body = the `ask_user` tool input (spec/agent.md §5) → 201 `{card_id, deadline_at}`; card source `build`, build → `waiting`, highlight `needs_you`. 409 if build not running |
| GET | `/internal/builds/{id}/questions/{card_id}` | bridge | `{status, answers, answered_by_name}` |
| POST | `/internal/builds/{id}/questions/{card_id}/assume` | bridge | if still pending: defaults → `assumed`, highlight `assumed`, build → `running`; returns the card status/answers (idempotent) |
| POST | `/internal/builds/{id}/finished` | bridge (also a just-ended build) | slice 2B. Called by the worker on a terminal outcome (best effort, 3 tries) so the next queued build starts even when the service was scaled to zero. No body. Accepts the build's live token, or its retired token (stored `retired:<sha256>` at the terminal transition) for 1 h after `finished_at`; anything else → 401 `unauthenticated`. Runs the dispatcher (expired limits reset, then one queued build per free tenant) → 200 `{"started": <n>}` — the number of builds started (0 when nothing could start); never build ids, which may belong to other tenants. Never changes the calling build; repeat calls are harmless |

Phase 3 (3B): `/finished` also runs one bounded notification sweep (`outbox.sweep(budget_s=5,
build_id=<caller>)`: ≤ 5 s, the calling build's due rows enqueued and sent first, then everyone else's)
before answering, so a scaled-to-zero service sends the `succeeded`/`failed` notification while the
request holds CPU. A sweep error is logged (`notify_sweep_failed`) and never changes the response.

### Phase 4 — the worker's whole interface (slice 4B, B3 structural fix)

From 4B the worker has **no** database or storage credentials; these endpoints are everything it can
do. All but `claim` and the blob routes take `Authorization: Bearer <bridge token>` and act only on the
build in the path (a token for another build → 401 `unauthenticated`); all answer 409 `conflict` once
the build is terminal, except `finished` and `GET …/state`. Bodies are JSON unless stated.

| Method | Path | Behaviour |
|---|---|---|
| POST | `/internal/builds/{id}/claim` | `Authorization: Bearer <claim code>` (one-time, from `CODE0_BUILD_CLAIM`). Body `{execution: "cloudrun:<name>"\|"local:<pid>"}`. Valid only while the build holds its slot, the code is unused and unexpired (15 min), and `runner_ref` is unset or names `execution` (the old `worker/token.py` guard, now server-side). Mints the bridge token (hash stored), clears the claim, clears `retry_pending` (returned below) → 200 `{token, build: WorkerBuild, claude_env: {..}, config: {answer_timeout_min, build_model, harness_mode, build_max_hours, internal_url}}`. Refused → 403 `forbidden` (the worker exits 1 without touching the build). `WorkerBuild = {id, tenant, title, brief, phase1_path, assumptions, scope, status, claude_session_id, resume_attempts, paused_seconds, retry: null \| {attempt, hint, failure_kind, failure_reason}, revision, parent_build_id, change_request, lineage_requests: [{revision, change_request, status}]}`. `claude_env` = `ClaudeCredentialProvider.env_for(tenant)` — the only way Claude credentials reach a worker |
| POST | `/internal/builds/{id}/heartbeat` | → 200 `{status, cancel_requested}`; stores `heartbeat_at` (at most once per 30 s). The worker calls it every 5 s (cancel latency ≤ 5 s) |
| POST | `/internal/builds/{id}/events` | `{events: [{idem, kind, title, detail}], stage?: str}` → appends in order through `events.append`, skipping any `idem` already stored; `stage` updates `builds.stage` → 200 `{last_seq}`. Kinds the worker may write: the stream highlights (spec/agent.md §6) plus `note`, `resumed`; `status`, `needs_you`, `answered`, `assumed`, `demo_ready`, `done`, `failed`, `cancelled`, `retry` are server-only (422) |
| GET | `/internal/builds/{id}/events?since=0` | `{events: [{seq, kind, title, detail}]}` — seeds the highlight extractor on resume |
| GET | `/internal/builds/{id}/state` | `{status, last_seq, stage, resume_attempts, claude_session_id}` |
| POST | `/internal/builds/{id}/session` | `{claude_session_id}` → 204 |
| POST | `/internal/builds/{id}/claude-status` | `{state: "near_limit"\|"limited", resets_at, message, shape}` → applied to the **build's** tenant (`limits.apply_signal`); the worker cannot name a tenant |
| POST | `/internal/builds/{id}/transition` | `{to: "paused", resets_at, paused_until, shape, rate_limit_type, title}` → 200 `{applied, paused_budget_s}` (`applied: false` + budget 0 → the worker fails `usage_limit_stuck`); `{to: "running", paused_seconds}` (after a pause) ; `{to: "succeeded", result_summary}` (sets `demo_status=ready`, writes `demo_ready` + `done`); `{to: "failed", failure_kind, reason, output_tail}`; `{to: "cancelled"}` (only if `cancel_requested`). Terminal transitions retire the token exactly as before. Same rules as the Phase 1–3 worker code, moved into `builds/worker_ops.py` |
| POST | `/internal/builds/{id}/storage/grants` | `{ops: [{method: "GET"\|"PUT", key, create_only?: bool}]}` (≤ 10 ops) → 200 `{grants: [{key, method, url, headers, expires_at, exists}]}`. Every `key` must pass `validate_key` and start with `builds/<id>/` (else 403 `forbidden`, nothing granted). TTL `CODE0_SIGNED_URL_TTL_S` (900). GCS: V4 signed URLs (`create_only` → signed header `x-goog-if-generation-match: 0`); local: the blob routes below |
| GET, PUT | `/internal/blob/{key:path}?m=&exp=&sig=` | local storage only (`CODE0_STORAGE=local` on the service): HMAC-SHA256 over `m|key|exp|create_only` with a per-process random key; expired/invalid → 403; PUT with `create_only` on an existing key → 412. Streams bodies; not mounted when the service uses GCS. **Body cap:** the app-wide 1 MiB cap (top of this file) covers `/internal/`, so 4B must exempt `/internal/blob/` from it in `main.py` (`BODY_CAP_PREFIXES` / `BodySizeLimitMiddleware`) or give it its own larger limit sized for a checkpoint bundle; a multi-MB PUT here must not get 413 |
| POST | `/internal/builds/{id}/finished` | unchanged (2B/3B) |

The ask bridge's three question endpoints are unchanged.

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
  "demo_url": "https://<code0>/apps/<build_id>/" | null,
  "deadline_at": "2026-12-04T15:10:00Z" | null,          # needs_you only
  "dedupe_key": "code0:<build_id>:<event_seq>"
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
Push: `git push <clone_url> refs/heads/main:refs/heads/main refs/tags/code0-rev-<n>` with the token only
in the git environment (`GIT_CONFIG_COUNT=1`, `GIT_CONFIG_KEY_0=http.https://github.com/.extraheader`,
`GIT_CONFIG_VALUE_0=AUTHORIZATION: basic <base64("x-access-token:<token>")>`), never in the URL or argv.
The fake (`tests/fixtures/fake_github.py`) implements the two REST calls and returns a `file://` bare
repo as `clone_url`.

## Demos (slice 1E)

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| ANY | `/apps/{id}` | public | 307 → `/apps/{id}/` |
| ANY | `/apps/{id}/{path:path}` | public | on-demand start + streaming reverse proxy (spec/capabilities/demo-serving.md). While starting: HTML requests get the "Starting demo…" page (200, `Refresh: 2`), others get 503 `demo_starting` with `Retry-After: 2` |

## Pages (slice 1F)

| Path | Auth | Page |
|---|---|---|
| `/login` | public | sign-in |
| `/` | viewer (else 302 `/login`) | home: idea form, Claude status pill, builds list |
| `/b/{id}` | viewer | build page |
| `/settings` | admin (else 403 page) | tenant settings: Claude login (Phase 4, 4G) |
| `/static/*` | public | CSS/JS |
