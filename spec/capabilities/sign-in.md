# Capability: Sign-in & roles (Zer0 identity)

## What It Does
Signs a person in through Zer0 (OIDC authorization code + PKCE, client `code0`) and gives them a code0 session carrying their `code0` role (`viewer` / `editor` / `admin`) for the configured tenant.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Click "Sign in with Zer0" (before Round 2 R1 the button read "Sign in with Google") | browser action | the landing page at signed-out `/` and `/login` (Round 2 R1) | yes (production) |
| Authorization `code` + `state` | query params | Zer0 redirect to `/auth/zer0/callback` | yes (production) |
| ID token | signed JWT (RS256) | Zer0 token endpoint | yes (production) |
| Dev login email, name, role | form | `/auth/dev` (only when dev login is enabled and environment is local) | yes (dev only) |

## Outputs
| Output | Type | Destination |
|---|---|---|
| User row keyed by (tenant, sub) | record | `users` (spec/data.md) |
| code0 session cookie `code0_session` | HttpOnly cookie | browser |
| Session row with role + CSRF token | record | `web_sessions` |
| Plain error page ("You don't have access to code0 in smalltech. Ask a Zer0 admin.") | HTML | browser |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Zer0 discovery `{iss}/.well-known/openid-configuration` | fetch, cache ≤ 1 h | login page shows "Zer0 sign-in is unavailable right now" + retry link; logged |
| Zer0 JWKS | fetch, cache ≤ 1 h, refetch once on unknown `kid` | sign-in refused with plain reason; logged |
| Zer0 token endpoint | POST code exchange, `client_secret_basic` | sign-in refused ("Sign-in expired, try again"); logged |

## Business Rules
- Implements `zer0/spec/identity.md` section B exactly: `scope=openid email profile`, `state`, `nonce`, PKCE S256, `tenant=<CODE0_ZER0_TENANT>`; verify RS256 signature, `iss`, `aud == "code0"` (strict: a list `aud` is refused, even one containing `code0`; Phase 5 slice 5I, L1, adds: an `azp`, when present, must be `code0`), `exp`/`iat` with 60 s skew, **no `typ` claim** (Zer0 mints ID tokens with `typ` unset; only the section-A `X-Zer0-Identity` header token has `typ = "zer0-identity"`, so any `typ` on an ID token is refused — one kind can never stand in for the other), `nonce`, `tenant == CODE0_ZER0_TENANT`.
- `roles` is a one-element list; compare with order `viewer < editor < admin`. A token with no `code0` role is refused.
- Users are keyed on (`tenant`, `sub`) only; email is display data, never a join key.
- Read endpoints need `viewer`+; starting builds, answering questions and cancelling need `editor`+; tenant settings (later) need `admin`.
- Role is captured at sign-in and stored on the session; it refreshes at next sign-in. Session lifetime 7 days (Phase 5, M4: **12 hours**, so a role change in Zer0 reaches code0 within 12 h; expired sessions are deleted); logout ends the code0 session only.
- (Phase 5) Browser API calls coming from another site (e.g. a demo page) are refused, whatever cookies they carry.
- Dev login exists only when `CODE0_DEV_LOGIN=1` AND `CODE0_ENV=local`; the app refuses to start if `CODE0_DEV_LOGIN=1` with any other environment. The dev login page is labelled "DEV SIGN-IN — local only".
- When `CODE0_ZER0_ISSUER` is unset and dev login is off, the landing/login page says "Sign-in isn't set up on this code0 yet. Ask the code0 owner." and `/auth/zer0/start` and `/auth/zer0/callback` answer 404 "Sign-in is not configured." (no bypass).
- Tokens are never logged; log `sub`, `tenant`, `decision`.
- State-changing requests from the browser carry the session's CSRF token in header `X-CSRF-Token`.
- Demo paths `/apps/*` and `/healthz` need no session (Phase 5: `/apps/*` on code0's origin only redirects to the demos origin).
- (Round 2 R1) A signed-out visitor at `/` gets the public landing page (no redirect); `/login` shows the same page and keeps `?next=` (path-only) and the known `?error=` codes. Deep links (`/b/<id>`, `/settings`) still send a signed-out visitor to `/login?next=<path>`.
- (Round 2 R1) In production code0's address is `CODE0_PUBLIC_URL` = `https://code0.smalltech.in`: the OIDC `redirect_uri` is always `<CODE0_PUBLIC_URL>/auth/zer0/callback`; a page opened on any other host (the run.app URL) is redirected there; the session cookie is host-only, so a session from the run.app host does not carry over (one more sign-in).
- (Round 2 R2, to be detailed) The tenant comes from the ID token; the single-tenant check goes.

## Success Criteria
- [ ] Against a fake issuer (local RSA key, served discovery + JWKS): a valid flow creates a user + session and redirects to `/`.
- [ ] Refused with a plain reason: wrong `aud` (incl. `["code0", "other"]`, Phase 5), wrong `iss`, expired, bad signature, wrong `tenant`, missing role, `state` mismatch, `nonce` mismatch, code-exchange 4xx.
- [ ] Unknown `kid` triggers exactly one JWKS refetch, after which a token signed by the new key verifies.
- [ ] The PKCE `code_verifier` sent to the token endpoint hashes (S256) to the `code_challenge` sent to authorize.
- [ ] A `viewer` session gets 403 `forbidden` on `POST /api/builds`; an `editor` gets 201.
- [ ] With `CODE0_ENV=production` and `CODE0_DEV_LOGIN=1`, app startup raises a config error; `/auth/dev` returns 404 whenever dev login is off.
- [ ] (Round 2 R1) Signed-out `GET /` → 200 landing with "Sign in with Zer0"; signed-in `GET /` → the app's idea form.
- [ ] (Round 2 R1) With `CODE0_ENV=production` and `CODE0_PUBLIC_URL=https://code0.smalltech.in`, `GET /login` on the run.app host → 302 `https://code0.smalltech.in/login`, and the authorize request's `redirect_uri` is `https://code0.smalltech.in/auth/zer0/callback`.
