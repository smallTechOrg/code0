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
| `event=auth` log line (sub, tenant, tool, decision; `role` when allowed, `build_id` on a started build) | JSON log | stdout |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Zer0 discovery + JWKS | fetch and cache signing keys (≤ 1 h, one refetch on unknown `kid`, at most one such refetch per 10 s per process) | tool refused "Your Zer0 identity couldn't be verified. Try again." |

## Business Rules
- Every call needs a valid identity: RS256, `iss` = Zer0, `aud` exactly the string `code0`, unexpired, lifetime ≤ 300 s, `typ` = `zer0-identity`, `tenant` = this deployment's tenant (Round 2 R2: any valid tenant id; a missing or invalid one → "Your Zer0 identity couldn't be verified. Try again."). There is no legacy mode: a missing identity is always refused, and with no Zer0 issuer configured every call is refused.
- (Round 2 R2) **The identity's `tenant` scopes every tool:** `list_builds` and `get_build` see only that tenant's builds (another tenant's build id is "No such build.", exactly like an unknown id); `start_build` creates the build in that tenant, owned by the person keyed by (`tenant`, `sub`), on that tenant's Claude login (its own, or the shared owner login). A person in two tenants is two code0 people.
- The role is the first entry of the identity's `roles`. `viewer`+ may list and get; `editor`+ may start; unlinked Slack identities (no `linked: true` claim, or any `slack:` subject) may only read.
- Refusals are tool results with `isError: true` and a plain sentence; wrong service bearer is HTTP 401.
- `start_build` is a changing tool, so Zer0 asks the person to confirm first; a replayed identity token cannot start a second build ("That request was already used once. Ask Zer0 again.") — the token is used up before the Claude-login check, so even a refused start can't be replayed. Starting from Slack never changes the person's "Notify me in Slack" default.
- Read results show creators by name only, never their email; the `failed` filter excludes cancelled builds.
- The identity token is never logged.

## Registration in Zer0 (PENDING-HUMAN — done by a Zer0 operator, outside this repo)
1. Create the service bearer: `openssl rand -hex 32`; store the same value as secret `code0-mcp-token` (code0's project; mounted as `CODE0_MCP_TOKEN`) and as `zer0-mcp-token-code0` (Zer0's side). (Since Round 2 R1 `deploy.sh` handles no secret value: the `code0-mcp-token` container comes from `smallTechOrg/infra` and its value is added by hand; before R1 the `secrets` step generated it when it had no version.)
2. Register the server in Zer0: `MCP_AGENTS` entry `code0|https://<code0 public URL>/mcp` (or the equivalent entry in `ZER0_MCP_SERVERS`), with that bearer.
3. Zer0 has an OIDC client named `code0` (the identity's `aud`; the same client code0 signs in with).
4. Give people code0 roles (`viewer` / `editor` / `admin`) in Zer0 admin for the tenant (Round 2 R2: in **every** tenant that should use code0 — each tenant's owners/admins at `/admin/t/<tenant>`; and the `code0` OIDC client must not be limited to one tenant — its tenant scope in Zer0's client registry is empty).
5. On code0: `CODE0_ZER0_ISSUER` = Zer0's issuer URL and `CODE0_ZER0_TENANT` = the tenant (Round 2 R2: the owner tenant only); without an issuer every tool call is refused.

## Success Criteria
- [ ] Each case in zer0 identity.md "Testing without Zer0" for section A behaves as specified, using the fake Zer0 signer.
- [ ] An editor's `start_build` creates a build owned by the user keyed by (`tenant`, `sub`) and returns its URL; a viewer's is refused.
- [ ] `list_builds` with `mine: true` returns only the caller's builds, newest first.
- [ ] (Round 2 R2) An `acme` editor's `get_build` of a `smalltech` build → isError "No such build."; `list_builds` (`all`) lists no `smalltech` build; `start_build` creates a build with `tenant = "acme"`; an identity with an invalid `tenant` claim is refused as unverifiable.
