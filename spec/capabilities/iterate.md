# Capability: Iterate on a build (Phase 4)

## What It Does
Turns a finished build into a living project: an editor describes a change in a chat box, and code0 builds it as a new revision that starts from the previous revision's code and gets its own demo link.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Change request | text, 3–4000 chars | "Iterate on this build" chat box (`editor`+) | yes |
| The latest revision's code | git bundle | storage `builds/<parent>/repo.bundle` — (Phase 5) or, for a revision that never committed (cancelled while queued, failed before its first commit), its `base.bundle` | yes |
| Project memory | parent brief, earlier change requests of the lineage, the repo's spec/ and HANDOFF.md | `builds`, the repo | yes |

## Outputs
| Output | Type | Destination |
|---|---|---|
| New revision (new build id, `revision` + 1, parent link, status `queued`) | record | `builds` |
| Starting code for the revision | git bundle | storage `builds/<new>/base.bundle` |
| Revision build: highlights, commits `iterate-<n>: …`, demo | as any build | `events`, storage, `/apps/<new>/` |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Storage | check + copy parent bundle → `base.bundle` (server-side copy) | 503 (code `internal`); no revision row is left behind |
| Claude CLI | fresh harness session with `prompts/iterate.md` (spec/agent.md §4.8) | the normal failure taxonomy; hint & retry works on revisions too |

## Business Rules
- Only from a terminal build that has code; only on the lineage's latest revision; one unfinished revision per lineage at a time (the same rule refuses a hint & retry of a revision while another revision of its lineage is unfinished). Refusals are 409s, checked in the order: no Claude login (Round 2 R2: the Claude login policy's refusal — a team without its own login builds on the shared owner login, so this only fires when no owner login exists), not finished, not the latest revision, another revision running, no code.
- A revision keeps the parent's brief (or the parent's idea when it has none) and takes the requester's "Notify me in Slack" default without changing it.
- The parent and its demo are never changed.
- (Phase 5) A revision that was cancelled before it started, or failed before its first commit, still has code: the code it started from. So the project never gets stuck — the next change request (or a download) works on it. Only the latest revision can be retried.
- No intake rounds: the change request is final; the agent may still ask a blocking question.
- Works on any repo with a `main` branch and a `code0.json`, built by code0 or not; a repo without `spec/` first gets a short spec of the app as it is. Importing an outside repo is out of scope in Phase 4.

## Success Criteria
- [ ] Iterating a non-latest revision → 409 naming the latest; iterating while a revision is running → 409.
- [ ] With the fake CLI, a revision's workspace contains the parent's commits, its prompt contains the change request in `<user_text>` and the earlier requests, and it ends `succeeded` with its own `/apps/<new>/`.
- [ ] Real e2e (`tests/e2e/test_iterate.py`): a seeded hand-written app (no spec/) gets a `/api/ping` endpoint returning a random word in revision 2, while the parent's `/api/ping` stays 404.
