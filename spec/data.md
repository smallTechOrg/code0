# Data Model — code0

Two places hold data:
- **Database** (Postgres database `code0`; tests use `code0_test`): high-level records only — people,
  sessions, builds, the intake/question conversation, highlight events, status and timers.
- **Storage** ("bucket": a local directory in Phase 1, a cloud bucket in Phase 2): full detail — the raw
  agent stream log and the MVP repo snapshot.

All timestamps are UTC, timezone-aware. All ids are opaque strings to clients: build ids are `b_` + 10
lowercase base32 characters (`[a-z2-7]`), stored as `text`; user and question-card ids are UUIDs. The
whole Phase-1 schema is created by migration `0001_initial` in the scaffold.

## Entities

### users
| Field | Type | Notes |
|---|---|---|
| id | uuid | pk |
| tenant | text | Zer0 tenant slug, e.g. `smalltech` |
| sub | text | Zer0 `sub` (`u_…`); dev login uses `dev:<email>` |
| email | text | display only |
| name | text | display |
| picture | text, nullable | |
| created_at, last_login_at | timestamptz | |
Unique (`tenant`, `sub`). Never matched by email.

### web_sessions
| Field | Type | Notes |
|---|---|---|
| id_hash | text | pk; SHA-256 hex of the 32-byte random cookie value |
| user_id | uuid | → users |
| role | text | `viewer` \| `editor` \| `admin` (from the ID token / dev form at sign-in) |
| csrf_token | text | random, compared in constant time |
| created_at, expires_at | timestamptz | 7-day lifetime |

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
| stage | text, nullable | latest stage highlight value (spec/agent.md §6) |
| claude_session_id | text, nullable | the build session, for `--resume` |
| runner_ref | text, nullable | `local:<pid>` (Phase 2: Cloud Run execution name) |
| bridge_token_hash | text, nullable | SHA-256 of the per-build ask-bridge token; at the terminal transition it becomes `retired:<sha256>` (dead for the ask bridge, still accepted by `POST /internal/builds/{id}/finished` for 1 h) |
| cancel_requested | bool | set by Cancel; the worker polls it |
| heartbeat_at | timestamptz, nullable | worker liveness, every 30 s |
| paused_until | timestamptz, nullable | while `paused` |
| paused_seconds | int | total time spent paused |
| resume_attempts | int, default 0 | times the dispatcher re-queued the build to resume from its checkpoint after an interruption (max 2, `queue.MAX_RESUMES`; migration `0002_resume_attempts`, slice 2C) |
| failure_kind | text, nullable | spec/agent.md §8 |
| failure_reason | text, nullable | the plain-English sentence |
| output_tail | text, nullable | ≤ 40 readable lines, failed builds only |
| result_summary | text, nullable | the agent's final `CODE0_DONE …` line |
| demo_status | text | `none` \| `ready` |
| last_seq | int | highest event seq for this build |
| created_at, queued_at, started_at, finished_at, updated_at | timestamptz, nullable where not yet reached | |
Index (`tenant`, `status`, `queued_at`).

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
| deadline_at | timestamptz | created_at + `CODE0_ANSWER_TIMEOUT_MIN` |
| created_at, answered_at, consumed_at | timestamptz | `consumed_at`: intake loop has used the answers |

### events — the highlight timeline
| Field | Type | Notes |
|---|---|---|
| build_id | text | → builds; pk part |
| seq | int | pk part; 1..`builds.last_seq`, no gaps, no duplicates |
| kind | text | `stage`, `status`, `progress`, `subagent`, `gate_pass`, `gate_fail`, `commit`, `note`, `intake_round`, `brief_ready`, `needs_you`, `answered`, `assumed`, `paused`, `resumed`, `demo_ready`, `failed`, `done`, `cancelled` |
| title | text | ≤ 120 chars, plain language |
| detail | jsonb | small structured extras (stage value, counts, card_id, resets_at, url) — never raw transcript |
| created_at | timestamptz | drives the timers |
`seq` is assigned only by `events.append`, in the same transaction that increments `builds.last_seq`
(row lock on the build), so writers in different processes (server, worker) never collide.

### claude_status — one row per tenant
| Field | Type | Notes |
|---|---|---|
| tenant | text | pk |
| state | text | `ok` \| `near_limit` \| `limited` |
| resets_at | timestamptz, nullable | |
| message | text | e.g. "Usage limit hit, resumes ~14:30" |
| updated_at | timestamptz | `limited` with `resets_at` in the past reads as `ok` |

## Build lifecycle

```
intake ──brief──► queued ──dispatch──► running ◄──► waiting   (needs-you card open)
   │                 │                    │  ◄──► paused    (usage limit, until paused_until)
   │                 │                    ├──► succeeded   (demo verified, demo_status=ready)
   │                 │                    └──► failed      (failure_kind set)
   └──cancel─────────┴──cancel────────────┴──► cancelled
```
`running`, `waiting`, `paused` hold the tenant's single build slot. Terminal: `succeeded`, `failed`,
`cancelled`. Every transition writes a `status` event.

Phase 2 (slice 2C) adds one back-edge: `running`/`waiting`/`paused` ──interrupted, checkpoint present,
`resume_attempts` < 2──► `queued` (status event "Interrupted — resuming from the last checkpoint",
`resume_attempts` + 1, original `queued_at` kept so it is first in the tenant's queue, pending build cards
cancelled, open pause accounted). Without a checkpoint, or with the attempts used up, an interruption ends
in `failed` (`interrupted`) as before. See spec/agent.md §4.6.

## Storage layout (keys)

| Key | Content | Written |
|---|---|---|
| `builds/<id>/stream/<n>.jsonl` | raw stream-json lines, verbatim (local: a single `0.jsonl` appended; cloud: numbered chunks) | worker, every line |
| `builds/<id>/repo.bundle` | `git bundle create --all` of the workspace | worker, after each commit + at the end |
| `builds/<id>/state.json` | checkpoint: `{claude_session_id, last_seq, stage, phase, resume_attempts, repairs, transient_retries, head, session_snapshot, cwd, updated_at}` | with each bundle / session snapshot |
| `builds/<id>/claude-session.tar.gz` | the Claude session transcript only: `<session_id>.jsonl` + `<session_id>/…` (sub-agent transcripts, tool results) from `~/.claude/projects/<encoded cwd>/` — never credentials, settings, memory or other sessions | worker, with a checkpoint whenever the transcript changed (slice 2C) |

Local root: `{CODE0_DATA_DIR}/bucket/`. Workspaces (`{CODE0_DATA_DIR}/workspaces/<id>/`) and extracted
demos (`{CODE0_DATA_DIR}/demos/<id>/`) are scratch, not storage.

## Retention
Kept indefinitely in Phase 1. Demo SQLite data is ephemeral (lost when the demo stops).
