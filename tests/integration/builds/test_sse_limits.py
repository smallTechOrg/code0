"""5I / M5 + L9: per-user and per-process stream caps, the stream lifetime and the session re-check."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete

from code0.auth import sessions
from code0.builds import routes
from code0.db.engine import session_scope
from code0.db.models import WebSession


@pytest.fixture(autouse=True)
def _clean_registry(monkeypatch):
    monkeypatch.setattr(routes, "_streams", [])
    monkeypatch.setattr(routes, "SSE_POLL_S", 0.02)


def _user(signed):
    with session_scope() as s:
        return sessions.load_session(s, signed.cookie)


async def _drain(gen, limit=2000):
    n = 0
    async for _ in gen:
        n += 1
        if n > limit:
            raise AssertionError("stream did not end")
    return n


async def test_a_fifth_stream_of_one_user_closes_the_first(sign_in, make_build):
    b = make_build(status="running")
    u = _user(sign_in("viewer"))
    handles = [routes.register_stream(u) for _ in range(5)]
    assert handles[0].closed and not any(h.closed for h in handles[1:])
    assert routes.open_stream_count() == 4
    gen = routes.event_stream(b.id, 0, handle=handles[0], user=u)
    assert await asyncio.wait_for(_drain(gen), 5) == 1   # ": connected", then it ends
    other = _user(sign_in("viewer"))
    routes.register_stream(other)    # another user is not displaced
    assert routes.open_stream_count() == 5 and not any(h.closed for h in handles[1:])


async def test_the_151st_stream_is_503_with_retry_after(client, sign_in, make_build, monkeypatch):
    b = make_build(status="running")
    v = sign_in("viewer")
    monkeypatch.setattr(routes, "_streams", [routes.StreamHandle(f"u{i}") for i in range(150)])
    r = await client.get(f"/api/builds/{b.id}/events", headers=v.cookie_header)
    assert r.status_code == 503 and r.headers["retry-after"] == "30"
    assert r.json()["error"]["code"] == "unavailable"
    assert routes.open_stream_count() == 150


async def test_a_stream_ends_at_its_lifetime_and_unregisters(sign_in, make_build, monkeypatch):
    monkeypatch.setattr(routes, "SSE_MAX_LIFETIME_S", 0.3)
    b = make_build(status="running")
    u = _user(sign_in("viewer"))
    h = routes.register_stream(u)
    await asyncio.wait_for(_drain(routes.event_stream(b.id, 0, handle=h, user=u)), 5)
    assert routes.open_stream_count() == 0


async def test_deleting_the_session_ends_the_stream_within_the_recheck(sign_in, make_build, monkeypatch):
    monkeypatch.setattr(routes, "SSE_RECHECK_S", 0.2)
    b = make_build(status="running")
    s_in = sign_in("viewer")
    u = _user(s_in)
    h = routes.register_stream(u)
    task = asyncio.create_task(_drain(routes.event_stream(b.id, 0, handle=h, user=u)))
    await asyncio.sleep(0.4)
    assert not task.done()      # still authorized
    with session_scope() as s:
        s.execute(delete(WebSession).where(WebSession.id_hash == u.session_hash))
    await asyncio.wait_for(task, 5)
    assert routes.open_stream_count() == 0


async def test_a_build_that_left_the_tenant_ends_the_stream(sign_in, make_build, monkeypatch):
    from code0.db.models import Build
    from sqlalchemy import update

    monkeypatch.setattr(routes, "SSE_RECHECK_S", 0.1)
    b = make_build(status="running")
    u = _user(sign_in("viewer"))
    task = asyncio.create_task(_drain(routes.event_stream(b.id, 0, user=u)))
    await asyncio.sleep(0.3)
    assert not task.done()
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == b.id).values(tenant="elsewhere"))
    await asyncio.wait_for(task, 5)
