"""Phase 3 gate step 4 — a REAL hint & retry with the real Claude CLI and the installed harness, driven
over the HTTP API against a live ``python -m code0`` on port 8013.

Skipped unless ``CODE0_REAL_CLAUDE=1`` and ``CODE0_REAL_E2E=1`` (it spends real Claude quota):

    CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_hint_retry.py -q -s

The server reads ``.env`` (Claude token / harness settings) but uses its own database
``code0_3e_real_test`` (recreated here), a temp data dir and ``CODE0_NOTIFIER=log`` (never a real
Slack message from a test). To spend minimal quota the test does NOT run intake: it creates the build
in this process with a fixed brief and enqueues it in the same database
(``e2e_support.seed_queued_build``). The brief's Constraints line makes the first attempt impossible:
the home page must show an "unlock word" that only the hint gives.

Asserts: the first attempt ends ``failed`` / ``agent_blocked`` within 15 min of active time (else
"constraint ignored"); ``POST /api/builds/<id>/retry`` with "The unlock word is <random word>. Put it on
the home page." → 202; the build passes through ``queued``/``running`` again and reaches ``succeeded``
(3 h; usage-limit pauses extend both budgets); the server log has a ``claude_call`` with
``kind=retry``; ``GET /apps/<id>/`` is 200 HTML containing the word; ≥ 1 ``gate_pass`` and ≥ 1
``commit`` highlight after the retry highlight.
"""

from __future__ import annotations

import time

import httpx
import pytest

from e2e_support import (
    TERMINAL_STATUSES,
    db_url,
    kinds_after,
    log_has_claude_call,
    prepare_database,
    random_unlock_word,
    read_events,
    seed_queued_build,
    start_server,
    statuses_after,
    stop_server,
    unlock_brief,
    unlock_hint,
)

pytestmark = [pytest.mark.real_claude, pytest.mark.real_e2e, pytest.mark.timeout(4 * 3600)]

PORT = 8013
DB_NAME = "code0_3e_real_test"
EMAIL = "hint-retry@smalltech.in"
FIRST_ATTEMPT_S = 15 * 60
RETRY_S = 3 * 3600
POLL_S = 10


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    base = tmp_path_factory.mktemp("hint_retry")
    url = db_url(DB_NAME)
    prepare_database(url)
    srv = start_server(PORT, {
        "CODE0_ENV_FILE": None,      # read .env (token, harness) from the project root
        "CODE0_CLAUDE_BIN": None,    # the real CLI (from .env or the default `claude`)
        "CODE0_DATABASE_URL": url,
        "CODE0_NOTIFIER": "log",     # never a real Slack DM from a test
    }, data_dir=base / "data", log_path=base / "server.log", timeout=90)
    print(f"\nserver log: {srv.log_path}\ndata dir:   {srv.data_dir}")
    yield srv
    stop_server(srv)


def _wait(api, build_id: str, *, budget_s: float, until) -> dict:
    """Poll the build until ``until(build)``; usage-limit pauses extend the budget."""
    deadline = time.monotonic() + budget_s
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
        if until(build):
            return build
        if build["status"] == "paused":
            deadline += POLL_S
        if time.monotonic() > deadline:
            return build
        time.sleep(POLL_S)


def _get_app(client: httpx.Client, path: str) -> httpx.Response:
    """GET under /apps/<id>/, waiting out the on-demand "Starting demo…" page."""
    deadline = time.monotonic() + 180
    while True:
        r = client.get(path)
        starting = r.status_code == 503 or (r.status_code == 200 and "Starting demo" in r.text
                                             and r.headers.get("refresh"))
        if not starting or time.monotonic() > deadline:
            return r
        time.sleep(2)


def test_blocked_build_is_rescued_by_a_hint(server, api_factory):
    api = api_factory(server.url, EMAIL, "editor", "Hint Tester")
    seed = unlock_brief()
    build_id = seed_queued_build(db_url(DB_NAME), EMAIL, **seed)
    print(f"build {build_id}: {server.url}/b/{build_id}")

    # attempt 1: the unlock-word constraint must stop the agent
    first = _wait(api, build_id, budget_s=FIRST_ATTEMPT_S, until=lambda b: b["status"] in TERMINAL_STATUSES)
    if first["status"] == "succeeded":
        pytest.fail("constraint ignored: the first attempt succeeded without the unlock word")
    assert first["status"] == "failed", (
        f"first attempt not finished in {FIRST_ATTEMPT_S}s: status={first['status']}")
    assert first["failure_kind"] == "agent_blocked", (
        f"{first['failure_kind']}: {first['failure_reason']}\n{first.get('output_tail') or ''}")
    assert first["can_retry"] is True and first["retry_count"] == 0

    # the hint carries the word
    word = random_unlock_word()
    r = api.post(f"/api/builds/{build_id}/retry", json={"hint": unlock_hint(word)})
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "queued" and r.json()["retry_count"] == 1
    print(f"  retried with unlock word {word!r}")

    final = _wait(api, build_id, budget_s=RETRY_S, until=lambda b: b["status"] in TERMINAL_STATUSES)
    assert final["status"] == "succeeded", (
        f"{final['status']}: {final.get('failure_kind')} — {final.get('failure_reason')}\n"
        f"{final.get('output_tail') or ''}")
    assert final["demo_url"] == f"{server.demos_url}/apps/{build_id}/"   # Phase 5: absolute, demos origin
    assert [h["hint"] for h in final["hints"]] == [unlock_hint(word)]
    assert final["hints"][0]["failure_kind"] == "agent_blocked"

    events = read_events(api, build_id)
    after_retry_status = statuses_after(events, "retry")
    assert "queued" in after_retry_status and "running" in after_retry_status, after_retry_status
    after = kinds_after(events, "retry")
    assert after.count("gate_pass") >= 1, after
    assert after.count("commit") >= 1, after
    assert "demo_ready" in after, after

    assert log_has_claude_call(server.log_text(), "retry"), "no claude_call kind=retry in the server log"

    with httpx.Client(base_url=server.demos_url, timeout=30, follow_redirects=True) as client:
        page = _get_app(client, f"/apps/{build_id}/")
    assert page.status_code == 200, page.text[:500]
    assert "text/html" in page.headers.get("content-type", "")
    assert word in page.text, f"unlock word {word!r} not on the home page:\n{page.text[:2000]}"
