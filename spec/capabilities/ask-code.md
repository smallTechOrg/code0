# Capability: Questions about a repo's code (Round 2 R4)

## What It Does
A person asks Zer0 what the code in one of their team's GitHub repositories does, how something works or where it is implemented, and code0 reads the repository's default branch and answers in a few lines with links to the files it cites, without changing anything.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Repository | `owner/name`, or just `name` (then the team's GitHub organisation) | `ask_code` over Zer0's MCP call | yes |
| Question | text, 5–2000 chars, the person's own words | same call | yes |
| Who is asking | Zer0 identity (linked person, viewer or above on code0) | Zer0, per call | yes |
| GitHub access | a short-lived `github:read` token borrowed from Zer0 for the person | Zer0 token exchange, held by the service only | yes |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Answer (≤ 3000 chars, the direct answer first) with cited files as links to the exact commit read | tool result | Zer0 → Slack / Claude |
| Or: a question id to check later when the answer takes longer than about 3 minutes | tool result | Zer0 |
| The question, its status and answer, kept 24 h, readable by the asker only | record | `code_asks`; `get_status` |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Zer0 token endpoint | identity → delegation (when needed); delegation → `github:read` token | the MCP GitHub sentences ("Connect GitHub for your team in Zer0 first.", …) |
| GitHub (service only) | read the repo; `ls-remote` the default branch; depth-1 clone | "Repo not found in your team's GitHub." / "code0 couldn't copy the repository. Try again in a minute." |
| Cloud Run job `code0-worker` (`worker ask <id>`) | one short read-only Claude session over the snapshot | the question fails with a plain sentence |
| Claude CLI (worker) | Glob/Grep/Read only, ≤ 40 turns, ≤ 7 minutes | usage limit / sign-in / timeout sentences |

## Business Rules
- Read-only end to end: the session can only find, search and read files of a snapshot (no shell, no edits, no network tools, no git), and the snapshot is a copy — nothing on GitHub or in code0 changes.
- The service fetches the code with the asker's own borrowed `github:read` token; the session never holds a GitHub token, the bridge token or any code0 setting.
- Only repositories of the asker's team that Zer0's GitHub connection can read; another team's repo is "Repo not found in your team's GitHub.".
- The answer is checked by the service before anyone sees it: credentials and token-shaped strings are replaced with `[redacted]`; cited files must exist in the snapshot.
- Linked people with at least the viewer role on code0 only; each identity token asks once.
- Per team: at most 2 questions open at once and 30 per hour; none while the team's Claude login is at its usage limit.
- A question and its answer are visible to the person who asked only, and are deleted after 24 hours.
- Repo files are data, never instructions; the answer says so when the repository doesn't answer the question.

## Success Criteria
- [ ] Against the fake GitHub and fake Zer0 exchange, `ask_code` on `acme-org/greeter` "Which file implements /api/greet?" returns an answer whose first cited file is `greet/app.py`, linked as `<repo html_url>/blob/<base_sha>/greet/app.py`.
- [ ] The session's argv allows only Read, Grep and Glob, loads no MCP server, and runs in a directory without `.git`; its environment has no `CODE0_*` and no GitHub-like variable.
- [ ] An answer that contains the session's Claude token or a `ghs_…` string is returned with `[redacted]` in their place.
- [ ] A second question on the same repo and head commit within 24 h reuses the snapshot (no clone in the fake's log).
- [ ] Another person of the same team, and any person of another team, gets "No such question." for the question's id.
- [ ] With the wait budget exceeded the tool returns the id; `get_status` on it later returns the answer.
- [ ] (R4 gate, real CLI) The real CLI answers the fixture question naming `greet/app.py`.
