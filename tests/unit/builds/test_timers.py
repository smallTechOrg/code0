"""builds/timers.py — pure timer computation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from code0.builds import timers

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def ev(kind, minutes, **detail):
    return {"kind": kind, "detail": detail, "created_at": at(minutes)}


def build(started=None, finished=None, paused_seconds=0):
    return SimpleNamespace(started_at=started, finished_at=finished, paused_seconds=paused_seconds)


def test_not_started_build_has_zero_total_but_intake_and_queued_stages():
    evs = [ev("status", 0, status="intake"), ev("status", 5, status="queued")]
    t = timers.compute(build(), evs, now=at(7))
    assert (t["total_s"], t["active_s"], t["paused_s"]) == (0, 0, 0)
    assert [(s["stage"], s["seconds"], s["ended_at"]) for s in t["stages"]] == [
        ("intake", 300, at(5).isoformat()), ("queued", 120, None)]


def test_finished_build_stages_merge_repeats_and_exclude_paused_time():
    evs = [
        ev("status", 0, status="intake"), ev("status", 10, status="queued"),
        ev("status", 12, status="running"),
        ev("stage", 12, stage="build_started"),
        ev("stage", 15, stage="spec"), ev("stage", 25, stage="spec"),   # milestone: same segment
        ev("stage", 30, stage="scaffold"),
        ev("paused", 40, resets_at="x"), ev("status", 40, status="paused"),
        ev("resumed", 70), ev("status", 70, status="running"),
        ev("stage", 80, stage="verify"),
        ev("status", 90, status="succeeded"),
    ]
    b = build(started=at(12), finished=at(90))
    t = timers.compute(b, evs, now=at(500))
    assert t["total_s"] == 78 * 60
    assert t["paused_s"] == 30 * 60
    assert t["active_s"] == 48 * 60
    stages = {s["stage"]: s["seconds"] for s in t["stages"]}
    assert stages == {"intake": 600, "queued": 120, "build_started": 180, "spec": 900,
                      "scaffold": (50 - 30) * 60, "verify": 600}
    assert t["stages"][-1]["ended_at"] == at(90).isoformat()


def test_open_pause_counts_until_now_and_paused_seconds_column_is_a_floor():
    evs = [ev("stage", 0, stage="build_started"), ev("paused", 10)]
    b = build(started=at(0), paused_seconds=3600)  # worker accounted an earlier pause not in events
    t = timers.compute(b, evs, now=at(20))
    assert t["paused_s"] == 3600 + 600
    assert t["active_s"] == 0  # never negative
    assert t["stages"][0]["ended_at"] is None and t["stages"][0]["seconds"] == 600
    assert timers.open_pause_seconds(evs, at(20)) == 600


def test_no_events_and_orm_like_objects():
    b = build(started=at(0))
    assert timers.compute(b, [], now=at(1)) == {"total_s": 60, "active_s": 60, "paused_s": 0,
                                                "stages": []}
    orm_like = SimpleNamespace(kind="stage", detail=None, created_at=at(0))
    assert timers.compute(b, [orm_like], now=at(1))["stages"] == []  # stage without a value


def test_moving_to_running_ends_the_queued_segment():
    """Smoke regression: queued 83 s > total 66 s — the running status must end "queued"."""
    s0 = T0
    evs = [{"kind": "status", "detail": {"status": "queued"}, "created_at": s0},
           {"kind": "status", "detail": {"status": "running"}, "created_at": s0 + timedelta(seconds=17)},
           {"kind": "progress", "detail": {}, "created_at": s0 + timedelta(seconds=40)},
           {"kind": "status", "detail": {"status": "succeeded"}, "created_at": s0 + timedelta(seconds=83)}]
    b = build(started=s0 + timedelta(seconds=17), finished=s0 + timedelta(seconds=83))
    t = timers.compute(b, evs, now=s0 + timedelta(seconds=500))
    assert t["total_s"] == 66
    assert [(s["stage"], s["seconds"]) for s in t["stages"]] == [("queued", 17)]
    assert t["stages"][0]["ended_at"] == (s0 + timedelta(seconds=17)).isoformat()
    # live (not finished yet): queued is closed, not open-ended
    live = timers.compute(build(started=s0 + timedelta(seconds=17)), evs[:3], now=s0 + timedelta(seconds=60))
    assert live["stages"] == [{"stage": "queued", "started_at": s0.isoformat(),
                               "ended_at": (s0 + timedelta(seconds=17)).isoformat(), "seconds": 17}]


def test_repo_change_waits_for_approval_and_publishing_are_stages():
    """R3-H: ``awaiting_approval`` and ``publishing`` statuses open their own rail segments, closed by the next
    status; the worker's own ``repo_*`` stage events sit between them."""
    evs = [ev("status", 0, status="queued"), ev("status", 1, status="running"),
           ev("stage", 1, stage="repo_plan"), ev("status", 6, status="awaiting_approval"),
           ev("status", 36, status="queued"), ev("status", 37, status="running"),
           ev("stage", 37, stage="repo_work"), ev("stage", 50, stage="repo_test"),
           ev("status", 55, status="publishing"), ev("status", 56, status="succeeded")]
    t = timers.compute(build(started=at(1), finished=at(56)), evs, now=at(90))
    assert [(s["stage"], s["seconds"]) for s in t["stages"]] == [
        ("queued", 60), ("repo_plan", 300), ("awaiting_approval", 1800), ("queued", 60), ("repo_work", 780),
        ("repo_test", 300), ("publishing", 60)]
