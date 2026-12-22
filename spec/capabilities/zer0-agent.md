# Capability: code0 as a Zer0 agent (Phase 4; Round 2 R2, R4)

## What It Does
Lets a person ask Zer0 (in Slack, or from Claude through Zer0) to build an app, change one of their team's repos, check on a build or change, or explain a repo's code, with code0 verifying who is asking from Zer0's signed identity and acting as them, in their team, with their code0 role.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| MCP tool call (`list_builds`, `get_status`, `get_build` (alias), `start_build`; Round 2 R4: `start_repo_change`, `approve_repo_change`, `publish_repo_change`, `ask_code`) | MCP Streamable HTTP | Zer0's orchestrator | yes |
| Service bearer | `Authorization: Bearer <CODE0_MCP_TOKEN>` | Zer0's agent registry (`ZER0_MCP_TOKEN_CODE0`) | yes |
| Identity | `X-Zer0-Identity` JWT (zer0 `spec/identity.md` §A) | Zer0, minted per call (for a Confirm: for the person who pressed it) | yes |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Tool result (one sentence + JSON) or `isError` with a plain reason | MCP result | Zer0 → Slack / Claude |
| New build (`origin = mcp`, "Just build it", notifications on) | record | `builds` |
| (R4) New repo change (`origin = mcp`, notifications on), an approval, a published pull request | records / GitHub | `builds` + `repo_changes`, the team's repo |
| (R4) A code question and its answer | record (24 h) | `code_asks` |
| (R4) A 30-minute Zer0 delegation made from the caller's identity, when GitHub is needed and none is stored | record (encrypted) | `zer0_delegations` |
| `event=auth` log line (sub, tenant, tool, decision; `role` when allowed; `build_id` / `ask_id` when one was created or acted on) | JSON log | stdout |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Zer0 discovery + JWKS | fetch and cache signing keys (≤ 1 h, one refetch on unknown `kid`, at most one such refetch per 10 s per process) | tool refused "Your Zer0 identity couldn't be verified. Try again." |
| (R4) Zer0 token endpoint | the caller's identity → 30-minute delegation; delegation → GitHub token (R3) | the MCP GitHub sentences (spec/api.md → "Round 2 R4 — Zer0 MCP tools") |
| (R4) GitHub (service only) | repo read, clone/snapshot, push + PR (R3 rules) | plain sentence |
| (R4) Cloud Run job `code0-worker` | one `worker ask <id>` execution per code question | the question fails with a plain sentence |

## Business Rules
- Every call needs a valid identity: RS256, `iss` = Zer0, `aud` exactly the string `code0`, unexpired, lifetime ≤ 300 s, `typ` = `zer0-identity`, `tenant` = this deployment's tenant (Round 2 R2: any valid tenant id; a missing or invalid one → "Your Zer0 identity couldn't be verified. Try again."). There is no legacy mode: a missing identity is always refused, and with no Zer0 issuer configured every call is refused.
- (Round 2 R2) **The identity's `tenant` scopes every tool:** reads see only that tenant's builds (another tenant's id is "No such build.", exactly like an unknown id); writes create and change things in that tenant, owned by the person keyed by (`tenant`, `sub`), on that tenant's Claude login. A person in two tenants is two code0 people.
- The role is the first entry of the identity's `roles`. `viewer`+ may list, read status and ask code questions; `editor`+ may start builds, start, approve and publish repo changes; unlinked Slack identities (no `linked: true` claim, or any `slack:` subject) may only list and read status.
- Refusals are tool results with `isError: true` and a plain sentence; wrong service bearer is HTTP 401; an argument a tool does not declare is refused by name (R4).
- Changing tools (`start_build`, `start_repo_change`, `approve_repo_change`, `publish_repo_change`) are not read-only, so Zer0 asks a person to confirm first and runs them as that person; every changing call and every code question uses up its identity token ("That request was already used once. Ask Zer0 again."), before any later check. Starting from Slack never changes the person's "Notify me in Slack" default.
- (R4) A repo change from Zer0 follows every repo-change rule (spec/capabilities/repo-change.md): a plan first, approval only of the exact plan version the person saw (`get_status` shows it), a pull request, never a push to the default branch, never a merge.
- (R4) Code questions follow spec/capabilities/ask-code.md; a question is visible to its asker only.
- Read results show people by name only, never their email; the `failed` filter excludes cancelled builds.
- (R4) code0 meets Zer0's agent standard: `/health` has `status` and `version`; list tools take `limit` (default 20, max 50) and return `total` and `truncated`; every item with a page has an absolute `url`.
- The identity token is never logged or stored.

## Registration in Zer0 (PENDING-HUMAN — done by the root, outside this repo)
Round 2 R4 replaces the Phase 4 steps (which named `MCP_AGENTS`, since replaced in Zer0 by its agent registry):
1. Merge the infra PR (R4-A): code0 joins `zer0_agents` and `zer0_mcp_agents`, creating `zer0-mcp-token-code0` and `zer0-oidc-secret-code0` with `zer0-run` read access.
2. Copy the values — the same values, never new ones: `code0-mcp-token` → `zer0-mcp-token-code0` and `code0-zer0-client-secret` → `zer0-oidc-secret-code0` (spec/architecture.md → "R4 deploy plan" has the commands).
3. Merge the zer0 PR (R4-A: the `code0` entry in `agents.json` with `https://code0.smalltech.in/mcp` and the sign-in redirect URI; the routing lines) and deploy Zer0.
4. Give people code0 roles (`viewer` / `editor` / `admin`) in each tenant that should use code0 (`/admin/t/<tenant>`); the `code0` client's tenant scope stays empty (R2).
5. On code0: `CODE0_ZER0_ISSUER` = Zer0's issuer URL, `CODE0_MCP_TOKEN` mounted (deployed since Phase 4); without an issuer every tool call is refused.

## Success Criteria
- [ ] Each case in zer0 identity.md "Testing without Zer0" for section A behaves as specified, using the fake Zer0 signer.
- [ ] An editor's `start_build` creates a build owned by the user keyed by (`tenant`, `sub`) and returns its URL; a viewer's is refused.
- [ ] `list_builds` with `mine: true` returns only the caller's builds, newest first.
- [ ] (Round 2 R2) An `acme` editor's `get_build` of a `smalltech` build → isError "No such build."; `list_builds` (`all`) lists no `smalltech` build; `start_build` creates a build with `tenant = "acme"`; an identity with an invalid `tenant` claim is refused as unverifiable.
- [ ] (R4) Through the real MCP client against a live code0 with the fakes: `start_repo_change` → `get_status` shows plan version 1 → `approve_repo_change {plan_version: 1}` → `get_status` shows `pr_open` with the fake PR's URL; the fake GitHub's push log holds only `refs/heads/code0/<id>`.
- [ ] (R4) For every tool: viewer vs editor, linked vs unlinked, a replayed identity token and another tenant's ids give exactly the sentences of spec/api.md.
- [ ] (R4) `list_builds` with 25 builds returns 20, `total: 25`, `truncated: true`; `{"foo": 1}` → "Unknown argument: foo.".
