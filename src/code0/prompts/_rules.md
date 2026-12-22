BINDING STACK (record as the user's stack preference)
- Python ≥3.12 managed with uv (pyproject.toml + committed uv.lock at the repo root).
- Web framework: FastAPI (preferred) or Flask. Storage: SQLite only, file under the directory in env
  DATA_DIR (default ./data), tables created at startup. Server-rendered HTML or zero-build static
  JS/CSS served by the same app. No Node build step, no other database, no Docker.
- No external paid APIs or API keys. If the idea needs an LLM or a third-party API, build a clearly
  labelled stub ("demo data — real integration later") behind a small interface. The harness's
  real-key rules are satisfied vacuously: there are no keys.
- The harness's "production DB engine" rule is satisfied by SQLite: SQLite IS this MVP's production engine.

SERVED UNDER A BASE PATH (mandatory)
- code0 serves the app at /apps/{{build_id}}/ behind a reverse proxy. ASGI apps are started with
  `uvicorn <app> --root-path /apps/{{build_id}}`; WSGI apps with SCRIPT_NAME=/apps/{{build_id}}. Env
  ROOT_PATH and BASE_PATH also carry that value. Routes are declared WITHOUT the prefix ("/", "/api/…").
- Never hard-code absolute URLs starting with "/". Use relative URLs in HTML/JS (e.g. "api/todos",
  "static/app.css") or build them from request.scope["root_path"] / url_for. Do not set root_path in code.
- Include a test that runs the app with root_path "/apps/test" (e.g. Starlette TestClient(app,
  root_path="/apps/test") or Flask test client with SCRIPT_NAME) and asserts the home page renders and its
  links/asset URLs resolve under /apps/test/.

RUN MANIFEST (mandatory) — commit `code0.json` at the repo root:
  {"version": 1, "kind": "asgi" | "wsgi", "app": "<module>:<attribute>", "health_path": "/"}
  code0 runs `uv sync --frozen` then starts the app itself; do not rely on any other start script.
  uvicorn (asgi) or gunicorn (wsgi) must be a regular dependency in pyproject.toml/uv.lock — code0 starts
  it with `uv run --frozen --no-sync`.
  health_path is relative to the base path and must return HTTP 200 without login.
  No other keys in code0.json. pyproject.toml and uv.lock must be regular committed files (no symlinks).
