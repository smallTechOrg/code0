# Capability: Tenant settings — the team's Claude login (Phase 4)

## What It Does
Lets a code0 admin give their team its own Claude login (a `claude setup-token` value), stored per tenant and used for that team's intake and builds.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Claude token | secret text | Settings page, admin only | yes (to set) |
| "Test login" | action | Settings page | no |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Stored token | secret | Secret Manager `code0-claude-token-<tenant>` (cloud, PENDING-DEPLOY) or encrypted DB column (local) |
| Login status (source, updated by/at, last test result) | record | `tenant_settings` |
| Claude env for the tenant's CLI calls | env | intake calls; the worker's claim response |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Secret Manager | add version, read latest, disable versions (secret `code0-claude-token-<tenant>`; characters a secret id can't hold become `_`) | 409 "Ask the operator to provision the tenant's secret" / 503 `unavailable` |
| Claude CLI | one tiny `-p` call for "Test login" | result shown ("Claude isn't signed in…"), nothing else changes |

## Business Rules
- Admins only; the token is never shown, logged or returned after saving. A pasted token is trimmed before it is checked.
- Saving or removing a token clears the last "Test login" result. "Test login" with no login at all is refused without calling Claude.
- With the owner-only store (`CODE0_CREDENTIALS_STORE=env`) there is nothing to save or remove (409); a store that can't be read gives 503 and the page shows the problem as a sentence.
- A tenant's own token wins; the home tenant falls back to the owner's login; any other tenant without a token cannot start, iterate or retry builds (clear message).
- The token reaches a build only through the worker's one-time claim; the build job holds no Claude secret (requires the B3 fix, slice 4B). A queued build whose team has lost its login by the time it starts fails with a plain "no Claude login" reason (failure kind `auth`).

## Success Criteria
- [ ] Viewer/editor calls to the settings API → 403; admin save → status shows "This team's own Claude login".
- [ ] After saving, the next build's claim response carries the saved token and its CLI env has it; the database holds only ciphertext.
- [ ] A second tenant with no token gets 409 on `POST /api/builds`.
