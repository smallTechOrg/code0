# Capability: Give a hint & retry (Phase 3)

## What It Does
Lets an editor rescue a failed build with a short hint: the same build goes back into the queue and continues from its last checkpoint with the hint in front of the agent.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Hint | text, 3–2000 chars | failure panel on the build page (`editor`+) | yes |
| The failed build's checkpoint (repo bundle, session snapshot, state) | files | storage `builds/<id>/…` | no (without one the retry starts from an empty repo) |
| Failure kind of the last attempt | enum | `builds.failure_kind` | yes |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Build back to `queued`, retry count + 1, hint history entry | record | `builds` |
| `retry` + `status` highlights; `resumed` "Retrying with your hint" | events | `events` |
| A resumed or fresh Claude session on the restored repo, prompted with `retry_with_hint.md` | CLI call (kind `retry`) | build worker |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Claude CLI | `--resume <session_id>` for session-level failure kinds, else a fresh session (spec/agent.md §4.7) | a resume that can't load the session falls back once to a fresh session; then the normal failure taxonomy applies |
| Storage | restore bundle + session snapshot | missing → fresh workspace / fresh session |

## Business Rules
- Only `failed` builds; at most `CODE0_MAX_RETRIES` (3) retries per build; editors only. (Phase 5) Only the latest revision of a project can be retried — retrying an older one would fork its history ("Retry the latest revision: <id>").
- The build keeps its id, page, demo URL, timeline and commits; the retry goes to the back of the tenant's queue (Round 2 R2: of its Claude login's queue).
- The active-time cap restarts for each attempt; total time keeps counting.
- The hint is the person's guidance: it wins over the brief where they conflict but never over code0's binding rules.
- While retrying, the last gated commit stays available as the partial demo.

## Success Criteria
- [ ] `POST /api/builds/<id>/retry` on a `succeeded` build → 409; the fourth retry → 409; a viewer → 403; a 2-char hint → 422.
- [ ] With the fake CLI, a build failed `agent_blocked` after one commit retries with `--resume <its session id>`, the prompt contains the hint inside `<user_text>`, and the build ends `succeeded` with the earlier commit still in its history.
- [ ] A build failed `crashed` retries with a fresh session whose prompt is the build prompt followed by the retry prompt.
- [ ] Real e2e (`tests/e2e/test_hint_retry.py`): a build blocked on a missing "unlock word" fails, is retried with a hint carrying a random word, and its demo page shows that word.
