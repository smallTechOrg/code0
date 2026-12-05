# Capability: Demo serving

## What It Does
Serves each finished MVP publicly at `/apps/<build_id>/` on code0's separate demos origin (Phase 5), starting it on demand from its stored repo snapshot and stopping it when idle.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Request to `/apps/<build_id>/…` | HTTP (any method) | anyone's browser | yes |
| Repo snapshot | git bundle | storage `builds/<id>/repo.bundle` | yes |
| Run manifest `code0.json` | JSON in the repo root | the MVP repo | yes |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Proxied MVP response | HTTP | browser |
| "Starting demo…" page (auto-refresh every 2 s) while booting | HTML | browser |
| Plain error page ("This demo isn't available: …") | HTML 404/502/503 | browser |
| Demo run state (starting / running / stopped / broken, port, last hit) | in-memory | demo manager |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| code0 service (Phase 5) | ask what to serve + a short-lived bundle link (`GET /internal/demos/<id>`) | 404 page "No demo for this build"; service unreachable → 503 page "Demos are unavailable right now" |
| Storage | fetch bundle (through that link) | 404 page "No demo for this build" |
| Dependency install for the MVP (isolated per demo) | install from the MVP's lockfile | 503 page with the last 20 lines of install output; state `broken` for 5 min, then retried on next hit |
| MVP process | start on a free local port with its base path set; health probe | 502 page "The demo failed to start" + last 20 log lines |

## Business Rules
- (Phase 5) Demos live on their own origin (`CODE0_DEMOS_URL`), never on code0's: a demo page's scripts cannot use the viewer's code0 session. `/apps/<id>/` on code0's origin redirects there. Every demo response carries a sandbox Content-Security-Policy. In the cloud demos run in a separate service that holds no secrets and whose identity has no permissions.
- (Phase 5) At most `CODE0_DEMO_MAX_RUNNING` demos are being prepared at once; further first hits wait (they see "Starting demo…"); one network may start at most `CODE0_DEMO_FIRST_HITS_PER_MIN` demos per minute and look up at most `CODE0_DEMO_LOOKUPS_PER_MIN` not-yet-running demos per minute (a "no demo" answer is remembered for 30 s for up to 4096 builds; answering from that memory is free and does not use up the lookup allowance; a failure to reach the service is never remembered); more than `CODE0_DEMO_MAX_QUEUED` waiting starts → "Demos are busy right now".
- (Phase 5) The MVP's web server comes from its own lockfile; nothing is downloaded at start (older MVPs without it use a pinned server version).
- Public: no sign-in, no code0 cookies forwarded to the MVP (the `code0_session` cookie is stripped from proxied requests).
- Only builds with `demo_status = ready` are served (their `main`); others get the 404 page — except (Phase 3) a failed or being-retried build with a gated commit, which serves that commit as a **partial demo** (spec/data.md → "Partial demo"). A running demo is replaced when the commit to serve changes (e.g. the retried build succeeded).
- (Phase 4) Each revision of a lineage is its own build and is served at its own `/apps/<revision id>/`; serving one never touches another.
- The MVP is started with `ROOT_PATH`/`BASE_PATH` = `/apps/<build_id>` (uvicorn `--root-path`, gunicorn `SCRIPT_NAME`) and must generate links under it (enforced by the build prompt, verified before `succeeded`: health path and `/` answer 200, and the home page has no absolute `href`/`src`/`action` outside the base path). ASGI upstreams receive the path without the prefix (uvicorn re-adds it), WSGI upstreams the full path (spec/architecture.md).
- A failed install or start marks the demo `broken` for 5 minutes (no restart storm), then the next hit retries. A demo whose process dies while running gets the 502 page once ("The demo stopped unexpectedly" + log tail); the next hit starts it again.
- Demo responses cannot touch code0's cookies or scope: `Set-Cookie` is re-scoped under `/apps/<build_id>/`, `code0_*` cookie names are dropped, `Clear-Site-Data` and `Service-Worker-Allowed` are dropped.
- The snapshot is checked out with git hooks and the user's git config disabled and object fsck on; any symlink resolving outside the demo directory rejects the snapshot.
- Each demo runs in its own extracted directory with its own environment; SQLite data lives in that directory and is lost on stop (ephemeral demo data).
- At most `CODE0_DEMO_MAX_RUNNING` (default 3) demos run at once; starting another stops the least-recently-used. A demo idle for `CODE0_DEMO_IDLE_MIN` (default 15) minutes is stopped.
- Concurrent first hits start the demo once.
- The same launcher used for serving is used by the build worker to verify a demo before a build is marked `succeeded`.

## Success Criteria
- [ ] For the fixture FastAPI MVP: first `GET /apps/<id>/` (Accept text/html) returns the starting page; within 30 s `GET /apps/<id>/` returns the MVP's page containing its fixture text, and `GET /apps/<id>/static/app.css` returns the fixture CSS.
- [ ] A `POST /apps/<id>/api/items` with JSON body is proxied and the following `GET /apps/<id>/api/items` returns the posted value.
- [ ] The same assertions pass for the fixture Flask (WSGI) MVP.
- [ ] Ten concurrent first requests start exactly one MVP process.
- [ ] With idle timeout set to 0.02 min the demo process is gone after the reaper tick and the next hit restarts it.
- [ ] A build without `demo_status = ready` returns 404 with the plain page; a manifest pointing at a missing module returns 502 with the log tail.
- [ ] The proxied request never contains the `code0_session` cookie.
- [ ] (Phase 3) A failed build whose events hold `gate_pass` → `commit A` → `commit B` serves commit A's page text at `/apps/<id>/`; after the build becomes `succeeded` the next request serves `main`.
- [ ] (Phase 5) A signed-in viewer opening the `mvp_spy` fixture demo: the page's origin differs from code0's, its attempts to read code0's `/api/me` get no session (no CSRF token reaches the page), and the response carries `Content-Security-Policy: sandbox …`.
- [ ] (Phase 5) `GET <code0>/apps/<id>/` answers 307 to `<CODE0_DEMOS_URL>/apps/<id>/`.
- [ ] (Phase 5) With `max_running=1` and a prepare that blocks, 10 concurrent first hits on 10 builds (per-IP limit raised for the test) run exactly one prepare at a time and all get "Starting…"; with the default limit, the 7th new start from one IP within a minute gets 429.
