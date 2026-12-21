# Capability: Autonomous build

## What It Does
Runs one queued build at a time as a headless, harness-guided Claude session that turns the brief into a committed MVP repo, reporting progress as rule-based highlights with timers, pausing for questions and usage limits, and ending in a verified demo or a plain-English failure.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Queued build (brief, scope, tenant) | record | `builds` | yes |
| Claude credential for the tenant | owner's Pro login / OAuth token (Round 2 R2: the team's own login, else the shared owner login, as chosen by the Claude login policy) | credential provider (spec/architecture.md) | yes |
| Answers to build questions | card answers | build page | no (timeout default) |
| Cancel | action | build page (`editor`+) | no |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Highlights (stage, subagent, progress, gate_pass, gate_fail, commit, needs_you, answered, assumed, paused, resumed, demo_ready, failed, done, status) | events | `events` |
| Status and timestamps (queued/started/finished, paused seconds, current stage) | record | `builds` |
| Build question cards | record | `question_cards` (source `build`) |
| Claude usage status (ok / near limit / limited until HH:MM) | record | `claude_status` (Round 2 R2: `claude_pool_status`, one row per Claude login) |
| Raw stream-json log | file | storage `builds/<id>/stream/…` |
| Repo snapshot (git bundle) at every commit and at the end | file | storage `builds/<id>/repo.bundle` |
| Failure kind, plain reason, output tail | record | `builds` |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Claude CLI | `claude -p … --output-format stream-json --verbose` with harness + code0 ask_user MCP tool (spec/agent.md §4–5) | classified per failure taxonomy (spec/agent.md §8) |
| Storage (local bucket / GCS later) | append log, put bundle | log append failure: logged, build continues; bundle failure: retried 3×, then build `failed` (`storage_error`) |
| Demo launcher | verify the snapshot boots under `/apps/<id>/` | up to 2 repair resumes of the Claude session; then `failed` (`demo_boot_failed`) |

## Business Rules
- One build runs per Claude login pool at a time (Round 2 R2; before R2: per tenant) (statuses `running`, `waiting`, `paused` hold the slot); others stay `queued` FIFO and show their position. (Round 2 R2: one build per **Claude login** at a time — a team with its own login has its own slot; the owner tenant and every team on the shared owner login share one slot, FIFO across those teams; the position is the place in that login's queue; the usage-limit state is per login, so a limit on the shared login pauses every team on it.)
- Default scope `phase1`: the build stops after the MVP's Phase 1 is committed and gated. `full`: continues through every phase in the MVP's roadmap.
- The UI never shows raw agent text or thinking; only highlights derived by fixed rules from the stream (spec/agent.md §6).
- When the agent asks a question: build status `waiting`, a "needs you" card appears; any `editor`+ may answer; "let code0 decide" or the `CODE0_ANSWER_TIMEOUT_MIN` timeout applies the default and records an `Assumed:` highlight; the build continues.
- On a Claude usage-limit hit: status `paused`, highlight "Paused: Claude usage limit, resumes ~HH:MM", the build's Claude login pool status set to limited (Round 2 R2: its row in `claude_pool_status`, shared by every team on the owner login; before R2: the tenant's Claude status); at reset + 60 s the same session resumes automatically. Paused time is excluded from active time but shown. (Phase 5: during the pause no build machine runs — the work, including uncommitted changes, is saved and a new build machine continues after the reset, within about a minute of it, whether or not anyone has code0 open; a pause never uses up a resume-after-interruption attempt.)
- (Phase 5) Queued builds start, intake deadlines turn into defaults and notifications go out even while nobody has code0 open (a scheduled tick every minute).
- A build exceeding `CODE0_BUILD_MAX_HOURS` of active time fails with `timeout`.
- Cancel stops the session and marks `cancelled` within 10 s; the repo snapshot so far is kept.
- On success the repo must contain a valid run manifest (spec/agent.md §4.4); code0 verifies the demo boots before marking `succeeded`.
- Failure shows: the failure kind's plain-English sentence, the last 40 readable output lines, and the stage it failed in.
- Total duration = finished (or now) − started; per-stage durations come from stage highlight timestamps; both update live.
- (Phase 3) Each build may set its own answer timeout (5 min – 8 h) at creation; it replaces `CODE0_ANSWER_TIMEOUT_MIN` for every intake and build card of that build.
- (Phase 3) A failed build can be retried with a hint (capability `hint-retry`) and may serve a partial demo (`demo-serving`).
- (Phase 4, B3) The build worker holds no database or storage credentials and no secrets: it claims its build with a one-time code and then acts only through the service's internal API with its per-build token, reading/writing only its own build's stored files through short-lived signed URLs (spec/architecture.md → "Worker isolation").

## Success Criteria
- [ ] Replaying `build_happy.jsonl` through the fake CLI yields, in order, highlights: `stage:build_started`, `stage:spec`, `stage:scaffold`, `subagent` (slice), `gate_pass` with "N passed", `commit`, `stage:verify`, `demo_ready`, `done`; status ends `succeeded` (with `verify_snapshot` monkeypatched to ok in unit tests; real in the phase e2e).
- [ ] Two builds queued back-to-back: the second stays `queued` (position 1) until the first is terminal, then starts within 5 s.
- [ ] A fake `ask_user` call creates a card and sets `waiting`; answering it via the API returns the chosen labels to the tool and status returns to `running`; with timeout 0.05 min the defaults are returned and an `assumed` highlight is written.
- [ ] Each rate-limit shape in spec/agent.md §7 sets `paused` with the parsed `resumes_at`; after the (test-shortened) wait the worker re-invokes the CLI with `--resume <session_id>` and status returns to `running`. (Phase 5: the first worker exits after parking — `parked_at` set, no live worker; after `paused_until` a tick starts a new worker that restores an uncommitted file saved before the pause, resumes with `--resume <session_id>`, and `resume_attempts` is still 0.)
- [ ] A `result` with `subtype: error_max_turns` ends `failed` with kind `max_turns` and the taxonomy sentence; `output_tail` holds the last readable lines.
- [ ] Cancel during a run: worker and CLI processes are gone within 10 s, status `cancelled`.
- [ ] (Phase 3) A build created with `answer_timeout_min: 5` gets cards whose `deadline_at` is 5 min after creation.
- [ ] (Phase 4) The worker process runs a full fake-CLI build with no database URL in its environment and `code0.db.engine` blocked from import; a grant request for another build's key is refused with 403.
- [ ] The raw log in storage contains every stream line; for a non-failed build, `GET /api/builds/{id}` and the events stream contain no `thinking` block content and no assistant `text` from the fixture (only highlight titles); a failed build exposes only `output_tail` (≤ 40 lines, no thinking).
