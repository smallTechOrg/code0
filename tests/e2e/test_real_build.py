"""Phase 1 gate step 5 (+ step 6 log check) — a REAL build with the real Claude CLI and the installed
harness, driven over the HTTP API against a live ``python -m code0`` on port 8012.

Skipped unless ``CODE0_REAL_CLAUDE=1`` and ``CODE0_REAL_E2E=1``:

    CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_build.py -q -s

The server reads ``.env`` (for the Claude token / harness settings) but uses its own database
``code0_1f_real_test``, a temp data dir and ``CODE0_INTAKE_MIN_ROUNDS=1 CODE0_INTAKE_MAX_ROUNDS=2``.
Every question card (intake and in-build) is answered with "let code0 decide".

Phase 2 gate — the same test against the DEPLOYED service (no local server, no local CLI):

    CODE0_REAL_E2E=1 CODE0_E2E_BASE_URL=https://<service-url> \
    CODE0_E2E_SESSION_COOKIE=<code0_session cookie of a signed-in editor> \
        uv run pytest tests/e2e/test_real_build.py -q -s

The deployed service refuses dev login, so the test signs in with a real ``code0_session`` cookie
(a Zer0 sign-in as a dedicated editor account, copied from the browser; deploy/README.md). The log
check (Phase 1 step 6) reads the local server log, so it is skipped remotely (Cloud Logging has it).
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from urllib.parse import urlsplit

import httpx
import pytest

from code0.tenancy import valid_slug
from e2e_support import Api, db_url, prepare_database, start_server, stop_server

BASE_URL = os.environ.get("CODE0_E2E_BASE_URL", "").strip().rstrip("/")
SESSION_COOKIE = os.environ.get("CODE0_E2E_SESSION_COOKIE", "").strip()

# Remote mode drives the deployed service (its own Claude login) → only CODE0_REAL_E2E=1 is needed.
pytestmark = ([] if BASE_URL else [pytest.mark.real_claude]) + [
    pytest.mark.real_e2e, pytest.mark.timeout(4 * 3600)]

# Round 2 R2-F: CODE0_E2E_TENANT=<slug> runs the build as a dev-login editor of a SECOND tenant that has no
# Claude login of its own (it builds on the owner login). Local mode only; ignored with CODE0_E2E_BASE_URL.
E2E_TENANT = "" if BASE_URL else os.environ.get("CODE0_E2E_TENANT", "").strip()
OWNER_TENANT = "smalltech"

PORT = 8012
DB_NAME = "code0_1f_real_test"
IDEA = "a todo list: an API to add/list/complete todos and one HTML page to use it"
TIMEOUT_S = 3 * 3600
POLL_S = 10
TERMINAL = {"succeeded", "failed", "cancelled"}
RAW_MARKERS = ('"tool_use"', '"tool_result"', '"parent_tool_use_id"', '"type": "assistant"',
               '"type":"assistant"', '"thinking"')


class RemoteServer:
    """The deployed service (CODE0_E2E_BASE_URL): nothing to start or stop, no local log."""

    def __init__(self, url: str):
        self.url = url

    def log_text(self) -> str | None:
        return None


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    if BASE_URL:
        if not SESSION_COOKIE:
            pytest.fail("CODE0_E2E_BASE_URL needs CODE0_E2E_SESSION_COOKIE (a signed-in editor's "
                        "code0_session cookie; the deployed service has no dev login)")
        yield RemoteServer(BASE_URL)
        return
    if E2E_TENANT and (not valid_slug(E2E_TENANT) or E2E_TENANT == OWNER_TENANT):
        pytest.fail(f"CODE0_E2E_TENANT={E2E_TENANT!r} must be a valid team slug other than {OWNER_TENANT!r}")
    base = tmp_path_factory.mktemp("real_build")
    url = db_url(DB_NAME)
    prepare_database(url)
    tenant_env = ({"CODE0_CREDENTIALS_STORE": "db", "CODE0_ZER0_TENANT": OWNER_TENANT}
                  if E2E_TENANT else {})
    srv = start_server(PORT, {
        **tenant_env,
        "CODE0_ENV_FILE": None,      # read .env (token, harness) from the project root
        "CODE0_CLAUDE_BIN": None,    # the real CLI (from .env or the default `claude`)
        "CODE0_DATABASE_URL": url, "CODE0_INTAKE_MIN_ROUNDS": "1", "CODE0_INTAKE_MAX_ROUNDS": "2",
    }, data_dir=base / "data", log_path=base / "server.log", timeout=90)
    print(f"\nserver log: {srv.log_path}\ndata dir:   {srv.data_dir}")
    yield srv
    stop_server(srv)


def _decide_open_cards(api, build: dict) -> None:
    for card in build.get("cards", []):
        if card["status"] == "pending":
            r = api.post(f"/api/builds/{build['id']}/questions/{card['id']}/answer",
                         json={"let_code0_decide": True})
            assert r.status_code in (200, 409), r.text
            print(f"  answered card {card['source']} round={card['round']} with let_code0_decide")


def _wait_terminal(api, build_id: str) -> dict:
    deadline = time.monotonic() + TIMEOUT_S
    last = None
    while True:
        r = api.get(f"/api/builds/{build_id}")
        assert r.status_code == 200, r.text
        build = r.json()
        _decide_open_cards(api, build)
        if (build["status"], build["stage"]) != last:
            last = (build["status"], build["stage"])
            print(f"  {time.strftime('%H:%M:%S')} status={build['status']} stage={build['stage']}")
        if build["status"] in TERMINAL:
            return build
        if build["status"] == "paused":
            deadline += POLL_S  # usage-limit pauses extend the budget
        assert time.monotonic() < deadline, f"build still {build['status']} after {TIMEOUT_S}s"
        time.sleep(POLL_S)


def _events(api, build_id: str) -> list[dict]:
    out = []
    with api.client.stream("GET", f"/api/builds/{build_id}/events", params={"since": 0},
                           timeout=60) as r:
        assert r.status_code == 200
        for line in r.iter_lines():
            if line.startswith("data: "):
                out.append(json.loads(line[6:]))
    return out


def _get_app(client: httpx.Client, path: str, **kw) -> httpx.Response:
    """GET under /apps/<id>/, waiting out the on-demand "Starting demo…" phase."""
    deadline = time.monotonic() + 180
    while True:
        r = client.get(path, **kw)
        starting = r.status_code == 503 or (r.status_code == 200 and "Starting demo" in r.text
                                             and r.headers.get("refresh"))
        if not starting or time.monotonic() > deadline:
            return r
        time.sleep(2)


def _candidate_paths(client: httpx.Client, prefix: str, page_html: str) -> list[str]:
    """Todo endpoints mentioned by the page (and its scripts) first, then common conventions."""
    sources = [page_html]
    for src in re.findall(r"""<script[^>]+src=["']([^"']+)["']""", page_html)[:5]:
        if src.startswith(("http:", "https:", "//")):
            continue
        url = src if src.startswith("/apps/") else prefix + src.lstrip("./").lstrip("/")
        try:
            sources.append(client.get(url).text)
        except httpx.HTTPError:
            pass
    found: list[str] = []
    for text in sources:
        for m in re.findall(r"""["'`]([./]*[\w\-/]*todos?[\w\-/]*)\/?["'`?]""", text, re.I):
            path = m.lstrip("./").lstrip("/")
            if path.startswith(prefix.strip("/")):
                path = path[len(prefix.strip("/")):].lstrip("/")
            if path and "{" not in path and path not in found:
                found.append(path)
    for path in ("api/todos", "todos", "api/todo", "todo", "api/items", "items", "api/tasks", "tasks"):
        if path not in found:
            found.append(path)
    return found


def _round_trip(client: httpx.Client, prefix: str, page_html: str) -> tuple[str, str]:
    marker = f"buy milk {uuid.uuid4().hex[:8]}"
    payload = {"title": marker, "text": marker, "name": marker, "content": marker,
               "description": marker, "task": marker}
    tried = []
    for path in _candidate_paths(client, prefix, page_html):
        url = prefix + path
        for kind in ("json", "form"):
            r = (client.post(url, json=payload) if kind == "json" else client.post(url, data=payload))
            tried.append(f"{kind} POST {url} → {r.status_code}")
            if r.status_code not in (200, 201):
                continue
            listing = _get_app(client, url, headers={"Accept": "application/json"})
            if listing.status_code == 200 and marker in listing.text:
                return url, marker
            listing = _get_app(client, prefix)
            if marker in listing.text:
                return url, marker
    raise AssertionError("no todo add/list round-trip worked:\n" + "\n".join(tried))


def test_real_todo_build_end_to_end(server, api_factory):
    if BASE_URL:
        api = Api(server.url, "", "editor", session_cookie=SESSION_COOKIE)
        assert api.me["role"] in ("editor", "admin"), api.me
    else:
        api = api_factory(server.url, "gate@smalltech.in", "editor", "Gate", tenant=E2E_TENANT or None)
        if E2E_TENANT:
            me = api.me
            assert me["tenant"] == E2E_TENANT and me["owner_tenant"] is False, me
            assert me["claude_login"] == {"source": "owner", "shared": True}, me
    r = api.post("/api/builds", json={"idea": IDEA, "scope": "phase1"})
    assert r.status_code == 201, r.text
    build_id = r.json()["id"]
    print(f"build {build_id}: {server.url}/b/{build_id}")

    build = _wait_terminal(api, build_id)
    assert build["status"] == "succeeded", (
        f"{build['status']}: {build.get('failure_kind')} — {build.get('failure_reason')}\n"
        f"{build.get('output_tail') or ''}")
    assert build["brief"], "the intake produced a brief"
    # Phase 5 (B1): the demo lives on its own origin; demo_url is absolute there
    demo_url = build["demo_url"]
    demo = urlsplit(demo_url)
    base = urlsplit(server.url)
    assert demo.scheme in ("http", "https") and demo.path == f"/apps/{build_id}/", demo_url
    assert (demo.scheme, demo.hostname, demo.port) != (base.scheme, base.hostname, base.port), demo_url
    if not BASE_URL:
        assert demo_url == f"{server.demos_url}/apps/{build_id}/"
    demos_base = f"{demo.scheme}://{demo.netloc}"

    events = _events(api, build_id)
    kinds = [e["kind"] for e in events]
    assert "demo_ready" in kinds
    assert kinds.count("gate_pass") >= 1, kinds
    assert kinds.count("commit") >= 1, kinds

    # no raw transcript in the build API
    body = api.get(f"/api/builds/{build_id}").text
    for marker in RAW_MARKERS:
        assert marker not in body, marker

    # an old link on code0's origin redirects (307, no redirect following) to demo_url
    moved = httpx.get(f"{server.url}/apps/{build_id}/", follow_redirects=False, timeout=30)
    assert moved.status_code == 307 and moved.headers["location"] == demo_url, moved.headers

    prefix = f"/apps/{build_id}/"
    with httpx.Client(base_url=demos_base, timeout=30, follow_redirects=True) as client:
        page = _get_app(client, prefix)
        assert page.status_code == 200, page.text[:500]
        assert "text/html" in page.headers.get("content-type", "")
        assert "sandbox" in page.headers.get("content-security-policy", ""), page.headers
        url, marker = _round_trip(client, prefix, page.text)
        print(f"  MVP round-trip via {demos_base}{url}: {marker!r} listed back")

    if E2E_TENANT:
        # (d) the demo opens from a client with no cookies at all
        with httpx.Client(timeout=30, follow_redirects=True) as anon:
            r = _get_app(anon, demo_url)
            assert r.status_code == 200, (r.status_code, r.text[:300])
        # (e) another tenant (smalltech, viewer) gets 404 on the build and never lists it
        other = api_factory(server.url, "other@smalltech.in", "viewer", "Other", tenant=OWNER_TENANT)
        assert other.me["tenant"] == OWNER_TENANT, other.me
        assert other.get(f"/api/builds/{build_id}").status_code == 404
        listed = other.get("/api/builds")
        assert listed.status_code == 200 and build_id not in listed.text

    # Phase 1 gate step 6: structured logs for the run (local server only)
    log = server.log_text()
    if log is None:
        print("  remote run: structured logs are in Cloud Logging (not checked here)")
        api.close()
        return
    for event in ("request", "claude_call", "highlight"):
        assert re.search(rf'"event":\s*"{event}"', log), f"no event={event} log line"
    # Phase 5: the demos server asked the service what to serve, and started the demo
    assert re.search(rf'"path":\s*"/internal/demos/{build_id}",\s*"status":\s*200', log), \
        "no /internal/demos request answered 200"
    assert re.search(rf'"event":\s*"demo".*"build_id":\s*"{build_id}".*"action":\s*"started"', log) \
        or re.search(rf'"event":\s*"demo".*"action":\s*"started".*"build_id":\s*"{build_id}"', log), \
        "no demo action=started line"

    if E2E_TENANT:
        # (f) the dispatcher started it on the shared owner pool, for the second tenant
        starts = []
        for line in log.splitlines():
            if '"dispatch"' not in line or build_id not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("event") == "dispatch" and rec.get("build_id") == build_id \
                    and rec.get("action") == "pool_start":
                starts.append(rec)
        assert starts, "no dispatch action=pool_start line for the build"
        assert all(r.get("pool") == "owner" and r.get("tenant") == E2E_TENANT for r in starts), starts
