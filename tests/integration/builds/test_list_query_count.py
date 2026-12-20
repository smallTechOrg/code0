"""5H (M7) — ``GET /api/builds`` reads the partial demos of all its failed / retrying rows with ONE
events query (``demos.partial.gated_commits``), not one per row: 50 failed builds → ≤ 6 SQL statements
for the whole request, and the same ``partial_demo_url``s as the per-row walk. Real app over ASGI,
real Postgres (statements counted on the engine)."""

from __future__ import annotations

import contextlib
from datetime import timedelta

from sqlalchemy import event, select

from code0 import events
from code0.db.engine import get_engine, session_scope
from code0.db.models import Build, Event, utcnow
from code0.demos import partial
from code0.demos import urls as demo_urls

N = 50


@contextlib.contextmanager
def count_statements():
    seen: list[str] = []

    def before(conn, cursor, statement, params, context, executemany):
        seen.append(statement)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", before)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", before)


def _sha(i: int, j: int) -> str:
    return f"{i:04x}{j:04x}aa"


def _seed_events(build_id: str, i: int) -> None:
    """Four shapes: a gated commit; a gate_fail after the gated commit; an ungated commit only; none."""
    shape = i % 4
    with session_scope() as s:
        if shape in (0, 1):
            events.append(s, build_id, "gate_pass", "Checks passed")
            events.append(s, build_id, "commit", f"Saved progress: step {i}",
                          {"sha": _sha(i, 1), "subject": f"step {i}"})
            if shape == 1:
                events.append(s, build_id, "gate_fail", "Checks failed")
                events.append(s, build_id, "commit", "Saved progress: broken", {"sha": _sha(i, 2)})
        elif shape == 2:
            events.append(s, build_id, "commit", "Saved progress: ungated", {"sha": _sha(i, 3)})
        events.append(s, build_id, "progress", "Working")


async def test_list_of_50_failed_builds_is_at_most_6_statements(client, sign_in, make_build):
    v = sign_in("viewer")
    now = utcnow()
    ids = []
    for i in range(N):
        b = make_build(status="failed", title=f"Build {i}", stage="phase",
                       created_at=now - timedelta(seconds=i), failure_kind="agent_blocked",
                       failure_reason="stuck", retry_count=i % 2)
        _seed_events(b.id, i)
        ids.append(b.id)

    with count_statements() as seen:
        r = await client.get("/api/builds", headers=v.cookie_header)
    assert r.status_code == 200, r.text
    rows = r.json()["builds"]
    assert [row["id"] for row in rows] == ids
    assert len(seen) <= 6, "\n".join(seen)

    # the same partial_demo_urls as the per-row pure walk
    with session_scope() as s:
        for row in rows:
            evs = list(s.execute(select(Event).where(Event.build_id == row["id"])).scalars())
            gated = partial.last_gated_commit(evs)
            expected = demo_urls.demo_url(row["id"]) if gated is not None else None
            assert row["partial_demo_url"] == expected, row["id"]
            assert partial.describe(s, s.get(Build, row["id"])) == (
                None if gated is None else {"url": expected, "sha": gated.sha,
                                            "subject": gated.subject})
    gated_shapes = sum(i % 4 in (0, 1) for i in range(N))
    assert sum(row["partial_demo_url"] is not None for row in rows) == gated_shapes


async def test_gated_commits_matches_the_single_build_query(make_build):
    builds = [make_build(status="failed", title=f"B{i}") for i in range(8)]
    for i, b in enumerate(builds):
        _seed_events(b.id, i)
    with session_scope() as s:
        batched = partial.gated_commits(s, [b.id for b in builds] + ["b_unknown0001"])
        for b in builds:
            assert batched[b.id] == partial.gated_commit(s, b.id)
        assert batched["b_unknown0001"] is None
        assert partial.gated_commits(s, []) == {}


async def test_ready_and_running_builds_add_no_events_query(client, sign_in, make_build):
    v = sign_in("viewer")
    for i in range(5):
        make_build(status="succeeded", demo_status="ready", title=f"ok {i}")
        make_build(status="running", title=f"run {i}")
    with count_statements() as seen:
        r = await client.get("/api/builds", headers=v.cookie_header)
    assert r.status_code == 200 and len(r.json()["builds"]) == 10
    assert not any("FROM events" in st for st in seen), "\n".join(seen)
