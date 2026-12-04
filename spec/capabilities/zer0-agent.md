# Capability: code0 as a Zer0 agent (Phase 4)

## What It Does
Lets a person ask Zer0 in Slack to list, check or start code0 builds, with code0 verifying who is asking from Zer0's signed identity and enforcing their code0 role.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| MCP tool call (`list_builds`, `get_build`, `start_build`) | MCP Streamable HTTP | Zer0's orchestrator | yes |
| Service bearer | `Authorization: Bearer <CODE0_MCP_TOKEN>` | Zer0's agent registry (PENDING-HUMAN registration) | yes |
| Identity | `X-Zer0-Identity` JWT (zer0 `spec/identity.md` §A) | Zer0, minted per call | yes |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Tool result (one sentence + JSON) or `isError` with a plain reason | MCP result | Zer0 → Slack |
| New build (`origin = mcp`, "Just build it", notifications on) | record | `builds` |
| `event=auth` log line (sub, tenant, tool, decision) | JSON log | stdout |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Zer0 discovery + JWKS | fetch and cache signing keys (≤ 1 h, one refetch on unknown `kid`) | tool refused "Your Zer0 identity couldn't be verified. Try again." |

## Business Rules
- Every call needs a valid identity: RS256, `iss` = Zer0, `aud` = `code0`, unexpired, lifetime ≤ 300 s, `typ` = `zer0-identity`, `tenant` = this deployment's tenant.
- `viewer`+ may list and get; `editor`+ may start; unlinked Slack identities may only read.
- Refusals are tool results with `isError: true` and a plain sentence; wrong service bearer is HTTP 401.
- `start_build` is a changing tool, so Zer0 asks the person to confirm first; a replayed identity token cannot start a second build.
- The identity token is never logged.

## Success Criteria
- [ ] Each case in zer0 identity.md "Testing without Zer0" for section A behaves as specified, using the fake Zer0 signer.
- [ ] An editor's `start_build` creates a build owned by the user keyed by (`tenant`, `sub`) and returns its URL; a viewer's is refused.
- [ ] `list_builds` with `mine: true` returns only the caller's builds, newest first.
