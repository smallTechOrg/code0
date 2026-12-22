"""Close-out — a REAL build, then ONE REAL change request on it, with the real Claude CLI and the installed
harness, driven over the HTTP API against a live ``python -m code0`` on port 8016.

Skipped unless ``CODE0_REAL_CLAUDE=1`` and ``CODE0_REAL_E2E=1`` (it spends two builds of real quota):

    CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_build_iterate.py -q -s

Unlike ``test_iterate.py`` (whose parent is a SEEDED hand-written fixture), the parent here is built by
code0 itself: the brief is seeded like ``test_hint_retry.py`` (no intake; ``e2e_support.counter_brief``:
a FastAPI page with a counter and ``POST /api/inc``) and the build runs for real until ``succeeded``. Then
``POST /api/builds/<parent>/iterate`` with "Add GET /api/word returning JSON {"word": "<random word>"} and
show the word on the home page." and revision 2 runs for real until ``succeeded``.

The server reads ``.env`` (Claude token / harness settings) but uses its own database
``code0_real_build_iter_test`` (recreated here), a temp data dir, ``CODE0_NOTIFIER=log`` and the local
runner + local storage. B3 is in effect: every worker is started through ``tests/e2e/worker_env_probe.py``,
which records which variables the worker got (names only).

Asserts: the parent ``succeeded`` with a ``repo.bundle``; revision 2 ``succeeded`` with the right lineage
(``revision = 2``, ``parent_build_id`` = ``root_build_id`` = parent, ``lineage`` = [parent, rev2]);
``GET /apps/<rev2>/api/word`` → ``{"word": "<word>"}`` and ``/apps/<rev2>/`` contains the word;
``GET /apps/<parent>/api/word`` → 404 (the parent is untouched); the parent's HEAD (from its bundle) is an
ancestor of the revision's bundle; a ``claude_call kind=iterate`` log line; B3 held for both workers.

Budget: 3 h per build (usage-limit pauses extend it). Typical run: ~15–40 min in total.
"""

from __future__ import annotations

import time

import httpx
import pytest

from e2e_support import (
    TERMINAL_STATUSES,
    b3_violations,
    bundle_contains_ancestor,
    bundle_main_head,
    counter_brief,
    db_url,
    log_has_claude_call,
    prepare_database,
    random_unlock_word,
    read_worker_probe,
    seed_queued_build,
    start_server,
    stop_server,
    word_request,
    worker_probe_env,
)

pytestmark = [pytest.mark.real_claude, pytest.mark.real_e2e, pytest.mark.timeout(7 * 3600)]

PORT = 8016
DB_NAME = "code0_real_build_iter_test"
EMAIL = "build-iterate@smalltech.in"
BUILD_TIMEOUT_S = 3 * 3600
ITERATE_TIMEOUT_S = 3 * 3600
POLL_S = 10


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    base = tmp_path_factory.mktemp("real_build_iterate")
    url = db_url(DB_NAME)
    prepare_database(url)
    probe = base / "worker-probe.jsonl"
    srv = start_server(PORT, {
        "CODE0_ENV_FILE": None,      # read .env (token, harness) from the project root
        "CODE0_CLAUDE_BIN": None,    # the real CLI (from .env or the default `claude`)
        "CODE0_DATABASE_URL": url,
        "CODE0_NOTIFIER": "log",     # never a real Slack DM from a test
        "CODE0_RUNNER": "local",     # B3 locally: LocalRunner strips DB env/secrets, CODE0_STORAGE=service
        "CODE0_STORAGE": "local",    # the service's own bucket: <data_dir>/bucket
        **worker_probe_env(probe),
    }, data_dir=base / "data", log_path=base / "server.log", timeout=90)
    srv.probe = probe
    srv.work = base / "work"
    srv.work.mkdir(parents=True, exist_ok=True)
    print(f"\nserver log: {srv.log_path}\ndata dir:   {srv.data_dir}")
    yield srv
    stop_server(srv)


def _wait_terminal(api, build_id: str, budget_s: float) -> dict:
    """Poll until terminal; any (unexpected) question card gets "let code0 decide"; usage-limit pauses
    extend the budget."""
    deadline = time.monotonic() + budget_s
    last = None
    while True:
        r = api.get(f"/api/builds/{build_id}")
        assert r.status_code == 200, r.text
        build = r.json()
        for card in build.get("cards", []):
            if card["status"] == "pending":
                api.post(f"/api/builds/{build_id}/questions/{card['id']}/answer",
                         json={"let_code0_decide": True})
        if (build["status"], build["stage"]) != last:
            last = (build["status"], build["stage"])
            print(f"  {time.strftime('%H:%M:%S')} {build_id} status={build['status']} "
                  f"stage={build['stage']}")
        if build["status"] in TERMINAL_STATUSES:
            return build
        if build["status"] == "paused":
            deadline += POLL_S
        assert time.monotonic() < deadline, f"{build_id} still {build['status']} after {budget_s}s"
        time.sleep(POLL_S)


def _succeeded(build: dict) -> None:
    assert build["status"] == "succeeded", (
        f"{build['status']}: {build.get('failure_kind')} — {build.get('failure_reason')}\n"
        f"{build.get('output_tail') or ''}")


def _get_app(client: httpx.Client, path: str) -> httpx.Response:
    """GET under /apps/<id>/, waiting out the on-demand "Starting demo…" phase."""
    deadline = time.monotonic() + 180
    while True:
        r = client.get(path)
        starting = r.status_code == 503 or (r.status_code == 200 and "Starting demo" in r.text
                                             and r.headers.get("refresh"))
        if not starting or time.monotonic() > deadline:
            return r
        time.sleep(2)


def _assert_b3(server, build_id: str) -> None:
    probes = read_worker_probe(server.probe, build_id)
    assert probes, f"the worker of {build_id} never started through the probe"
    for rec in probes:
        assert b3_violations(rec) == [], rec


def test_real_build_then_one_real_change_request(server, api_factory):
    api = api_factory(server.url, EMAIL, "editor", "Build Iterate Tester")

    # 1. a real build from a seeded brief (no intake)
    parent = seed_queued_build(db_url(DB_NAME), EMAIL, **counter_brief())
    print(f"parent {parent}: {server.url}/b/{parent}")
    built = _wait_terminal(api, parent, BUILD_TIMEOUT_S)
    _succeeded(built)
    assert built["revision"] == 1 and built["can_iterate"] is True, built
    parent_bundle = server.data_dir / "bucket" / "builds" / parent / "repo.bundle"
    assert parent_bundle.is_file(), parent_bundle
    parent_head = bundle_main_head(parent_bundle)
    _assert_b3(server, parent)
    print(f"  parent HEAD {parent_head[:7]}")

    # 2. one real change request on it
    word = random_unlock_word()
    r = api.post(f"/api/builds/{parent}/iterate", json={"request": word_request(word)})
    assert r.status_code == 201, r.text
    child = r.json()
    rev2 = child["id"]
    assert child["revision"] == 2 and child["parent_build_id"] == parent and child["status"] == "queued"
    print(f"revision {rev2}: {server.url}/b/{rev2} (word {word!r})")

    final = _wait_terminal(api, rev2, ITERATE_TIMEOUT_S)
    _succeeded(final)

    # lineage on the revision's BuildDetail
    assert final["revision"] == 2 and final["parent_build_id"] == parent
    assert final["root_build_id"] == parent
    assert final["change_request"] == word_request(word)
    assert final["demo_url"] == f"{server.demos_url}/apps/{rev2}/"   # Phase 5: absolute, demos origin
    assert [(e["id"], e["revision"]) for e in final["lineage"]] == [(parent, 1), (rev2, 2)]
    assert final["lineage"][1]["change_request"] == word_request(word)
    assert final["latest_revision_id"] == rev2
    assert api.get(f"/api/builds/{parent}").json()["latest_revision_id"] == rev2

    # B3 for the revision's worker; its first CLI call is kind=iterate
    _assert_b3(server, rev2)
    assert log_has_claude_call(server.log_text(), "iterate"), "no claude_call kind=iterate in the logs"

    with httpx.Client(base_url=server.demos_url, timeout=30, follow_redirects=True) as client:
        got = _get_app(client, f"/apps/{rev2}/api/word")
        assert got.status_code == 200, got.text[:500]
        assert got.json() == {"word": word}, got.text[:500]
        home = _get_app(client, f"/apps/{rev2}/")
        assert home.status_code == 200 and word in home.text, home.text[:2000]
        old = _get_app(client, f"/apps/{parent}/api/word")   # the parent is untouched
        assert old.status_code == 404, (old.status_code, old.text[:500])

    # the parent's HEAD is an ancestor of the revision's bundle
    rev_bundle = server.data_dir / "bucket" / "builds" / rev2 / "repo.bundle"
    assert rev_bundle.is_file(), rev_bundle
    assert bundle_contains_ancestor(rev_bundle, parent_head, server.work)
    assert bundle_main_head(rev_bundle) != parent_head          # the revision committed on top
