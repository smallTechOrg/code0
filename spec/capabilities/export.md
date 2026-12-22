# Capability: Export (GitHub + download) (Phase 4; Round 2 R3: into each team's own org via Zer0)

## What It Does
Lets the team take a build's code out of code0: download it as a zip, or push it to a private repo in the team's own GitHub organisation (the one its Zer0 GitHub connection is installed on).

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Build revision with code | git bundle | storage `builds/<id>/repo.bundle` | yes |
| GitHub credential | (Round 2 R3) an installation token borrowed from Zer0 for the person who pressed Export — `github:repo.create` to create the repo, `github:code.write` to push — held by the service only. `CODE0_GITHUB_TOKEN` (a PAT) only with `CODE0_GITHUB_SOURCE=pat`, which is refused outside `CODE0_ENV=local` | Zer0 token exchange (spec/architecture.md → "GitHub via Zer0") | export only |
| Request | button | build page: Download (`viewer`+), Export (`editor`+) | yes |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Zip of the revision's `main` working tree | file download | browser |
| Private repo `<team org>/<slug>-<root id>` with `main` + tag `code0-rev-<n>` (Phase 4–R2: always `smallTechOrg`) | git push | GitHub |
| Export record (status, repo, pushed sha, error) | record | `exports` |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Zer0 token endpoint (R3) | borrow a GitHub token for the person (`audience=github`) | 409 before any row is written, with the plain reason ("Connect GitHub for your team in Zer0 first.", "Sign out and sign in again so code0 can use GitHub for you.", Zer0's own scope sentence); 503 when Zer0 is unavailable |
| GitHub REST (behind `GitHubClient`) | create repo in the org; read repo | name taken → `-2`/`-3` suffix; 401/403 → export `failed` "GitHub refused the token"; 5xx → `failed` "GitHub is unavailable, try again"; (R3) the connection is on a personal account → `failed` "code0 can only create repos in a GitHub organisation." |
| git | push `main` + tag over HTTPS, token in git env config only | `failed` with a plain reason |

## Business Rules
- Every revision of a lineage goes to the same repo (the one its latest export used, whatever that export's status; recreated under the same name if deleted on GitHub); only forward (an older revision after a newer one is refused).
- One export per lineage at a time; an export stuck pending/running for over 15 min (its process died) is marked failed so the lineage is never blocked.
- The zip holds only the repo's regular files: no `.git`, no top-level `.code0/`, no symlinks or submodules, no unsafe paths; a repo over 512 MiB or 50 000 files is refused (409), and more than 4 simultaneous downloads get 503 "try again".
- The token never appears on a command line, in a URL, in logs, in the database or in API responses; it is held by the service only, in memory, for at most its own lifetime (≤ 1 h).
- (Round 2 R3) Every team exports into **its own** GitHub organisation with a token Zer0 lends for the person who pressed Export (their editor role on code0 and the team's agent link code0 → github decide); the R2 owner-only rule is gone. Without a usable connection the button is replaced by the plain sentence; download always works.
- (Round 2 R2, superseded by R3) GitHub export was for the owner tenant (smallTech) only.

## Success Criteria
- [ ] Against the fake GitHub, exporting revision 1 creates the repo and the fake's bare repo has the build's HEAD on `main` and tag `code0-rev-1`; exporting revision 2 fast-forwards the same repo.
- [ ] Exporting revision 1 after revision 2 → 409.
- [ ] The recorded git argv never contains the token.
- [ ] `download.zip` of a build contains `<slug>/code0.json` and no `.git/`.
- [ ] (Round 2 R3) With the fake Zer0 exchange, an `acme` editor's export creates `acme-org/<slug>-<root>` using a token the fake issued for `acme` (the fake records a `github:code.write` borrow at the click and a `github:repo.create` borrow for the creation); a `smalltech` export lands in `smallTechOrg`; neither token is ever seen on the other org's repos.
- [ ] (Round 2 R3) A team with no Zer0 GitHub connection → 409 `github_not_connected` "Connect GitHub for your team in Zer0 first." and no `exports` row; `CODE0_GITHUB_SOURCE=pat` with `CODE0_ENV=production` refuses to start.
