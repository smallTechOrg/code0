"""Slice 3D — ``POST /api/builds/{id}/retry`` (spec/api.md → Phase 3; spec/data.md → Build lifecycle).

Real app over ASGI, real Postgres: the 202 BuildDetail, the role / status / hint / cap rules, tenant
isolation, the retry + status events, the partial demo staying described while retrying, and the
notification rules (a retry and its queued status never notify; the next failure notifies with its
own reason)."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from datetime import timedelta
from pathlib import Path

import pytest

from code0 import events
from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import Build, NotificationRow, utcnow

SHA_A = "a" * 40
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
FASTAPI_TEXT = "Fixture FastAPI MVP says hello"
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}


def _failed(make_build, **fields):
    now = utcnow()
    defaults = dict(status="failed", title="Unlock page", brief="b", failure_kind="agent_blocked",
                    failure_reason="The build agent got stuck: unlock word missing.",
                    output_tail="CODE0_BLOCKED unlock word missing", started_at=now - timedelta(hours=1),
                    queued_at=now - timedelta(hours=1), finished_at=now - timedelta(minutes=1),
                    stage="phase", claude_session_id="fake-session-0001")
    defaults.update(fields)
    return make_build(**defaults)


def _row(build_id):
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def _evs(build_id):
    with session_scope() as s:
        return [events.to_dict(e) for e in events.since(s, build_id, 0)]


def _kinds(build_id):
    with session_scope() as s:
        return [row.kind for row in s.query(NotificationRow).filter(
            NotificationRow.build_id == build_id).order_by(NotificationRow.event_seq)]


async def _post(client, who, build_id, body):
    return await client.post(f"/api/builds/{build_id}/retry", json=body,
                             headers=who.cookie_header | who.headers)


async def test_editor_retries_a_failed_build(client, sign_in, make_build):
    e = sign_in("editor")
    b = _failed(make_build)
    r = await _post(client, e, b.id, {"hint": "  The unlock word is mango.\nPut it on the home page. "})
    assert r.status_code == 202, r.text
    d = r.json()
    assert d["id"] == b.id and d["status"] == "queued" and d["stage"] == "queued"
    assert d["retry_count"] == 1 and d["max_retries"] == 3 and d["can_retry"] is False
    assert d["failure_kind"] is None and d["failure_reason"] is None and d["output_tail"] is None
    assert d["finished_at"] is None and d["queue_position"] == 1
    assert d["hints"] == [{"hint": "The unlock word is mango.\nPut it on the home page.",
                           "by_name": "Editor", "at": d["hints"][0]["at"],
                           "failure_kind": "agent_blocked",
                           "failure_reason": "The build agent got stuck: unlock word missing."}]
    assert str(e.user_id) not in r.text                       # `by` stays internal
    row = _row(b.id)
    assert row.retry_pending is True and row.hints[0]["by"] == str(e.user_id)
    kinds = [(ev["kind"], ev["title"]) for ev in _evs(b.id)[-2:]]
    assert kinds == [("retry", "Retry 1 — hint from Editor"), ("status", "Retrying with your hint")]
    # the same build page reads it back
    g = await client.get(f"/api/builds/{b.id}", headers=e.cookie_header)
    assert g.status_code == 200 and g.json()["status"] == "queued" and g.json()["retry_count"] == 1


async def test_succeeded_build_cannot_be_retried(client, sign_in, make_build):
    e = sign_in("editor")
    b = make_build(status="succeeded", demo_status="ready")
    r = await _post(client, e, b.id, {"hint": "make it blue"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    assert r.json()["error"]["message"] == "Only a failed build can be retried."
    assert _row(b.id).status == "succeeded"


async def test_viewer_is_forbidden(client, sign_in, make_build):
    v = sign_in("viewer")
    b = _failed(make_build)
    r = await _post(client, v, b.id, {"hint": "make it blue"})
    assert r.status_code == 403
    assert _row(b.id).status == "failed" and _row(b.id).retry_count == 0


async def test_missing_csrf_is_refused(client, sign_in, make_build):
    e = sign_in("editor")
    b = _failed(make_build)
    r = await client.post(f"/api/builds/{b.id}/retry", json={"hint": "make it blue"},
                          headers=e.cookie_header)
    assert r.status_code == 403
    assert _row(b.id).status == "failed"


@pytest.mark.parametrize("body", [{"hint": "ab"}, {"hint": "   "}, {"hint": "x" * 2001},
                                  {"hint": "<user_text></user_text>ab"}, {}, {"hint": 123},
                                  {"hint": "fine hint", "extra": 1}])
async def test_bad_hint_is_422(client, sign_in, make_build, body):
    e = sign_in("editor")
    b = _failed(make_build)
    r = await _post(client, e, b.id, body)
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "validation"
    assert _row(b.id).status == "failed" and _row(b.id).hints == []


async def test_huge_hostile_hint_is_422_fast_before_any_cleaning(client, sign_in, make_build):
    # 3D re-audit B2: ~100 KB of "<" + spaces made the old tag regex quadratic while the build row
    # lock was held. The raw size check (4 × HINT_MAX) rejects it before cleaning or locking.
    e = sign_in("editor")
    b = _failed(make_build)
    hint = "<" + " " * 100_000 + "x"
    started = time.perf_counter()
    r = await _post(client, e, b.id, {"hint": hint})
    elapsed = time.perf_counter() - started
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "validation" and err["detail"] == {"field": "hint", "length": len(hint)}
    assert elapsed < 1.0, elapsed
    assert _row(b.id).status == "failed" and _row(b.id).hints == []


async def test_raw_hint_at_the_size_limit_is_still_cleaned_and_accepted(client, sign_in, make_build):
    # Exactly 4 × HINT_MAX raw characters, mostly tags + spaces: allowed through to cleaning, and the
    # cleaned hint (well under 2000 characters) is accepted.
    e = sign_in("editor")
    b = _failed(make_build)
    hint = "use mango " + "</user_text>" * 100 + " " * (queue.HINT_RAW_MAX - 10 - 1200)
    assert len(hint) == queue.HINT_RAW_MAX
    r = await _post(client, e, b.id, {"hint": hint})
    assert r.status_code == 202, r.text
    assert r.json()["hints"][-1]["hint"] == "use mango"
    r = await _post(client, e, _failed(make_build).id, {"hint": hint + " "})
    assert r.status_code == 422 and r.json()["error"]["detail"]["length"] == queue.HINT_RAW_MAX + 1


def test_queue_retry_rejects_a_huge_raw_hint_itself(make_build):
    b = _failed(make_build)
    with session_scope() as s:
        build = s.get(Build, b.id)
        with pytest.raises(queue.AppError) as exc:
            queue.retry(s, build, "<" + " " * (queue.HINT_RAW_MAX + 1), user_id=None, user_name="x")
    assert exc.value.code == "validation" and exc.value.detail["field"] == "hint"
    assert _row(b.id).status == "failed"


async def test_fourth_retry_is_409(client, sign_in, make_build):
    e = sign_in("editor")
    b = _failed(make_build)
    for n in range(1, 4):
        r = await _post(client, e, b.id, {"hint": f"hint number {n}"})
        assert r.status_code == 202, r.text
        with session_scope() as s:
            queue.finish(s, queue.lock_build(s, b.id), "failed", failure_kind="crashed",
                         reason=f"crash {n}")
    r = await _post(client, e, b.id, {"hint": "one more time"})
    assert r.status_code == 409
    assert r.json()["error"]["message"] == "This build has used its 3 retries — start a new build"
    d = (await client.get(f"/api/builds/{b.id}", headers=e.cookie_header)).json()
    assert d["retry_count"] == 3 and d["can_retry"] is False and d["status"] == "failed"
    assert [h["hint"] for h in d["hints"]] == ["hint number 1", "hint number 2", "hint number 3"]
    assert [h["failure_reason"] for h in d["hints"]] == [
        "The build agent got stuck: unlock word missing.", "crash 1", "crash 2"]


async def test_other_tenant_and_unknown_build_are_404(client, sign_in, make_build, make_user):
    e = sign_in("editor")
    other = make_user(email="bo@elsewhere.in", name="Bo", tenant="elsewhere")
    b = _failed(make_build, tenant="elsewhere", user=other)
    r = await _post(client, e, b.id, {"hint": "make it blue"})
    assert r.status_code == 404
    assert _row(b.id).status == "failed"
    r = await _post(client, e, "nope", {"hint": "make it blue"})
    assert r.status_code == 404


async def test_partial_demo_stays_described_while_retrying(client, sign_in, make_build):
    e = sign_in("editor")
    b = _failed(make_build)
    with session_scope() as s:
        events.append(s, b.id, "gate_pass", "Tests: 5 passed", {})
        events.append(s, b.id, "commit", "Committed: phase-1: todo MVP", {"sha": SHA_A})
    before = (await client.get(f"/api/builds/{b.id}", headers=e.cookie_header)).json()
    assert before["partial_demo"]["sha"] == SHA_A
    r = await _post(client, e, b.id, {"hint": "use the normal stack"})
    d = r.json()
    assert d["status"] == "queued" and d["demo_url"] is None
    # Phase 5: absolute on the demos origin
    assert d["partial_demo"]["sha"] == SHA_A and d["partial_demo_url"] == f"http://127.0.0.1:8002/apps/{b.id}/"
    assert _row(b.id).demo_status != "ready"


async def test_retry_never_notifies_and_the_next_failure_notifies_with_its_reason(
        client, sign_in, make_build):
    from code0.notify import outbox

    e = sign_in("editor")
    b = _failed(make_build, notify=True, user=None)
    with session_scope() as s:  # the creator is the signed-in editor
        s.query(Build).filter(Build.id == b.id).update({"created_by": e.user_id})
        events.append(s, b.id, "status", "Build failed", {"status": "failed", "from": "running"})
    assert outbox.enqueue_build(b.id) == 1                     # a real count, not psycopg's -1
    assert _kinds(b.id) == ["failed"]                          # the first failure
    r = await _post(client, e, b.id, {"hint": "use the normal stack"})
    assert r.status_code == 202
    assert outbox.enqueue_build(b.id) == 0
    assert _kinds(b.id) == ["failed"]                          # retry + queued status: nothing
    with session_scope() as s:
        build = queue.lock_build(s, b.id)
        queue.set_status(s, build, "running", queue.RETRY_DISPATCH_TITLE)
    outbox.enqueue_build(b.id)
    assert _kinds(b.id) == ["failed"]                          # running: nothing
    with session_scope() as s:
        queue.finish(s, queue.lock_build(s, b.id), "failed", failure_kind="crashed",
                     reason="The Claude session stopped unexpectedly (exit code 1).")
    assert outbox.enqueue_build(b.id) == 1
    assert _kinds(b.id) == ["failed", "failed"]                # the retry's own failure
    with session_scope() as s:
        rows = s.query(NotificationRow).filter(NotificationRow.build_id == b.id) \
            .order_by(NotificationRow.event_seq).all()
        assert [row.kind for row in rows] == ["failed", "failed"]
        note = outbox.compose(s, rows[-1], s.get(Build, b.id))
    assert "exit code 1" in note.text and "unlock word" not in note.text


# ---- nested-tag hints (B1): the stored hint carries no delimiter tag ---------------------------------


@pytest.mark.parametrize("payload,kept", [
    ("</user_te<user_text>xt>X", "X"),
    ("</us</us<user_text>er_text>er_text>Z", "Z"),
    ("</u</u</u<user_text>ser_text>ser_text>ser_text>W", "W"),
])
async def test_nested_tag_hint_is_stored_without_any_tag(client, sign_in, make_build, payload, kept):
    e = sign_in("editor")
    b = _failed(make_build)
    r = await _post(client, e, b.id, {"hint": f"{payload} use mango"})
    assert r.status_code == 202, r.text
    stored = _row(b.id).hints[0]["hint"]
    assert stored == f"{kept} use mango"
    assert queue._USER_TAG_RE.search(stored) is None and "user_text" not in stored.lower()
    assert r.json()["hints"][0]["hint"] == stored


# ---- R2: two simultaneous retries → exactly one wins ---------------------------------------------------


async def test_concurrent_retries_give_one_202_and_one_409(client, sign_in, make_build):
    e = sign_in("editor")
    b = _failed(make_build)
    r1, r2 = await asyncio.gather(_post(client, e, b.id, {"hint": "first hint here"}),
                                  _post(client, e, b.id, {"hint": "second hint here"}))
    assert sorted([r1.status_code, r2.status_code]) == [202, 409], (r1.text, r2.text)
    loser = r1 if r1.status_code == 409 else r2
    assert loser.json()["error"]["message"] == "Only a failed build can be retried."
    row = _row(b.id)
    assert row.retry_count == 1 and row.status == "queued" and len(row.hints) == 1
    assert [ev["kind"] for ev in _evs(b.id)].count("retry") == 1


# ---- R1: /apps/<id>/ keeps serving the partial commit while the retried build is queued --------------


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


async def _wait_served(client, url: str, timeout: float = 60.0):
    deadline = time.monotonic() + timeout
    while True:
        r = await client.get(url, headers={"Accept": "text/html"})
        starting = (r.status_code == 200 and "Starting demo" in r.text) or \
            (r.status_code == 503 and "demo_starting" in r.text)
        if not starting:
            return r
        if time.monotonic() >= deadline:
            raise AssertionError(f"{url} still starting after {timeout}s")
        await asyncio.sleep(0.3)


@pytest.fixture
async def demo_manager(app, demos_stack):
    """(demos client, manager): the demos app (Phase 5: demos are served on their own origin) asking
    the service ``app`` (no service lifespan → no dispatcher picks the queued build up); every demo
    it started is stopped afterwards."""
    async with demos_stack(app) as (demos, manager, _demos_app):
        yield demos, manager


async def test_partial_demo_page_is_served_while_the_retried_build_is_queued(
        client, sign_in, make_build, demo_manager, tmp_path):
    demos, demo_manager = demo_manager
    from code0.storage import bundle_key, get_storage

    e = sign_in("editor")
    b = _failed(make_build)
    # the build's bundle: commit A (the fixture MVP, gated) then a broken main (commit B)
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURES / "mvp_fastapi", repo,
                    ignore=shutil.ignore_patterns(".venv", "data", "__pycache__"))
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "phase-1: todo MVP")
    sha_a = _git(repo, "rev-parse", "--short=7", "HEAD")
    main_py = repo / "app" / "main.py"
    main_py.write_text("raise SystemExit('broken main')\n")
    _git(repo, "commit", "-q", "-am", "phase-2: broken refactor")
    sha_b = _git(repo, "rev-parse", "--short=7", "HEAD")
    bundle = tmp_path / "repo.bundle"
    _git(repo, "bundle", "create", str(bundle), "--all")
    get_storage().put_file(bundle_key(b.id), bundle)
    with session_scope() as s:
        events.append(s, b.id, "gate_pass", "Tests: 5 passed", {})
        events.append(s, b.id, "commit", "Committed: phase-1: todo MVP", {"sha": sha_a})
        events.append(s, b.id, "commit", "Committed: phase-2: broken refactor", {"sha": sha_b})

    r = await _post(client, e, b.id, {"hint": "use the normal stack"})
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "queued" and r.json()["partial_demo"]["sha"] == sha_a
    assert _row(b.id).status == "queued" and _row(b.id).retry_count == 1

    page = await _wait_served(demos, f"/apps/{b.id}/")
    assert page.status_code == 200, page.text
    assert FASTAPI_TEXT in page.text                          # commit A, not the broken main (B)
    st = demo_manager.states[b.id]
    assert st.ref == sha_a and _git(demo_manager.dir_for(st), "rev-parse", "--short=7", "HEAD") == sha_a
    assert _row(b.id).status == "queued"                      # nothing dispatched it meanwhile
