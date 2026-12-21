"""R2-C — the timeline stream across tenants: 404 before the stream opens, and the 60-s re-check
(``_still_authorized``) ends a stream whose build changed tenant."""

from __future__ import annotations

import asyncio
import time

from sqlalchemy import update

from code0.builds import routes
from code0.db.engine import session_scope
from code0.db.models import Build

from .conftest import UNKNOWN_ID, assert_unknown_404


async def test_events_of_another_tenants_build_is_404_before_any_byte(client, world):
    unknown = await client.get(f"/api/builds/{UNKNOWN_ID}/events", headers=world.B.viewer.h)
    assert unknown.status_code == 404
    for build in world.A.builds:
        for since in ("", "?since=0"):
            r = await client.get(f"/api/builds/{build.id}/events{since}", headers=world.B.viewer.h)
            assert_unknown_404(r, unknown)
            assert r.headers["content-type"].startswith("application/json")   # never an event stream
    assert routes.open_stream_count() == 0                  # no stream was ever registered


async def test_a_stream_ends_at_the_recheck_once_its_build_changed_tenant(client, world, monkeypatch):
    monkeypatch.setattr(routes, "SSE_RECHECK_S", 0.1)
    monkeypatch.setattr(routes, "SSE_POLL_S", 0.1)
    build_id = world.B.running.id
    started = time.monotonic()
    task = asyncio.create_task(client.get(f"/api/builds/{build_id}/events", headers=world.B.viewer.h))
    await asyncio.sleep(0.8)
    assert not task.done()                                  # B's own stream stays open (limit: 10 min)
    with session_scope() as s:                              # simulated re-tenanting
        s.execute(update(Build).where(Build.id == build_id).values(tenant="smalltech"))
    resp = await asyncio.wait_for(task, timeout=15)
    assert resp.status_code == 200 and time.monotonic() - started < 15
    assert routes.open_stream_count() == 0
