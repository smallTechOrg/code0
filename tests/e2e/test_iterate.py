"""Phase 4 gate step 4 — a REAL iterate with the real Claude CLI and the installed harness, driven over the
HTTP API against a live ``python -m code0`` on port 8014.

Skipped unless ``CODE0_REAL_CLAUDE=1`` and ``CODE0_REAL_E2E=1`` (it spends one build of real Claude quota):

    CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_iterate.py -q -s

The server reads ``.env`` (Claude token / harness settings) but uses its own database
``code0_4g_real_test`` (recreated here), a temp data dir and ``CODE0_NOTIFIER=log``. B3 is in effect:
the local runner starts the worker with no database URL, no secrets and ``CODE0_STORAGE=service`` (it
reaches its build only through the internal API with its claim) — proven here by starting every worker
through ``tests/e2e/worker_env_probe.py``, which records which variables the worker got (names only).

To spend one build of quota the parent is SEEDED, not built (``e2e_support.seed_iterate_parent``):
``tests/fixtures/mvp_fastapi/`` as a one-commit git repo stored as ``builds/<parent>/repo.bundle``, and a
``succeeded`` build with ``demo_status=ready`` — a codebase code0 did not build and that has no
``spec/``, which exercises the "existing codebase" path of ``prompts/iterate.md``.

Then ``POST /api/builds/<parent>/iterate`` with "Add an endpoint GET /api/ping that returns JSON
{"pong": "<random word>"} and show that word on the home page." and the revision is polled until
terminal (3 h; usage-limit pauses extend the budget).

Asserts: ``succeeded``, ``revision = 2``, ``parent_build_id`` = parent; ``GET /apps/<rev2>/api/ping`` →
``{"pong": "<word>"}`` and ``/apps/<rev2>/`` contains the word; ``GET /apps/<parent>/api/ping`` → 404 (the
parent is untouched); ``GET /api/builds/<rev2>/download.zip`` contains the fixture's original app module
(``app/main.py``) and a ``spec/roadmap.md``; the parent's HEAD commit is an ancestor in the revision's
history; ≥ 1 ``gate_pass`` and ≥ 1 ``commit`` highlight; no raw transcript text in API responses; the
worker's first CLI call is kind ``iterate``; the worker ran without DB env and with
``CODE0_STORAGE=service``.
"""

from __future__ import annotations

import time

import httpx
import pytest

from e2e_support import (
    TERMINAL_STATUSES,
    b3_violations,
    bundle_contains_ancestor,
    db_url,
    log_has_claude_call,
    ping_request,
    prepare_database,
    random_unlock_word,
    raw_transcript_markers,
    read_events,
    read_worker_probe,
    seed_iterate_parent,
    start_server,
    stop_server,
    worker_probe_env,
    zip_has,
    zip_names,
)

pytestmark = [pytest.mark.real_claude, pytest.mark.real_e2e, pytest.mark.timeout(4 * 3600)]

PORT = 8014
DB_NAME = "code0_4g_real_test"
EMAIL = "iterate@smalltech.in"
TIMEOUT_S = 3 * 3600
POLL_S = 10


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    base = tmp_path_factory.mktemp("iterate_real")
    url = db_url(DB_NAME)
    prepare_database(url)
    probe = base / "worker-probe.jsonl"
    srv = start_server(PORT, {
        "CODE0_ENV_FILE": None,      # read .env (token, harness) from the project root
        "CODE0_CLAUDE_BIN": None,    # the real CLI (from .env or the default `claude`)
        "CODE0_DATABASE_URL": url,
        "CODE0_NOTIFIER": "log",     # never a real Slack DM from a test
        "CODE0_RUNNER": "local",     # B3 locally: LocalRunner strips DB env/secrets, CODE0_STORAGE=service
        "CODE0_STORAGE": "local",    # the service's own bucket: <data_dir>/bucket (seeded below)
        **worker_probe_env(probe),
    }, data_dir=base / "data", log_path=base / "server.log", timeout=90)
    srv.probe = probe
    srv.work = base / "work"
    print(f"\nserver log: {srv.log_path}\ndata dir:   {srv.data_dir}")
    yield srv
    stop_server(srv)


def _wait_terminal(api, build_id: str) -> dict:
    deadline = time.monotonic() + TIMEOUT_S
    last = None
    while True:
        r = api.get(f"/api/builds/{build_id}")
        assert r.status_code == 200, r.text
        build = r.json()
        for card in build.get("cards", []):   # never expected; never let one stall the run
            if card["status"] == "pending":
                api.post(f"/api/builds/{build_id}/questions/{card['id']}/answer",
                         json={"let_code0_decide": True})
        if (build["status"], build["stage"]) != last:
            last = (build["status"], build["stage"])
            print(f"  {time.strftime('%H:%M:%S')} status={build['status']} stage={build['stage']}")
        if build["status"] in TERMINAL_STATUSES:
            return build
        if build["status"] == "paused":
            deadline += POLL_S  # usage-limit pauses extend the budget
        assert time.monotonic() < deadline, f"revision still {build['status']} after {TIMEOUT_S}s"
        time.sleep(POLL_S)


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


def test_real_iterate_on_a_seeded_existing_codebase(server, api_factory):
    api = api_factory(server.url, EMAIL, "editor", "Iterate Tester")
    seed = seed_iterate_parent(db_url(DB_NAME), server.data_dir, EMAIL, server.work)
    parent = seed["build_id"]
    before = api.get(f"/api/builds/{parent}").json()
    assert before["status"] == "succeeded" and before["revision"] == 1 and before["can_iterate"] is True, before
    print(f"parent {parent}: {server.url}/b/{parent} (seeded, HEAD {seed['head'][:7]})")

    word = random_unlock_word()
    r = api.post(f"/api/builds/{parent}/iterate", json={"request": ping_request(word)})
    assert r.status_code == 201, r.text
    child = r.json()
    rev2 = child["id"]
    assert child["revision"] == 2 and child["parent_build_id"] == parent and child["status"] == "queued"
    print(f"revision {rev2}: {server.url}/b/{rev2} (pong word {word!r})")

    final = _wait_terminal(api, rev2)
    assert final["status"] == "succeeded", (
        f"{final['status']}: {final.get('failure_kind')} — {final.get('failure_reason')}\n"
        f"{final.get('output_tail') or ''}")
    assert final["revision"] == 2 and final["parent_build_id"] == parent
    assert final["root_build_id"] == parent
    assert final["demo_url"] == f"{server.demos_url}/apps/{rev2}/"   # Phase 5: absolute, demos origin
    assert [e["id"] for e in final["lineage"]] == [parent, rev2]

    # B3: the worker had no database URL / secrets and used the service storage
    probes = read_worker_probe(server.probe, rev2)
    assert probes, "the revision's worker never started through the probe"
    for rec in probes:
        assert b3_violations(rec) == [], rec

    # the worker's first CLI call for a revision is kind=iterate
    assert log_has_claude_call(server.log_text(), "iterate"), "no claude_call kind=iterate in the logs"

    events = read_events(api, rev2)
    kinds = [e["kind"] for e in events]
    assert kinds.count("gate_pass") >= 1, kinds
    assert kinds.count("commit") >= 1, kinds
    assert "demo_ready" in kinds, kinds

    # no raw transcript text in the API
    for body in (api.get(f"/api/builds/{rev2}").text, api.get(f"/api/builds/{parent}").text,
                 api.get("/api/builds").text):
        assert raw_transcript_markers(body) == [], raw_transcript_markers(body)

    with httpx.Client(base_url=server.demos_url, timeout=30, follow_redirects=True) as client:
        ping = _get_app(client, f"/apps/{rev2}/api/ping")
        assert ping.status_code == 200, ping.text[:500]
        assert ping.json() == {"pong": word}, ping.text[:500]
        home = _get_app(client, f"/apps/{rev2}/")
        assert home.status_code == 200 and word in home.text, home.text[:2000]
        # the parent is untouched: its demo has no /api/ping
        old = _get_app(client, f"/apps/{parent}/api/ping")
        assert old.status_code == 404, (old.status_code, old.text[:500])

    zipped = api.get(f"/api/builds/{rev2}/download.zip")
    assert zipped.status_code == 200, zipped.text[:500]
    assert zipped.headers["content-type"].startswith("application/zip")
    names = zip_names(zipped.content)
    assert zip_has(names, "app/main.py"), names
    assert zip_has(names, "spec/roadmap.md"), names

    # the parent's HEAD is an ancestor in the revision's history
    bundle = server.data_dir / "bucket" / "builds" / rev2 / "repo.bundle"
    assert bundle.is_file(), bundle
    assert bundle_contains_ancestor(bundle, seed["head"], server.work)
