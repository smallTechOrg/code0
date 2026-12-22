# Data Model — code0

Two places hold data:
- **Database** (Postgres database `code0`; tests use `code0_test`): high-level records only — people,
  sessions, builds, the intake/question conversation, highlight events, status and timers.
- **Storage** ("bucket": a local directory in Phase 1, a cloud bucket in Phase 2): full detail — the raw
  agent stream log and the MVP repo snapshot.

All timestamps are UTC, timezone-aware. All ids are opaque strings to clients: build ids are `b_` + 10
lowercase base32 characters (`[a-z2-7]`), stored as `text`; user and question-card ids are UUIDs. The
whole Phase-1 schema is created by migration `0001_initial` in the scaffold.

Migrations (Alembic revision ids = file names, linear): `0001_initial` (S0), `0002_resume_attempts`
(2C), **`0003_away_mode`** (Phase 3, slice 3A), **`0004_living_projects`** (Phase 4, slice 4A),
**`0005_hardening`** (Phase 5, slice 5A), **`0006_multi_tenant`** (Round 2 R2, slice R2-A),
**`0007_repo_changes`** (Round 2 R3, slice R3-B), **`0008_code_asks`** (Round 2 R4, slice R4-D). Every field
below marked "(0003)", "(0004)", "(0005)", "(0006)", "(0007)" or "(0008)" is added by that migration; each
migration has a working `downgrade()`. No build applies a migration to the dev
database (spec/roadmap.md → Phases preamble). From `0005` on every migration is **expand-only** in its
release (spec/architecture.md → Conventions → "Migrations (expand/contract)").

**`0005_hardening`** (all expand; the Phase 4 image keeps working on it while `migrate` runs before the
service deploy):
- `builds.bundle_kind` text, nullable, no default — check constraint `bundle_kind IN ('repo','base','none')`
  (NULL allowed).
- `builds.intake_lease_until` timestamptz, nullable.
- `builds.parked_at` timestamptz, nullable.
- index `ix_web_sessions_expires_at` on `web_sessions (expires_at)` (hourly pruning).
- function + trigger `builds_root_default` (`BEFORE INSERT ON builds FOR EACH ROW`: `NEW.root_build_id :=
  COALESCE(NEW.root_build_id, NEW.id)`, plpgsql, Postgres 14-compatible) — an insert that omits
  `root_build_id` (a Phase 3 image) works again (M9).
- `downgrade()`: drops the trigger, function, index, constraint and the three columns.
No data backfill: a NULL `bundle_kind` is resolved lazily (below).

**`0006_multi_tenant`** (Round 2 R2, slice R2-A; all expand — the R1 image keeps working on it while
`migrate` runs before the service deploy; design: spec/architecture.md → "Multi-tenant (Round 2 R2)"):
- `builds.claude_pool` text, nullable, no default; index `ix_builds_claude_pool_status` on
  `builds (claude_pool, status)`.
- new table `claude_pool_status` (below) with check constraint `ck_claude_pool_status_state`
  (`state IN ('ok','near_limit','limited')`).
- backfill (plain `UPDATE`/`INSERT`, no drop/rename): `UPDATE builds SET claude_pool = 'owner' WHERE status
  IN ('running','waiting','paused') AND claude_pool IS NULL` (before R2 only the owner tenant could build,
  so every slot holder ran on the owner login); `INSERT INTO claude_pool_status (pool, state, resets_at,
  message, updated_at) SELECT 'owner', state, resets_at, message, updated_at FROM claude_status WHERE state
  <> 'ok' AND resets_at > now() ORDER BY resets_at DESC LIMIT 1 ON CONFLICT (pool) DO NOTHING` (a live
  limit carries over; an expired or `ok` row is not copied).
- `claude_status` is **not** dropped or renamed (expand-only): R2 code stops reading and writing it; a
  contract migration in a later release drops it (follow-up, not part of R2).
- `downgrade()`: drops the index, `builds.claude_pool` and `claude_pool_status`.

**`0007_repo_changes`** (Round 2 R3, slice R3-B; all expand — the R2 image keeps working on it while
`migrate` runs before the service deploy; design: spec/architecture.md → "GitHub via Zer0 (Round 2 R3)"):
- `builds.kind` text, **not null, server default `'mvp'`** (every existing row reads `mvp`, an R2 insert
  that omits it gets `mvp`); check constraint `ck_builds_kind` (`kind IN ('mvp','repo_change')`).
- new table `repo_changes` (below) with check constraint `ck_repo_changes_next_session`
  (`next_session IN ('plan','change')`), FK `build_id → builds.id ON DELETE CASCADE`, FKs `approved_by`,
  `acting_user_id → users.id`, index `ix_repo_changes_tenant` on `(tenant)`, partial index
  `ix_repo_changes_watch` on `(next_watch_at) WHERE watch_until IS NOT NULL`, partial index
  `ix_repo_changes_publish` on `(next_publish_at) WHERE next_publish_at IS NOT NULL`.
- new table `zer0_delegations` (below), FK `user_id → users.id ON DELETE CASCADE`, index
  `ix_zer0_delegations_expires_at` on `(expires_at)`.
- No backfill, no rename, no drop. Two new **status values** (`awaiting_approval`, `publishing`) need no DDL
  (`builds.status` is plain text without a check constraint).
- `downgrade()`: drops `zer0_delegations`, `repo_changes` (with their indexes) and `builds.kind` with its
  constraint. A downgrade with repo-change rows present first deletes them (`DELETE FROM builds WHERE kind =
  'repo_change'` — events, cards and notifications of those builds go with them through the existing
  delete order in the migration), so the R2 image never meets an unknown status. > **Assumed:** acceptable —
  a downgrade is a local/scratch operation; production rollback keeps the schema (spec/architecture.md → "R3
  deploy plan").

**`0008_code_asks`** (Round 2 R4, slice R4-D; all expand — the R3 image keeps working on it while `migrate` runs
before the service deploy; design: spec/architecture.md → "Zer0 MCP (Round 2 R4)"):
- new table `code_asks` (below) with check constraint `ck_code_asks_status` (`status IN
  ('queued','running','answered','failed')`), FK `user_id → users.id ON DELETE CASCADE`, index
  `ix_code_asks_tenant_created` on `(tenant, created_at)`, index `ix_code_asks_status_created` on `(status,
  created_at)`, index `ix_code_asks_reuse` on `(tenant, repo_id, base_sha)`.
- No change to any existing table or value (a question is not a build: no `builds.kind` value is added).
- `downgrade()`: drops `code_asks` with its indexes (the snapshots under `asks/` stay in storage until the
  hourly prune of an R4 image or a person removes them — Assumed acceptable for a scratch downgrade).

## Entities

### users
| Field | Type | Notes |
|---|---|---|
| id | uuid | pk |
| tenant | text | Zer0 tenant slug, e.g. `smalltech` (Round 2 R2: any tenant whose member signed in — `^[a-z0-9][a-z0-9-]{1,30}$`; one row per (tenant, person), so a person in two tenants has two rows) |
| sub | text | Zer0 `sub` (`u_…`); dev login uses `dev:<email>` |
| email | text | display only |
| name | text | display |
| picture | text, nullable | |
| created_at, last_login_at | timestamptz | |
| notify_default | bool, default false | (0003) the person's last choice of "Notify me in Slack"; pre-ticks the idea form |
Unique (`tenant`, `sub`). Never matched by email. (Phase 4) A person first seen through the Zer0 MCP
surface gets a row from the verified identity claims (`linked: true` only — spec/architecture.md →
"Zer0 MCP surface"); `last_login_at` is NOT NULL, so that row gets `created_at = last_login_at = now`
(a later web sign-in refreshes it).

### web_sessions
| Field | Type | Notes |
|---|---|---|
| id_hash | text | pk; SHA-256 hex of the 32-byte random cookie value |
| user_id | uuid | → users |
| role | text | `viewer` \| `editor` \| `admin` (from the ID token / dev form at sign-in) |
| csrf_token | text | random, compared in constant time |
| created_at, expires_at | timestamptz | 7-day lifetime; Phase 5 (M4): **12 h** for new sessions (existing rows keep theirs). Rows expired more than 24 h ago are deleted by the tick's hourly pruning |

### builds
| Field | Type | Notes |
|---|---|---|
| id | text | pk, `b_` + 10 lowercase base32 chars; used in URLs `/b/<id>` and `/apps/<id>/` |
| tenant | text | |
| created_by | uuid | → users |
| idea | text | the person's own words, 10–4000 chars |
| scope | text | `phase1` (default) \| `full` |
| skip_intake | bool | "Just build it" |
| intake_round | int | rounds asked so far (0 before the first) |
| title, brief, phase1_path | text, nullable | from the brief |
| assumptions | jsonb list[str] | brief assumptions + every timed-out/let-code0-decide answer |
| status | text | see lifecycle |
| stage | text, nullable | latest stage highlight value (spec/agent.md §6). Round 2 R3 adds the `Stage` values `repo_plan`, `awaiting_approval`, `repo_work`, `repo_test`, `repo_shots`, `publishing` (a repo change's rail) |
| claude_session_id | text, nullable | the build session, for `--resume` |
| runner_ref | text, nullable | `local:<pid>` (Phase 2: Cloud Run execution name) |
| bridge_token_hash | text, nullable | SHA-256 of the per-build ask-bridge token; at the terminal transition it becomes `retired:<sha256>` (dead for the ask bridge, still accepted by `POST /internal/builds/{id}/finished` for 1 h and by `GET …/state`). Phase 4: null from dispatch until the worker's claim mints it; cleared again when an interrupted build is re-queued and by a hint & retry |
| cancel_requested | bool | set by Cancel; the worker polls it |
| heartbeat_at | timestamptz, nullable | worker liveness, every 30 s |
| paused_until | timestamptz, nullable | while `paused` |
| paused_seconds | int | total time spent paused |
| resume_attempts | int, default 0 | times the dispatcher re-queued the build to resume from its checkpoint after an interruption (max 2, `queue.MAX_RESUMES`; migration `0002_resume_attempts`, slice 2C) |
| failure_kind | text, nullable | spec/agent.md §8 |
| failure_reason | text, nullable | the plain-English sentence |
| output_tail | text, nullable | ≤ 40 readable lines, failed builds only |
| result_summary | text, nullable | the agent's final `CODE0_DONE …` line |
| demo_status | text | `none` \| `ready` (a partial demo is not a status: it is derived from events, see "Partial demo") |
| last_seq | int | highest event seq for this build |
| created_at, queued_at, started_at, finished_at, updated_at | timestamptz, nullable where not yet reached | |
| answer_timeout_min | double precision, nullable | (0003) per-build needs-you timeout; one of 5, 15, 30, 60, 120, 240, 480; null = `CODE0_ANSWER_TIMEOUT_MIN`. Set at creation only |
| notify | bool, default false | (0003) send this build's notifications to its creator |
| notify_cursor | int, default 0 | (0003) highest event seq the notification sweep has looked at; set to `last_seq` when `notify` is switched on, so earlier events never notify |
| retry_count | int, default 0 | (0003) hint & retry attempts used (max `CODE0_MAX_RETRIES`, default 3) |
| retry_pending | bool, default false | (0003) set by a retry; the next worker start runs the retry path (spec/agent.md §4.7) and clears it (Phase 3: the worker; Phase 4: the claim) |
| hints | jsonb list, default `[]` | (0003) one entry per retry: `{hint, by: uuid, by_name, at, failure_kind, failure_reason}` (the failure it answered) |
| attempt_started_at | timestamptz, nullable | (0003) dispatch time of the current retry attempt: set only when a retry (`retry_pending`) is dispatched, cleared by the retry request, kept across interruption re-dispatches of the same attempt; the active-time cap (`CODE0_BUILD_MAX_HOURS`) counts from here. Null (never retried) → the attempt counts from `started_at` |
| parent_build_id | text, nullable | (0004) → builds; the revision this one changes (null for an original build) |
| root_build_id | text, not null | (0004) first build of the lineage; = `id` for an original (backfilled for existing rows) |
| revision | int, default 1 | (0004) 1 for an original, parent's + 1 for an iterate |
| change_request | text, nullable | (0004) the iterate request, 3–4000 chars, the person's own words; for a revision `idea` holds the same text and `title`/`brief`/`phase1_path`/`assumptions`/`scope`/`answer_timeout_min` are copied from the parent (`brief` falls back to the parent's `idea` when the parent has no brief); `notify` = the requester's `notify_default`, which is not written back |
| origin | text, default `web` | (0004) `web` \| `mcp` (started by Zer0 for a Slack user) |
| claim_hash | text, nullable | (0004) SHA-256 of the one-time worker claim code issued at dispatch (spec/architecture.md → "Worker isolation (B3)"); cleared when claimed |
| claim_expires_at | timestamptz, nullable | (0004) dispatch + 15 min |
| bundle_kind | text, nullable | (0005, H2/M7) which stored bundle is this build's code: `repo` (its own `repo.bundle`), `base` (a revision with no commit of its own yet: its `base.bundle`), `none` (a terminal build without code). Set to `base` by `create_revision`, to `repo` by the worker's checkpoint registration and by the `succeeded` transition. NULL = not known (pre-0005 rows): resolved by one storage lookup (`repo.bundle`, then `base.bundle`) and persisted only once the build is terminal — e.g. by the first `GET /api/builds/{id}` of a terminal build (spec/architecture.md → "A revision's code"). A hint & retry resets a stored `none` to NULL (the retry may produce code); `repo`/`base` stay |
| intake_lease_until | timestamptz, nullable | (0005, M1) while an intake round runs: now + 420 s; cleared when the round ends. A lease in the past is free |
| parked_at | timestamptz, nullable | (0005, H3) set when the worker exited on a usage-limit pause (status stays `paused`); cleared by the next worker's claim, by any terminal end (`finish()`) and by a retry — not by an interruption requeue. While set the build has no worker, no runner_ref, no bridge token |
| claude_pool | text, nullable | (0006, Round 2 R2) the Claude login pool the build was dispatched on: `owner` (the owner login) or `tenant:<tenant>` (its tenant's own login). Written by the dispatcher in the `queued → running` transaction; kept through `running`/`waiting`/`paused` (parked too — a parked build resumes on the same login) and on the terminal status; set to NULL by every transition to `queued` (interruption requeue, hint & retry). NULL on a slot holder (pre-R2 image) = the pool its tenant maps to now, written to the row at its next claim |
| kind | text, not null, default `mvp` | (0007, Round 2 R3) `mvp` (a build from an idea: intake, harness build, demo) \| `repo_change` (a change to an existing GitHub repo of the tenant → pull request; spec/capabilities/repo-change.md). Set at creation, never changed. A `repo_change` row has exactly one `repo_changes` row; its `title` = `"<owner/name>: <first line of the request>"` (≤ 120), `idea` = the request, `brief`/`phase1_path` null, `scope` `phase1`, `skip_intake` true, `bundle_kind` `base` from creation (its code is the cloned `base.bundle` until its first checkpoint), `demo_status` always `none` |
Index (`tenant`, `status`, `queued_at`). (0006) index (`claude_pool`, `status`). (0004) Unique (`root_build_id`, `revision`); index (`parent_build_id`). (0005) trigger `builds_root_default`.

### question_cards — the intake conversation and in-build questions
| Field | Type | Notes |
|---|---|---|
| id | uuid | pk |
| build_id | text | → builds |
| source | text | `intake` \| `build` |
| round | int, nullable | intake round number |
| ack | text, nullable | intake round's acknowledgement sentence |
| context | text, nullable | build cards: why the agent is asking (shown in the UI). Intake cards: internal only — the error card's usage-limit retry marker `usage_limit:<n>` (spec/agent.md §8); never sent to clients (API returns `context: null` for intake cards) |
| questions | jsonb | list of `{id, text, multi, options:[{label, description, default}]}` |
| status | text | `pending` \| `answered` \| `assumed` \| `error` \| `cancelled` |
| answers | jsonb, nullable | list of `{question_id, selected:[label], other: str\|null, assumed: bool}` |
| answered_by | uuid, nullable | → users |
| error | text, nullable | intake generation error (status `error`) |
| deadline_at | timestamptz | created_at + the build's `answer_timeout_min` (Phase 3), else `CODE0_ANSWER_TIMEOUT_MIN` |
| created_at, answered_at, consumed_at | timestamptz | `consumed_at`: intake loop has used the answers |

### events — the highlight timeline
| Field | Type | Notes |
|---|---|---|
| build_id | text | → builds; pk part |
| seq | int | pk part; 1..`builds.last_seq`, no gaps, no duplicates |
| kind | text | `stage`, `status`, `progress`, `subagent`, `gate_pass`, `gate_fail`, `commit`, `note`, `intake_round`, `brief_ready`, `needs_you`, `answered`, `assumed`, `paused`, `resumed`, `demo_ready`, `failed`, `done`, `cancelled`, `retry` (Phase 3: "Retry 1 — hint from <name>", detail `{attempt, hint_excerpt ≤ 80}`). Round 2 R3 (repo changes; all server-only): `approved` ("Plan approved by <name>", detail `{plan_version}`), `plan_revision` ("<name> asked for changes to the plan", detail `{plan_version, feedback_excerpt ≤ 80}`), `pr_opened` ("Pull request #12 opened" / "Draft pull request #12 opened — tests didn't pass", detail `{url, number, draft}`). The plan becoming ready is a `needs_you` event with detail `{plan: true, plan_version}` (title "The plan is ready for your approval") — so notifications, the needs-you strip and the timeline treat it like any needs-you |
| title | text | ≤ 120 chars, plain language |
| detail | jsonb | small structured extras (stage value, counts, card_id, resets_at, url; `commit`: `sha` = short sha) — never raw transcript |
| created_at | timestamptz | drives the timers |
| idem | text, nullable | (0004) worker-chosen idempotency key (`<execution>:<uuid4 per worker run>:<n>`, ≤ 200 chars) so a retried `POST /internal/builds/{id}/events` never appends twice; partial unique index (`build_id`, `idem`) where `idem` is not null |
`seq` is assigned only by `events.append`, in the same transaction that increments `builds.last_seq`
(row lock on the build), so writers in different processes (server, worker) never collide. From Phase 4
(B3) the worker never writes rows itself: its events arrive through the internal API and the service
appends them.

### notifications — the outbox (0003)
| Field | Type | Notes |
|---|---|---|
| id | uuid | pk |
| build_id | text | → builds |
| event_seq | int | the event that triggered it; unique (`build_id`, `event_seq`) — a second sweep can't send twice |
| tenant | text | |
| recipient_sub | text | the build creator's `users.sub` (Zer0 `sub`; `dev:<email>` for dev users — Zer0 will answer `delivered: false`) |
| kind | text | `needs_you` (event kind `needs_you`) \| `succeeded` / `failed` (event kind `status` with `detail.status` = `succeeded` / `failed` — exactly one per terminal transition, whoever records it) |
| status | text | `pending` \| `sent` \| `failed` \| `skipped` (notifier `none` → `last_error = notifier_none`; the build's `notify` switched off while the row was pending → `notify_off`). A message that cannot be composed → that row alone `failed` (`compose_error`) |
| attempts | int, default 0 | max 5 (the 5th failed attempt → `failed`) |
| next_attempt_at | timestamptz | due time; a claim pushes it out by a 60 s lease while the send runs; after a transient failure backoff 30 s, 2 min, 8 min, 30 min |
| last_error | text, nullable | short reason (`http_503`, `no_slack_link`, `notify_off`, `compose_error`, …), never a body or token |
| created_at, sent_at | timestamptz, sent_at nullable | |
Index (`status`, `next_attempt_at`).

### tenant_settings — per-tenant Claude login (0004)
| Field | Type | Notes |
|---|---|---|
| tenant | text | pk |
| claude_token_ciphertext | bytea, nullable | `db` store only: Fernet(`CODE0_CREDENTIALS_KEY`) of the `claude setup-token` value; null with the `secretmanager` store (the value lives in secret `code0-claude-token-<tenant>`) |
| claude_token_set | bool, default false | a token is stored (either store). Round 2 R2: the Claude login policy reads this flag (never the secret) to decide a non-owner tenant's pool — set → `tenant:<t>`, else the shared `owner` pool |
| claude_token_updated_at | timestamptz, nullable | |
| claude_token_updated_by | uuid, nullable | → users |
| check_ok | bool, nullable | result of the last "Test login"; `check_ok`/`check_at`/`check_message` are cleared whenever a token is saved or removed |
| check_at | timestamptz, nullable | |
| check_message | text, nullable | plain sentence, never CLI output that could echo the token |

### exports — GitHub exports (0004)
| Field | Type | Notes |
|---|---|---|
| id | uuid | pk |
| build_id | text | → builds; the revision exported |
| root_build_id | text | lineage; at most one `pending`/`running` export per lineage (partial unique index) |
| repo_full_name | text, nullable | `smallTechOrg/<slug>-<root id>` (Round 2 R3: `<the tenant's GitHub organisation>/<slug>-<root id>` — the org Zer0's borrowed token names, `github_account`); set as soon as the repo is resolved. Later exports of the lineage reuse the repo of the latest export that has one, whatever its status (recreated under the same name if it was deleted on GitHub) |
| repo_url | text, nullable | GitHub `html_url` |
| pushed_sha | text, nullable | full sha of the revision's `main` that was pushed |
| status | text | `pending` \| `running` \| `done` \| `failed`; a `pending`/`running` row older than 15 min is marked `failed` ("The export was interrupted. Try again.") at service start, on read, and on the lineage's next export |
| error | text, nullable | plain sentence |
| created_by | uuid | → users |
| created_at, finished_at | timestamptz, finished_at nullable | |

### claude_status — one row per tenant (until Round 2 R2)
| Field | Type | Notes |
|---|---|---|
| tenant | text | pk |
| state | text | `ok` \| `near_limit` \| `limited` |
| resets_at | timestamptz, nullable | |
| message | text | e.g. "Usage limit hit, resumes ~14:30" |
| updated_at | timestamptz | `limited` with `resets_at` in the past reads as `ok` |
Round 2 R2: no longer read or written (replaced by `claude_pool_status`); kept for the expand-only rule
and dropped by a later contract migration.

### claude_pool_status — one row per Claude login pool (0006, Round 2 R2)
| Field | Type | Notes |
|---|---|---|
| pool | text | pk; `owner` \| `tenant:<tenant>` |
| state | text, not null, server default `'ok'` | `ok` \| `near_limit` \| `limited` (check constraint) |
| resets_at | timestamptz, nullable | |
| message | text, not null, server default `''` | e.g. "Usage limit hit, resumes ~14:30" |
| updated_at | timestamptz, not null, server default `now()` | `limited`/`near_limit` with `resets_at` in the past reads as `ok` (and the watchdog resets it) |
The `owner` row is shared by the owner tenant and every tenant on the fallback, so a limit hit by any of
them pauses all of them (one Pro subscription). A worker's report from a fallback tenant's build is clamped
to `now + 5 h` for this row (spec/architecture.md → "Login pools").

### repo_changes — one row per repo-change build (0007, Round 2 R3)
| Field | Type | Notes |
|---|---|---|
| build_id | text | pk; → builds (`kind = 'repo_change'`), on delete cascade |
| tenant | text, not null | = `builds.tenant` (denormalised for the per-tenant cap and the isolation tests) |
| repo_full_name | text, not null | `owner/name` exactly as GitHub returned it at creation |
| repo_id | bigint, not null | GitHub's repo id (a renamed repo keeps it; publish refuses if the name now answers with another id) |
| repo_url | text, not null | GitHub `html_url` |
| base_branch | text, not null | the repo's default branch at creation |
| base_sha | text, not null | 40 hex: that branch's head when code0 cloned it — the plan and the work start here |
| branch | text, not null | `code0/<build_id>` — the only ref code0 ever pushes for this change |
| request | text, not null | the person's change request, 10–4000 chars after `usertext.strip_user_tags` |
| next_session | text, not null, default `plan` | `plan` \| `change` (check): which worker session the next dispatch runs. `plan` at creation and after "Ask for changes"; `change` after approval |
| plan | jsonb, nullable | the latest `RepoPlan` (spec/agent.md §4.11), as validated by the service |
| plan_version | int, not null, default 0 | +1 each time a plan is stored (1 = first plan) |
| plan_mock_key | text, nullable | `builds/<id>/shots/mock-<plan_version>.png` when the worker rendered the plan's design mock |
| plan_note | text, nullable | why there is no mock picture (plain sentence), else null |
| detected_test | jsonb, nullable | `{command: str \| null, rule: str}` — the worker's deterministic test detection (spec/agent.md §4.11) |
| feedback | jsonb, not null, default `[]` | "Ask for changes" history: `[{text, by: uuid, by_name, at, plan_version}]` (≤ 3 entries) |
| approved_by | uuid, nullable | → users |
| approved_at | timestamptz, nullable | |
| approved_plan_version | int, nullable | the version the editor approved; the change session gets exactly that plan |
| acting_user_id | uuid, nullable | → users: whose Zer0 delegation the service uses for this change's GitHub **writes** (push, pull request, body updates): the approver, replaced by whoever presses "Try again" on a stuck publish. Reads before approval use the requesting user |
| result | jsonb, nullable | the worker's `RepoResult` (head, summary, risks, tests, screenshots) |
| pushed_sha | text, nullable | the head code0 pushed to `refs/heads/code0/<id>` |
| pr_number | int, nullable | |
| pr_url | text, nullable | GitHub `html_url` of the pull request |
| pr_draft | bool, nullable | as opened (draft iff the repo's tests did not pass) |
| ci | jsonb, nullable | `{total, success, failure, pending, failing: [name ≤ 5], checked_at}` from check runs + commit statuses on `pushed_sha` |
| preview_url | text, nullable | the repo's own preview/staging deploy for the branch, when its CI reports one (https only) |
| watch_until | timestamptz, nullable | PR opened + 30 min: until then the watcher refreshes `ci` / `preview_url` and the PR body |
| next_watch_at | timestamptz, nullable | next watcher visit (≥ 60 s apart) |
| watch_note | text, nullable | why watching stopped early (e.g. "GitHub access ran out") |
| publish_attempts | int, not null, default 0 | automatic publish attempts so far |
| next_publish_at | timestamptz, nullable | when the tick retries a stuck publish; null = not scheduled (none pending, or the 24 h automatic window is over — "Try again" only) |
| publish_error | text, nullable | the plain sentence of the last failed publish attempt; cleared on success |
| shots_key | text, not null | 43-char url-safe random (32 bytes): the secret path part of this change's public screenshot URLs (`/shots/<id>/<key>/<name>`) |
| created_at, updated_at | timestamptz, not null | |

The change's visible **state** is derived, never stored (spec/api.md → `repo_change.state`): `planning` (queued /
running with `next_session = plan`), `awaiting_approval`, `working` (queued / running / waiting / paused with
`next_session = change`), `testing` (working and the latest stage event is `repo_test`), `publishing`, `pr_open`
(`succeeded`), `failed`, `cancelled`.

### zer0_delegations — one Zer0 delegation per person (0007, Round 2 R3)
| Field | Type | Notes |
|---|---|---|
| user_id | uuid | pk; → users (one row per (tenant, person), as `users`), on delete cascade |
| tenant | text, not null | = the user's tenant; the access layer refuses a row whose tenant differs from the build or session it is used for |
| ciphertext | bytea, not null | Fernet ciphertext of the opaque `z0d_…` delegation Zer0 issued for this person's ID token at sign-in; the key is derived from `CODE0_SESSION_SECRET` (HKDF-SHA256, info `code0 zer0 delegation v1`), so no new secret |
| expires_at | timestamptz, not null | now + Zer0's `expires_in` (12 h for an ID-token subject) |
| created_at | timestamptz, not null | |
A new sign-in replaces the row (upsert). Never sent to a client, never logged. Logging out of code0 keeps it
(an approved change may still need it to open its pull request; "sign out everywhere" in Zer0 revokes it at
Zer0). Rows expired more than 24 h ago are deleted by the tick's hourly pruning.
**Round 2 R4:** a row can also come from an MCP call: when a GitHub-using tool finds no row with more than 10
minutes left, code0 exchanges that call's `X-Zer0-Identity` for a **30-minute** delegation (Zer0 identity.md
C.1) and writes it only when its `expires_at` is later than the stored row's (an identity delegation never
shortens a sign-in one). No new column: the source is logged (`event=zer0_exchange … source=identity`), not
stored.

### code_asks — one code question asked through Zer0 (0008, Round 2 R4)
| Field | Type | Notes |
|---|---|---|
| id | text | pk, `a_` + 10 lowercase base32 chars (`[a-z2-7]`) |
| tenant | text, not null | the identity's tenant |
| user_id | uuid, not null | → users (on delete cascade); the asker — the only person who can read it |
| repo_full_name | text, not null | `owner/name` as GitHub returned it |
| repo_id | bigint, not null | GitHub's repo id (snapshot reuse key) |
| repo_url | text, not null | GitHub `html_url` (file links are built from it) |
| base_branch | text, not null | the default branch read |
| base_sha | text, not null | 40 hex: its head when the snapshot was made |
| question | text, not null | 5–2000 chars after trimming and `usertext.strip_user_tags` |
| status | text, not null | `queued` (snapshot stored, worker started) \| `running` (claimed) \| `answered` \| `failed` (check) |
| claude_pool | text, not null | the login pool `policy.decide(tenant, "ask")` chose; the claim's Claude env comes from it |
| claim_hash | text, nullable | SHA-256 of the one-time claim code; cleared when claimed |
| claim_expires_at | timestamptz, nullable | creation + 15 min |
| token_hash | text, nullable | SHA-256 of the ask token minted at the claim; `retired:<sha256>` once answered or failed |
| runner_ref | text, nullable | `local:<pid>` / `cloudrun:…/executions/<name>` |
| answer | text, nullable | ≤ 3000 chars, redacted by the service |
| files | jsonb, not null, default `[]` | `[{path, line}]` ≤ 20 — the files the answer cites (links are derived) |
| failure_kind | text, nullable | `usage_limit` \| `auth` \| `timeout` \| `too_big` \| `crashed` \| `internal` (from the worker) \| `deadline` \| `start_failed` (service) — sentences in spec/agent.md §4.12 |
| error | text, nullable | the plain sentence shown when `failed` |
| created_at | timestamptz, not null | |
| started_at, finished_at | timestamptz, nullable | |
Rows (and their `asks/<id>/` objects) older than 24 h are deleted by the tick's hourly prune. A question never
appears in the builds list, the UI or notifications.

## Build lifecycle

```
intake ──brief──► queued ──dispatch──► running ◄──► waiting   (needs-you card open)
   │                 │                    │  ◄──► paused    (usage limit, until paused_until)
   │                 │                    ├──► succeeded   (demo verified, demo_status=ready)
   │                 │                    └──► failed      (failure_kind set)
   └──cancel─────────┴──cancel────────────┴──► cancelled
```
`running`, `waiting`, `paused` hold the tenant's single build slot (Round 2 R2: the single slot of the
build's **Claude login pool**, `builds.claude_pool` — the shared `owner` pool or the tenant's own
`tenant:<t>`; "tenant's queue" below reads "pool's queue" from R2). Terminal: `succeeded`, `failed`,
`cancelled`. Every transition writes a `status` event.

Phase 2 (slice 2C) adds one back-edge: `running`/`waiting`/`paused` ──interrupted, checkpoint present,
`resume_attempts` < 2──► `queued` (status event "Interrupted — resuming from the last checkpoint",
`resume_attempts` + 1, original `queued_at` kept so it is first in the tenant's queue, pending build cards
cancelled, open pause accounted). Without a checkpoint, or with the attempts used up, an interruption ends
in `failed` (`interrupted`) as before. See spec/agent.md §4.6.

Phase 3 (slice 3D) adds the hint & retry back-edge: `failed` ──retry(hint) by an editor,
`retry_count` < `CODE0_MAX_RETRIES`──► `queued`. In one transaction: the current failure is appended
to `hints` with the hint, `retry_count` + 1, `retry_pending = true`, `failure_kind`/`failure_reason`/
`output_tail`/`finished_at` cleared, `cancel_requested = false`, `resume_attempts = 0`,
`queued_at = now` (back of the tenant queue), `attempt_started_at = null`, a `retry` event and a `status`
event "Retrying with your hint". The dispatch that starts the retry sets `attempt_started_at = now`. The
build keeps its id, demo URL, events, timers (total time keeps counting; the active-time cap restarts at
`attempt_started_at`) and storage. See spec/agent.md §4.7.

Phase 4 revisions: an iterate request on a terminal build creates a **new** build row (new id, own
demo URL, own events) with `parent_build_id` = that build, `root_build_id` = its root, `revision` + 1,
status `queued` directly (no intake: the change request is the brief's addendum). The parent is never
modified. Only the lineage's highest revision can be iterated, and only while no other revision of the
lineage is non-terminal. See spec/agent.md §4.8.

Phase 5 (H3) — **parked**: a usage-limit pause no longer keeps a worker alive. `running` ──limit──►
`paused` (worker still alive, checkpointing) ──worker exits──► `paused` with `parked_at` set (no worker,
slot still held) ──dispatcher, after `paused_until`, tenant not limited──► `running` (a new worker; open
pause accounted, `resumed` event "Resumed after the usage limit"). Parking never changes `resume_attempts`.
A parked build can be cancelled at once and fails `usage_limit_stuck` past 24 h of total pause.

**Allowed edges (Phase 5, M8 — `builds.lifecycle.ALLOWED`; every status change goes through
`lifecycle.transition`, which refuses any other edge and writes nothing):**

| From | To |
|---|---|
| `intake` | `queued` (brief), `cancelled` (person, or idle > `CODE0_INTAKE_IDLE_DAYS`), `failed` (internal) |
| `queued` | `running` (dispatch — a parked `paused` build goes `paused → running` instead), `cancelled`, `failed` (any server-side failure before dispatch; a runner or claim failure happens after dispatch: `running → failed`) |
| `running` | `waiting`, `paused`, `queued` (interrupted → resume), `succeeded`, `failed`, `cancelled` |
| `waiting` | `running`, `paused`, `queued` (interrupted), `succeeded` (pending cards cancelled), `failed`, `cancelled` |
| `paused` | `running` (resume, or re-dispatch of a parked build), `queued` (interrupted, not parked), `failed`, `cancelled` |
| `failed` | `queued` (hint & retry) |
| `succeeded`, `cancelled` | — (terminal) |

`paused → paused` is not an edge (a second pause report while paused is `applied: false`); parking is a
field change inside `paused`, not a status edge.

**Round 2 R3 — repo changes (`kind = 'repo_change'`).** Two new non-terminal statuses that **hold no slot**
(`SLOT_STATUSES` unchanged): `awaiting_approval` (a plan waits for an editor) and `publishing` (the work is
done; the service is pushing the branch and opening the pull request).

```
queued ─dispatch─► running (plan session) ──plan stored──► awaiting_approval ──approve──► queued ─► running (change session)
                     ▲                                        │   └─ask for changes─► queued ─► running (plan session) …
                     │                                        └─cancel / idle 7 days─► cancelled
running/waiting (change session) ──result stored──► publishing ──PR opened──► succeeded
                                                        ├─refused (workflow files, …)──► failed
                                                        └─cancel──► cancelled
```

New edges in `builds.lifecycle.ALLOWED` (all others unchanged; `lifecycle.transition` additionally refuses
these edges for `kind = 'mvp'` and refuses `running`/`waiting` → `succeeded` for `kind = 'repo_change'` —
a repo change succeeds only from `publishing`):

| From | To (added) |
|---|---|
| `running` | `awaiting_approval` (plan stored), `publishing` (result stored) |
| `waiting` | `publishing` (pending build cards cancelled first, as for `succeeded`) |
| `awaiting_approval` | `queued` (approve, or ask for changes), `cancelled` (person, or idle > `CODE0_INTAKE_IDLE_DAYS`), `failed` (internal) |
| `publishing` | `succeeded` (pull request opened), `failed` (`publish_refused`), `cancelled` |

Entering `awaiting_approval` or `publishing` retires the bridge token (like a terminal transition: the
retired token still works for `/finished` for 1 h) and frees the login-pool slot; `claude_pool` is kept
until the next `→ queued`, which sets it NULL as before. A repo change is resumable after an interruption
like a build; additionally a **plan** session needs no checkpoint (it restarts from `base.bundle`), so
an interrupted plan session is re-queued whenever `resume_attempts < 2`. Hint & retry and iterate do not
apply to repo changes (409, spec/api.md).

**Partial demo (Phase 3).** Not stored: `demos.partial.last_gated_commit(events)` walks the build's
events in `seq` order (`gate_pass` → ok; `gate_fail` → not ok; `commit` with a valid `detail.sha` while
ok → that commit is gated, then ok resets; a `commit` whose `detail.sha` is missing or not 4–40 hex
characters is ignored entirely) and returns the last gated commit. It is served at `/apps/<id>/` while
the build is `failed`, or retrying (`retry_count` > 0 and not yet terminal), and `demo_status` ≠ `ready`.
At most one demo runs per build: the demo manager's state is keyed by build id and records the ref it
serves (main or a sha); a partial demo extracts to `demos/<id>@<sha>/`.

## Storage layout (keys)

| Key | Content | Written |
|---|---|---|
| `builds/<id>/stream/<n>.jsonl` | raw stream-json lines, verbatim, as numbered chunks (local and cloud; each writer appends to its own chunk, `read_log` concatenates them in numeric order) | worker, every line |
| `builds/<id>/repo.bundle` | `git bundle create --all` of the workspace (Phase 5: on a usage-limit pause it also holds `refs/code0/wip`, the uncommitted work — spec/agent.md §4.10; `main` is never touched by it) | worker, after each commit + at the end (Phase 5: by the background uploader, latest wins) |
| `builds/<id>/state.json` | checkpoint: `{claude_session_id, last_seq, stage, phase, resume_attempts, repairs, transient_retries, head, session_snapshot, cwd, updated_at}` | with each bundle / session snapshot |
| `builds/<id>/claude-session.tar.gz` | the Claude session transcript only: `<session_id>.jsonl` + `<session_id>/…` (sub-agent transcripts, tool results) from `~/.claude/projects/<encoded cwd>/` — never credentials, settings, memory or other sessions | worker, with a checkpoint whenever the transcript changed (slice 2C); Phase 3: also on a failure before the first commit (so a retry can `--resume`) |
| `builds/<id>/base.bundle` | (Phase 4) a copy of the parent revision's code (its `repo.bundle`, or — Phase 5 — its own `base.bundle` when it has none), the starting point of an iterate revision and (Phase 5, H2) the revision's code until its first `repo.bundle`. (Round 2 R3) For a repo change: `git bundle create` of `refs/heads/<base_branch>` from the service's clone of the tenant's repo (history of the default branch only, no tags) | service, when the revision / repo change is created (the worker may only touch its own prefix) |
| `builds/<id>/shots/mock-<v>.png` | (Round 2 R3) the rendered design mock of plan version `v` (1–4), PNG ≤ 5 MB | worker (plan session), through a grant |
| `builds/<id>/shots/before-<n>.png`, `after-<n>.png` | (Round 2 R3) screenshots of page `n` (1–5) of the app at `base_sha` and at the branch head, PNG ≤ 5 MB | worker (change session), through a grant |
| `asks/<ask id>/tree.tar.gz` | (Round 2 R4) a code question's snapshot: `git archive --format=tar.gz` of the default branch's head from a depth-1 clone (files only, no `.git`); ≤ `CODE0_REPO_MAX_MB` | service (or a server-side copy of a recent snapshot of the same repo and head); the worker only reads it, through the one GET grant in its claim; deleted after 24 h |

From Phase 4 (B3) the worker reaches these keys only through short-lived signed URLs the service
issues for keys under its own `builds/<id>/` prefix; `LocalBucket` stores the log as numbered chunks
`stream/<n>.jsonl` like `GcsBucket` and `read_log` concatenates them in numeric order.

Local root: `{CODE0_DATA_DIR}/bucket/`. Workspaces (`{CODE0_DATA_DIR}/workspaces/<id>/`) and extracted
demos (`{CODE0_DATA_DIR}/demos/<id>/` — Phase 3: `demos/<id>@<sha>/` for a partial demo) are scratch,
not storage.

**Secrets outside the database (Phase 4):** with `CODE0_CREDENTIALS_STORE=secretmanager` a tenant's
Claude token is the latest enabled version of secret `code0-claude-token-<tenant>`; with `db` it is
`tenant_settings.claude_token_ciphertext`; the Fernet key (`CODE0_CREDENTIALS_KEY`) is never in the
database (locally: `{CODE0_DATA_DIR}/credentials.key`, mode 0600). Round 2 R2: code0 creates
`code0-claude-token-<tenant>` itself on a team admin's first save (labels `product=code0`,
`env=<CODE0_ENV>`, `code0_tenant=<tenant>`), so those secrets exist outside Terraform. The owner tenant's
stored token (if any) is the **owner login**, else `CLAUDE_CODE_OAUTH_TOKEN` (spec/architecture.md →
"Credentials").

## Retention
Demo SQLite data is ephemeral (lost when the demo stops). Removing a tenant's Claude login disables
every version of its secret / nulls the ciphertext. Phase 5 (L6) — per store:

| Data | Kept | How |
|---|---|---|
| `builds`, `events`, `question_cards`, `exports`, `tenant_settings`, `users` | indefinitely | the product's history (a few KB per build) |
| `web_sessions` | until 24 h after `expires_at` | hourly pruning in the tick (`DELETE … WHERE expires_at < now() - 24 h`) |
| `zer0_delegations` (Round 2 R3) | until 24 h after `expires_at` | the same hourly pruning |
| `repo_changes` (Round 2 R3) | indefinitely | history, like `builds` |
| `code_asks` + storage `asks/<id>/` (Round 2 R4) | 24 h after `created_at` | the hourly pruning in the tick (`asks.prune`): objects deleted first, then rows |
| `notifications` | 90 days after `created_at` for `sent` / `skipped` / `failed` rows; `pending` rows always | hourly pruning in the tick |
| storage `builds/<id>/stream/*` (raw logs), bundles, session snapshots | indefinitely by code0 | > **Assumed:** a GCS lifecycle rule (e.g. delete `stream/` chunks after 180 days) is the owner's call — documented in deploy/README.md, not applied by `deploy.sh` (PENDING-HUMAN) |
| Cloud Logging | the `_Default` bucket's 30 days | platform default |
