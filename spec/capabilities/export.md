# Capability: Export (GitHub + download) (Phase 4)

## What It Does
Lets the team take a build's code out of code0: download it as a zip, or push it to a private repo under smallTechOrg on GitHub.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Build revision with code | git bundle | storage `builds/<id>/repo.bundle` | yes |
| GitHub credential | fine-grained token (`CODE0_GITHUB_TOKEN`) | Secret Manager `code0-github-token` (PENDING-HUMAN) | export only |
| Request | button | build page: Download (`viewer`+), Export (`editor`+) | yes |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Zip of the revision's `main` working tree | file download | browser |
| Private repo `smallTechOrg/<slug>-<root id>` with `main` + tag `code0-rev-<n>` | git push | GitHub |
| Export record (status, repo, pushed sha, error) | record | `exports` |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| GitHub REST (behind `GitHubClient`) | create repo in the org; read repo | name taken → `-2`/`-3` suffix; 401/403 → export `failed` "GitHub refused the token"; 5xx → `failed` "GitHub is unavailable, try again" |
| git | push `main` + tag over HTTPS, token in git env config only | `failed` with a plain reason |

## Business Rules
- Every revision of a lineage goes to the same repo (the one its latest export used, whatever that export's status; recreated under the same name if deleted on GitHub); only forward (an older revision after a newer one is refused).
- One export per lineage at a time; an export stuck pending/running for over 15 min (its process died) is marked failed so the lineage is never blocked.
- The zip holds only the repo's regular files: no `.git`, no top-level `.code0/`, no symlinks or submodules, no unsafe paths; a repo over 512 MiB or 50 000 files is refused (409), and more than 4 simultaneous downloads get 503 "try again".
- The token never appears on a command line, in a URL, in logs or in API responses; it is held by the service only.
- Without a token, export is visibly disabled ("GitHub export isn't set up yet"); download always works.
- (Round 2 R2) GitHub export is for the owner tenant (smallTech) only until Round 2 R3: any other team's export is refused (409 "GitHub export for your team comes with GitHub via Zer0. Download the code instead.") and its build page shows no export button — never another team's code in smallTech's org with smallTech's token. Download works for every team. Another team's build is 404 for both.

## Success Criteria
- [ ] Against the fake GitHub, exporting revision 1 creates the repo and the fake's bare repo has the build's HEAD on `main` and tag `code0-rev-1`; exporting revision 2 fast-forwards the same repo.
- [ ] Exporting revision 1 after revision 2 → 409.
- [ ] The recorded git argv never contains the token.
- [ ] `download.zip` of a build contains `<slug>/code0.json` and no `.git/`.
- [ ] (Round 2 R2) An `acme` editor's export of an `acme` build → 409 `export_owner_only` and no call reaches the fake GitHub; `github_available` is false in its BuildDetail; its `download.zip` works.
