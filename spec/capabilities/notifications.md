# Capability: Notifications (Phase 3)

## What It Does
Tells a build's creator in Slack — through Zer0's Slack hub — when their build needs an answer, finishes, or fails, if they asked for it.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| "Notify me in Slack" choice | bool per build (+ remembered per person) | idea form, build page toggle; `true` for builds started from Slack (Phase 4) | yes |
| Triggering highlights | `needs_you` events; `status` events to `succeeded` / `failed` | `events` | yes |
| Recipient | the creator's Zer0 `sub` + tenant | `users` | yes |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Notification (title, plain text, build link, demo link, answer deadline) | HTTP POST | Zer0 notify endpoint (spec/api.md → "Outbound: Zer0 notify") |
| Delivery record (pending / sent / failed / skipped, attempts, short reason) | record | `notifications` |
| `event=notify` log line | JSON log | stdout |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Zer0 (PENDING-HUMAN: endpoint to be added by Zer0) | `POST /api/agents/notify`, HTTP Basic with code0's OIDC client credentials | 408/429/5xx/timeout: retried 4 times (30 s, 2 min, 8 min, 30 min) then `failed`; `delivered: false`/3xx/other 4xx: `failed` at once (spec/api.md → "Zer0 notify"); never blocks or fails the build |

## Business Rules
- Only the build's creator is notified; only for builds with notifications on.
- One notification per triggering event, ever (unique per build + event), even with two sweeps at once.
- Switching notifications on never sends anything for events that happened before the switch.
- Texts are fixed templates over build facts (spec/agent.md §11); no raw agent output, no secrets.
- `CODE0_NOTIFIER=none` records `skipped`; `log` writes the notification to the log only; `zer0` sends.
- On a scaled-to-zero deployment the success/failure notification is sent during the worker's "finished" call.

## Success Criteria
- [ ] With the fake Zer0 endpoint, a `notify=true` build produces exactly one POST for each `needs_you` event and each `status` event to `succeeded`/`failed`, with `recipient_sub` = the creator's `sub` and `dedupe_key` = `code0:<build_id>:<seq>`.
- [ ] A `notify=false` build produces no POST; switching it on later sends nothing for earlier events but sends the next one.
- [ ] Fake answers 503 then 202 → the row ends `sent` with 2 attempts; fake answers `{"delivered": false, "reason": "no_slack_link"}` → `failed` after 1 attempt.
- [ ] Two concurrent sweeps send each notification once.
- [ ] The client secret never appears in logs.
