"""Build timers (spec/api.md ``Timers``; spec/capabilities/autonomous-build.md) — pure functions.

``compute(build, events, now)`` → ``{total_s, active_s, paused_s, stages: [{stage, started_at,
ended_at|null, seconds}]}``:

- ``total_s`` = (finished_at or now) − started_at (0 before the build starts).
- Paused intervals open at a ``paused`` event (or a ``status`` event to ``paused``) and close at the
  next ``resumed`` event or ``status`` event to any other status; an open interval runs to
  finished_at/now. ``paused_s`` = max(builds.paused_seconds, closed intervals) + the open interval.
- ``active_s`` = total_s − paused_s (≥ 0).
- Stage segments start at each ``stage`` event (``detail.stage``) and at ``status`` events to
  ``intake``/``queued`` (the rail's "Questions" and "Queued" steps). Consecutive events with the
  same stage value extend one segment (e.g. "Writing the spec" then "Spec written"). A segment ends
  where the next begins (an intake/queued segment also ends at the next status event that leaves
  it, e.g. → running); the last one ends at finished_at (terminal) or is open (``ended_at`` null,
  live). ``seconds`` excludes paused time inside the segment.

``active_seconds(build, events, now, since=attempt_started_at)`` (Phase 3) is the per-attempt active
time the watchdog's cap uses; ``compute``'s displayed totals are unchanged by a retry.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Iterable

from code0.db.models import BuildStatus, EventKind, Stage, utcnow
from code0.timefmt import iso

STATUS_STAGES = {BuildStatus.intake.value: Stage.intake.value,
                 BuildStatus.queued.value: Stage.queued.value,
                 # Round 2 R3: a repo change's two waits, so the rail can show how long each took
                 BuildStatus.awaiting_approval.value: Stage.awaiting_approval.value,
                 BuildStatus.publishing.value: Stage.publishing.value}


@dataclass(frozen=True)
class EventView:
    kind: str
    detail: dict[str, Any]
    created_at: datetime


def _as_view(e: Any) -> EventView:
    if isinstance(e, EventView):
        return e
    if isinstance(e, dict):
        return EventView(e["kind"], e.get("detail") or {}, e["created_at"])
    return EventView(e.kind, e.detail or {}, e.created_at)


def _secs(a: datetime, b: datetime) -> float:
    return max(0.0, (b - a).total_seconds())


def paused_intervals(events: Iterable[Any], end: datetime) -> tuple[list[tuple[datetime, datetime]],
                                                                   tuple[datetime, datetime] | None]:
    """(closed intervals, open interval or None)."""
    closed: list[tuple[datetime, datetime]] = []
    start: datetime | None = None
    for e in map(_as_view, events):
        status = e.detail.get("status") if e.kind == EventKind.status else None
        if e.kind == EventKind.paused or status == BuildStatus.paused:
            if start is None:
                start = e.created_at
        elif e.kind == EventKind.resumed or (status is not None and status != BuildStatus.paused):
            if start is not None:
                closed.append((start, e.created_at))
                start = None
    return closed, ((start, end) if start is not None else None)


def _overlap(a0: datetime, a1: datetime, intervals: list[tuple[datetime, datetime]]) -> float:
    total = 0.0
    for b0, b1 in intervals:
        lo, hi = max(a0, b0), min(a1, b1)
        if hi > lo:
            total += (hi - lo).total_seconds()
    return total


def stage_of(e: EventView) -> str | None:
    if e.kind == EventKind.stage:
        value = e.detail.get("stage")
        return str(value) if value else None
    if e.kind == EventKind.status:
        return STATUS_STAGES.get(e.detail.get("status"))
    return None


def compute(build: Any, events: Iterable[Any], now: datetime | None = None) -> dict[str, Any]:
    now = now or utcnow()
    views = [_as_view(e) for e in events]
    finished_at = getattr(build, "finished_at", None)
    started_at = getattr(build, "started_at", None)
    end = finished_at or now

    closed, open_ = paused_intervals(views, end)
    closed_s = sum(_secs(a, b) for a, b in closed)
    open_s = _secs(*open_) if open_ else 0.0
    paused_s = max(float(getattr(build, "paused_seconds", 0) or 0), closed_s) + open_s
    total_s = _secs(started_at, end) if started_at else 0.0
    active_s = max(0.0, total_s - paused_s)
    all_paused = closed + ([open_] if open_ else [])

    stages: list[dict[str, Any]] = []
    status_stages = set(STATUS_STAGES.values())
    for e in views:
        stage = stage_of(e)
        last = stages[-1] if stages else None
        if stage is None:
            # Leaving intake/queued (e.g. status → running) ends that rail step there and then.
            if (e.kind == EventKind.status and last is not None and last["ended_at"] is None
                    and last["stage"] in status_stages):
                last["ended_at"] = e.created_at
            continue
        if last is not None and last["stage"] == stage and last["ended_at"] is None:
            continue
        if last is not None and last["ended_at"] is None:
            last["ended_at"] = e.created_at
        stages.append({"stage": stage, "started_at": e.created_at, "ended_at": None})
    if stages and finished_at is not None and stages[-1]["ended_at"] is None:
        stages[-1]["ended_at"] = finished_at
    out_stages = []
    for s in stages:
        seg_end = s["ended_at"] or now
        seconds = max(0.0, _secs(s["started_at"], seg_end) - _overlap(s["started_at"], seg_end,
                                                                     all_paused))
        out_stages.append({"stage": s["stage"], "started_at": iso(s["started_at"]),
                           "ended_at": iso(s["ended_at"]) if s["ended_at"] else None,
                           "seconds": int(seconds)})
    return {"total_s": int(total_s), "active_s": int(active_s), "paused_s": int(paused_s),
            "stages": out_stages}


def active_seconds(build: Any, events: Iterable[Any], now: datetime | None = None, *,
                   since: datetime | None = None) -> float:
    """Active (unpaused) seconds of the build — the displayed ``active_s`` when ``since`` is None.

    ``since`` (Phase 3, hint & retry: ``builds.attempt_started_at``) limits the count to the current
    attempt, for the per-attempt active-time cap (``CODE0_BUILD_MAX_HOURS``): only the window
    ``[since, finished_at or now]`` counts, minus the paused intervals inside it. The displayed
    totals (``compute``) are not affected — total time keeps counting across retries."""
    if since is None:
        return float(compute(build, events, now)["active_s"])
    now = now or utcnow()
    end = getattr(build, "finished_at", None) or now
    started_at = getattr(build, "started_at", None)
    start = max(since, started_at) if started_at is not None else since
    if end <= start:
        return 0.0
    closed, open_ = paused_intervals([_as_view(e) for e in events], end)
    paused = _overlap(start, end, closed + ([open_] if open_ else []))
    return max(0.0, _secs(start, end) - paused)


def open_pause_seconds(events: Iterable[Any], end: datetime) -> float:
    """Seconds of the currently open pause (0 if not paused) — added to paused_seconds when the
    server ends a paused build."""
    _, open_ = paused_intervals(events, end)
    return _secs(*open_) if open_ else 0.0
