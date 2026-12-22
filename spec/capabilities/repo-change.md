# Capability: Change an existing repo → pull request (Round 2 R3)

## What It Does
An editor picks one of their team's GitHub repositories and describes a change; code0 reads the repo, shows
a plan to approve, makes the change on its own branch, runs the repo's own tests, and opens a pull request
that the team reviews and merges themselves.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Repository | `owner/name`, picked from the repos the team's Zer0 GitHub connection can see | home page "Change a repo" (editor) | yes |
| Change request | text, 10–4000 chars, the person's own words | same form | yes |
| GitHub access | a short-lived token borrowed from Zer0 for the person (`github:read`; `github:code.write` for writes) | Zer0 token exchange, held by the service only | yes |
| Plan decision | Approve, or "Ask for changes" with feedback (3–2000 chars, ≤ 3 times) | build page (editor); (R4) Approve also through a Zer0 Confirm of `approve_repo_change` naming the plan version | yes |
| Notify in Slack | bool (defaults to the person's last choice) | same form; (R4) always on for a change started from Zer0 | no |
| (R4) Start / approve / publish from Zer0 | `start_repo_change {repo, request}`, `approve_repo_change {change_id, plan_version}`, `publish_repo_change {change_id}` | Zer0's MCP calls, each after a Confirm, run as the person who confirmed | no |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Plan card: summary, approach, files to touch, tests code0 will run, risks, open questions, a design-mock picture for UI changes, pages it will screenshot | record + PNG | build page (`repo_changes.plan`, `builds/<id>/shots/mock-<v>.png`) |
| Branch `code0/<build id>` with the change as commits on top of the default branch's head | git push (service) | the tenant's repo on GitHub |
| Pull request into the default branch — draft unless the repo's tests passed — with summary, test results, risks, before/after screenshots of affected pages, the repo's preview link when its CI reports one | GitHub PR | the tenant's repo |
| Timeline highlights, status, Slack notifications (plan ready, PR opened, failure) | events / outbox | build page, Slack via Zer0 |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Zer0 token endpoint | RFC 8693 exchange: the person's delegation → GitHub installation token (`audience=github`) | 409 with Zer0's plain reason ("Connect GitHub for your team in Zer0 first.", "Sign out and sign in again…", "…needs the editor role…"); 503 when Zer0 is down |
| GitHub REST (borrowed token, service only) | list installation repos; read repo; open/find/update pull request; read check runs, commit statuses, deployments | plain sentence; publishing is retried by the tick and by "Try again" |
| git smart-HTTP (borrowed token in git env config, service only) | clone the default branch (→ `base.bundle`); push `refs/heads/code0/<id>` only | plain sentence; never a force push |
| Claude CLI (worker) | plan session (read-only), change session, up to 2 test-fix rounds | the build fails with the taxonomy sentence (spec/agent.md §8) |
| Headless Chromium (worker) | render the mock; screenshot pages of the app at base and at head | no pictures; the PR says why |

## Business Rules
- All GitHub access goes through tokens borrowed from Zer0 for a person of the change's tenant; the worker never holds a GitHub token, and the service pushes only `refs/heads/code0/<id>` (never the default branch, never tags, never `--force`).
- code0 never merges, never closes, never changes repository settings, never edits `.github/workflows/**` (a change touching them is refused before any push), never creates cloud resources for the repo and never serves a `/apps` demo of it.
- A plan is never approved by a timeout: it waits for an editor (idle 7 days → cancelled). Only the approved plan version is worked on.
- The plan session cannot change the repo: whatever it writes is discarded before the plan is stored.
- The repo's own tests are found by fixed detection rules (any stack) or named in the approved plan; the PR is a **draft unless those tests passed** in code0's sandbox; "no tests found" and "couldn't run" are stated in the PR.
- Screenshots are taken only when the plan names pages and a run command and the app starts in the sandbox within 5 minutes; they are served at unguessable public links (like demos) so GitHub can show them.
- Each tenant uses only its own Zer0 connection: repos, tokens and changes of one team are invisible to every other team (404 / "Repo not found in your team's GitHub.").
- At most 5 unfinished repo changes per team; a repo over 500 MB, an empty or an archived repo is refused.
- (R4) From Zer0 the same rules hold: a change starts, is approved and is published only by a linked editor confirming in Zer0; approval names the exact plan version the person saw; when the approver's GitHub access has run out before publishing (Zer0 lends it for 30 minutes from Slack), code0 asks once in Slack for someone to open the pull request ("publish code0 change <id>", or Try again in code0). "Ask for changes" stays in the code0 UI.

## Success Criteria
- [ ] Against the fake Zer0 exchange and fake GitHub, `POST /api/changes` for `acme-org/greeter` creates a `repo_change` build whose `base.bundle` holds the fixture's `main` at the seeded sha; the plan card lists files, the test command and a mock picture; approval → a change session on `code0/<id>` → the fixture's tests pass → a PR #1 opens with `draft: false` whose body has the "Tests", "Risks" and "Screenshots" sections; the fake's `main` sha is unchanged and its push log holds only `refs/heads/code0/<id>`.
- [ ] The same flow with a change that breaks a test → the PR opens with `draft: true` and its body says "Failed".
- [ ] A change whose commits touch `.github/workflows/ci.yml` → `failed` `publish_refused`, and the fake GitHub received no push.
- [ ] The worker's environment and its stored stream never contain a token the fake exchange issued.
- [ ] An `acme` session gets 404 on a `smalltech` change for every repo-change route, and `POST /api/changes` naming a `smalltech` repo → 404 "Repo not found in your team's GitHub." with no clone.
- [ ] A team without a Zer0 GitHub connection sees "Connect GitHub for your team in Zer0 first." instead of the form.
- [ ] (R3 gate, real CLI) A change on the fixture repo served by the fake GitHub ends as a non-draft PR with tests passed.
- [ ] (R4) Over MCP: `start_repo_change` → `approve_repo_change` with plan version 1 → a PR on the fake GitHub; `approve_repo_change` with a stale version → "The plan changed — check the change's status for the new version." and nothing changes.
- [ ] (R4) A publishing change whose approver's delegation is gone writes exactly one "code0 needs someone to open the pull request" event; `publish_repo_change` by another editor then opens the PR inside the call.
