# Capability: Tenant settings — the team's Claude login (Phase 4; Round 2 R2: any team, owner-login fallback)

## What It Does
Lets a code0 admin of any team give their team its own Claude login (a `claude setup-token` value), stored per tenant and used for that team's intake and builds — without one, the team builds on smallTech's shared owner login, taking turns with the other teams on it.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Claude token | secret text | Settings page, admin only | yes (to set) |
| "Test login" | action | Settings page | no |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Stored token | secret | Secret Manager `code0-claude-token-<tenant>` (cloud; created by code0 on the team's first save from Round 2 R2) or encrypted DB column (local) |
| Login status (source, shared / default-for-others, updated by/at, last test result) | record | `tenant_settings` + the Claude login policy |
| Claude env for the team's CLI calls | env | intake calls; the worker's claim response |
| Which build slot the team's builds use (its own, or the shared owner slot) | derived | the Claude login policy (Round 2 R2) |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Secret Manager | create the secret (Round 2 R2, first save only), add version, read latest, disable versions (secret `code0-claude-token-<tenant>`) | creation refused → 409 "code0 can't create this team's secret yet — ask the code0 operator to allow it."; other failures → 503 `unavailable` |
| Claude CLI | one tiny `-p` call for "Test login" | result shown ("Claude isn't signed in…"), nothing else changes |

## Business Rules
- Admins only — of **any** team (Round 2 R2); each admin sees and changes only their own team. The token is never shown, logged or returned after saving. A pasted token is trimmed before it is checked.
- Saving or removing a token clears the last "Test login" result.
- With the owner-only store (`CODE0_CREDENTIALS_STORE=env`) there is nothing to save or remove (409) and every team builds on the owner login; a store that can't be read gives 503 and the page shows the problem as a sentence.
- **Which login (Round 2 R2, `ClaudeLoginPolicy`):** a team's own saved login wins and gives the team **its own build slot** and its own usage-limit state. Every other team builds on the **owner login** — the owner tenant's (`CODE0_ZER0_TENANT`) saved login, else the operator's `CLAUDE_CODE_OAUTH_TOKEN`, else locally the logged-in CLI — **uncapped**, and all of them share **one** build slot and one usage-limit state with the owner tenant. Only when no owner login exists at all can a team not start, iterate or retry builds (409 "No Claude login for this team yet — a code0 admin can add one in Settings.").
- The owner tenant's saved login is the default for every team without its own; its Settings page says so ("Teams without their own Claude login build on this one.").
- A team on the shared login sees that on Settings and in the Claude status popover, and cannot "Test login" (it would exercise smallTech's login): 409 "Test login checks your team's own Claude login. Your team uses smallTech's shared login." (With no owner login at all such a team gets the "No Claude login for this team yet…" 409 instead.)
- The token reaches a build only through the worker's one-time claim; the build job holds no Claude secret (B3, slice 4B). A build keeps the login it was started on until it ends (also across a usage-limit pause); saving or removing a login affects builds started afterwards. A build whose team's own login was removed after it started fails at its next start with a plain "login missing" reason (failure kind `auth`).
- The decision of which login a call uses lives behind one seam (`ClaudeLoginPolicy`) so a later per-team limit on the shared login, or moving teams' Claude setup into Zer0, changes no caller (spec/architecture.md → "Multi-tenant (Round 2 R2)").

## Success Criteria
- [ ] Viewer/editor calls to the settings API → 403; admin save → status shows "This team's own Claude login".
- [ ] After saving, the next build's claim response carries the saved token and its CLI env has it; the database holds only ciphertext.
- [ ] (Round 2 R2) A second team with no token gets 201 on `POST /api/builds`; its build's claim carries the owner login and it waits while the owner tenant's build holds the shared slot.
- [ ] (Round 2 R2) A team that saves its own login runs its next build at the same time as a build on the shared owner login; removing the login moves its next build back to the shared slot.
- [ ] (Round 2 R2) With the `secretmanager` store, a team's first save creates `code0-claude-token-<tenant>` (labels `product=code0`, `code0_tenant=<tenant>`) and adds the version; a refused creation answers 409 with the operator sentence.
- [ ] (Round 2 R2) A shared-login team's admin: `GET /api/tenant/claude` → `source "owner"`, `shared: true`; "Test login" → 409 without a CLI call. The owner tenant's admin: `default_for_others: true`.
