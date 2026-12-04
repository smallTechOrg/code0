# API Contract — code0

Single origin, `http://127.0.0.1:8001` locally. JSON bodies; errors use the envelope in
`spec/architecture.md` → Conventions. Auth columns: `public` (no session), `viewer`/`editor` (code0
session cookie with at least that role; missing session → 401 `unauthenticated`, low role → 403
`forbidden`), `bridge` (`Authorization: Bearer <per-build token>`). Every state-changing browser request
(POST) needs header `X-CSRF-Token` = the session's CSRF token (403 `csrf` otherwise).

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
| GET | `/api/me` | viewer | `{"user": {"id","email","name","picture"}, "tenant", "role", "csrf_token", "dev": bool}` |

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

| Method | Path | Auth | Slice | Behaviour |
|---|---|---|---|---|
| POST | `/api/builds` | editor | 1C | body `{idea: str, scope?: "phase1"\|"full", skip_intake?: bool}` → 201 `BuildDetail` (status `intake`); first round requested in the background. 422 `validation` on bad idea length |
| POST | `/api/builds/{id}/intake/retry` | editor | 1C | re-runs the round whose card is in `error` → 202 |
| GET | `/api/builds?status=&limit=50` | viewer | 1D | `{"builds": [BuildSummary]}` newest first, tenant-scoped |
| GET | `/api/builds/{id}` | viewer | 1D | `BuildDetail`; 404 `not_found` (other tenant also 404) |
| GET | `/api/builds/{id}/events?since=N` | viewer | 1D | `text/event-stream`. Replays events with `seq > max(N, Last-Event-ID)` then streams new ones (DB poll every 1 s). Each: `id: <seq>`, `event: highlight`, `data: {seq, kind, title, detail, created_at}`. `: ping` comment every 15 s. Closes 5 s after a terminal status event (or 5 s after replay when the build is already terminal). A finished build with nothing newer than N → `204 No Content` (stops EventSource reconnecting) |
| POST | `/api/builds/{id}/questions/{card_id}/answer` | editor | 1D | body `{answers: [{question_id, selected: [label], other?: str}]}` or `{let_code0_decide: true}` → 200 `Card`. Labels must exist; ≥1 selection or `other` per question (422 otherwise); card not pending → 409 `conflict`. Works for intake and build cards (marks `answered`/`assumed`, writes highlight, build `waiting`→`running` for build cards) |
| POST | `/api/builds/{id}/cancel` | editor | 1D | intake/queued → `cancelled` at once; running/waiting/paused → `cancel_requested=true`, 202 |
| GET | `/api/claude/status` | viewer | 1D | `{state, resets_at, message}` for the session's tenant |

## Internal — ask bridge + worker nudge (slice 1D/2B; called by `code0.askbridge` and the worker)

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| POST | `/internal/builds/{id}/questions` | bridge | body = the `ask_user` tool input (spec/agent.md §5) → 201 `{card_id, deadline_at}`; card source `build`, build → `waiting`, highlight `needs_you`. 409 if build not running |
| GET | `/internal/builds/{id}/questions/{card_id}` | bridge | `{status, answers, answered_by_name}` |
| POST | `/internal/builds/{id}/questions/{card_id}/assume` | bridge | if still pending: defaults → `assumed`, highlight `assumed`, build → `running`; returns the card status/answers (idempotent) |
| POST | `/internal/builds/{id}/finished` | bridge (also a just-ended build) | slice 2B. Called by the worker on a terminal outcome (best effort, 3 tries) so the next queued build starts even when the service was scaled to zero. No body. Accepts the build's live token, or its retired token (stored `retired:<sha256>` at the terminal transition) for 1 h after `finished_at`; anything else → 401 `unauthenticated`. Runs the dispatcher (expired limits reset, then one queued build per free tenant) → 200 `{"started": <n>}` — the number of builds started (0 when nothing could start); never build ids, which may belong to other tenants. Never changes the calling build; repeat calls are harmless |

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
| `/static/*` | public | CSS/JS |
