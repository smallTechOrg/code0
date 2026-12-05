"""End-to-end 1D lifecycle on a live server: dispatcher + LocalRunner + stub worker subprocesses."""

from __future__ import annotations

import json
import time

from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow


def status_of(build_id: str) -> str:
    with session_scope() as s:
        return s.get(Build, build_id).status


def build_row(build_id: str) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def test_two_builds_back_to_back(start_server, stub_worker, queued_build, sign_in, h):
    live = start_server()
    first, second = queued_build(), queued_build()
    h.wait_for(lambda: status_of(first.id) == "running")
    rec = h.wait_for(lambda: stub_worker.record(first.id).get("pid") and stub_worker.record(first.id))
    assert rec["argv"][1:] == ["run", first.id]
    assert build_row(first.id).runner_ref == f"local:{rec['pid']}"
    assert rec["token_sha256"] == build_row(first.id).bridge_token_hash
    v = sign_in("viewer")
    with h.http(live, v) as c:
        time.sleep(1.0)  # several dispatcher ticks: the slot stays held
        row = c.get(f"/api/builds/{second.id}").json()
        assert row["status"] == "queued" and row["queue_position"] == 1
    stub_worker.release(first.id)
    h.wait_for(lambda: status_of(first.id) == "succeeded")
    released_at = time.monotonic()
    h.wait_for(lambda: status_of(second.id) == "running", timeout=5)
    assert time.monotonic() - released_at < 5
    stub_worker.release(second.id)
    h.wait_for(lambda: status_of(second.id) == "succeeded")
    with h.http(live, v) as c:
        detail = c.get(f"/api/builds/{first.id}").json()
    assert detail["demo_url"] == f"http://127.0.0.1:8002/apps/{first.id}/"   # Phase 5: demos origin
    assert detail["timers"]["total_s"] >= 1
    assert [s["stage"] for s in detail["timers"]["stages"]] == ["queued"]


def test_cancel_running_build_worker_stops_itself(start_server, stub_worker, queued_build,
                                                  sign_in, h):
    live = start_server()
    b = queued_build()
    pid = h.wait_for(lambda: stub_worker.record(b.id).get("pid"))
    e = sign_in("editor")
    with h.http(live, e) as c:
        t0 = time.monotonic()
        r = c.post(f"/api/builds/{b.id}/cancel")
        assert r.status_code == 202
        h.wait_for(lambda: status_of(b.id) == "cancelled", timeout=10)
        h.wait_for(lambda: not h.pid_alive(pid), timeout=10)
        assert time.monotonic() - t0 < 10


def test_cancel_kills_unresponsive_worker_group(start_server, stub_worker, queued_build, sign_in, h):
    stub_worker.mode("ignore_term")
    live = start_server()
    b = queued_build()
    rec = h.wait_for(lambda: stub_worker.record(b.id).get("grandchild_pid") and stub_worker.record(b.id))
    e = sign_in("editor")
    with h.http(live, e) as c:
        t0 = time.monotonic()
        assert c.post(f"/api/builds/{b.id}/cancel").status_code == 202
        h.wait_for(lambda: status_of(b.id) == "cancelled", timeout=10)
        assert time.monotonic() - t0 < 10
        assert not h.pid_alive(rec["pid"]) and not h.pid_alive(rec["grandchild_pid"])
        detail = c.get(f"/api/builds/{b.id}").json()
    assert detail["status"] == "cancelled" and detail["finished_at"]


def test_ask_user_round_trip_through_bridge_endpoints(start_server, stub_worker, queued_build,
                                                      sign_in, h):
    stub_worker.mode("ask")
    live = start_server()
    b = queued_build()
    card_id = h.wait_for(lambda: stub_worker.record(b.id).get("card_id"))
    h.wait_for(lambda: status_of(b.id) == "waiting")
    e = sign_in("editor")
    with h.http(live, e) as c:
        detail = c.get(f"/api/builds/{b.id}").json()
        assert detail["needs_you"] is True and detail["cards"][0]["source"] == "build"
        r = c.post(f"/api/builds/{b.id}/questions/{card_id}/answer",
                   json={"answers": [{"question_id": "q1", "selected": ["SQLite blobs"]}]})
        assert r.status_code == 200
    result = h.wait_for(lambda: stub_worker.record(b.id).get("ask_result"))
    assert result["status"] == "answered" and result["answers"][0]["selected"] == ["SQLite blobs"]
    assert result["answered_by_name"] == "Editor"
    h.wait_for(lambda: status_of(b.id) == "running")
    stub_worker.release(b.id)
    h.wait_for(lambda: status_of(b.id) == "succeeded")


def test_ask_user_timeout_returns_defaults(start_server, stub_worker, queued_build, monkeypatch, h):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_ANSWER_TIMEOUT_MIN", "0.02")  # ~1.2 s
    reset_settings()
    stub_worker.mode("ask")
    start_server()
    b = queued_build()
    result = h.wait_for(lambda: stub_worker.record(b.id).get("ask_result"), timeout=15)
    assert result["status"] == "assumed" and result["answers"][0]["selected"] == ["Local disk"]
    assert result["answers"][0]["assumed"] is True
    h.wait_for(lambda: status_of(b.id) == "running")
    from code0 import events

    with session_scope() as s:
        titles = [(e.kind, e.title) for e in events.since(s, b.id, 0)]
    assert ("assumed", "Assumed: Where should uploaded files live? → Local disk") in titles
    stub_worker.release(b.id)
    h.wait_for(lambda: status_of(b.id) == "succeeded")


def test_crashed_worker_is_marked_interrupted(start_server, stub_worker, queued_build, h):
    stub_worker.mode("crash")
    start_server()
    b = queued_build()
    h.wait_for(lambda: status_of(b.id) == "failed", timeout=10)
    row = build_row(b.id)
    assert row.failure_kind == "interrupted"
    assert row.failure_reason == "The build machine stopped while working."


def test_sse_live_stream_and_reconnect_without_gaps(start_server, stub_worker, queued_build,
                                                    sign_in, h):
    live = start_server()
    b = queued_build()
    h.wait_for(lambda: status_of(b.id) == "running")
    v = sign_in("viewer")
    from code0 import events

    seen: list[int] = []
    with h.http(live, v) as c:
        with c.stream("GET", f"/api/builds/{b.id}/events") as resp:
            assert resp.headers["content-type"].startswith("text/event-stream")
            lines = resp.iter_lines()
            appended = False
            for line in lines:
                if line.startswith("id: "):
                    seen.append(int(line[4:]))
                if not appended and len(seen) == 2:   # status queued, running replayed
                    with session_scope() as s:
                        events.append(s, b.id, "stage", "Writing the spec", {"stage": "spec"})
                    appended = True
                if len(seen) == 3:
                    break
        assert seen == [1, 2, 3]
        # reconnect from the last seq: only newer events, no duplicates
        with session_scope() as s:
            events.append(s, b.id, "commit", "Committed: phase-1: skeleton", {})
        stub_worker.release(b.id)
        h.wait_for(lambda: status_of(b.id) == "succeeded")
        r = c.get(f"/api/builds/{b.id}/events", headers={"Last-Event-ID": "3"})
        ids = [int(ln[4:]) for ln in r.text.splitlines() if ln.startswith("id: ")]
        datas = [json.loads(ln[6:]) for ln in r.text.splitlines() if ln.startswith("data: ")]
    assert ids == list(range(4, 4 + len(ids))) and ids[0] == 4
    assert datas[0]["kind"] == "commit" and datas[-1]["kind"] in ("status", "done")


def test_restart_recovers_orphans_and_keeps_live_workers(start_server, stub_worker, make_build,
                                                         queued_build, h):
    live = start_server()
    survivor = queued_build()
    pid = h.wait_for(lambda: stub_worker.record(survivor.id).get("pid"))
    live.stop()  # server goes down; the worker (own process group) keeps running
    assert h.pid_alive(pid)
    orphan = make_build(status="running", runner_ref="local:999999", heartbeat_at=utcnow(),
                        started_at=utcnow())
    start_server()
    h.wait_for(lambda: status_of(orphan.id) == "failed")
    assert build_row(orphan.id).failure_kind == "interrupted"
    time.sleep(0.6)
    assert status_of(survivor.id) == "running"
    stub_worker.release(survivor.id)
    h.wait_for(lambda: status_of(survivor.id) == "succeeded")
    h.wait_for(lambda: not h.pid_alive(pid))
    assert queue.HEARTBEAT_STALE_S == 180.0
