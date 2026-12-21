"""5I / M1: the intake round holds a lease, not a connection; one executor schedules every round."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import update

from code0.builds import queue
from code0.claude import policy
from code0.db.engine import get_engine, reset_engine, session_scope
from code0.db.models import Build, utcnow
from code0.intake import loop, routes, service


def _lease(build_id: str):
    with session_scope() as s:
        return s.get(Build, build_id).intake_lease_until


def test_no_connection_is_checked_out_during_the_call(new_build, scenario, fake_claude, tmp_path, h):
    d = scenario(round_1="e2e/round_1.json")
    data = json.loads((d / "round_1.json").read_text())
    data["_sleep"] = 3
    (d / "round_1.json").write_text(json.dumps(data))
    bid = new_build()
    out: list = []
    t = threading.Thread(target=lambda: out.append(service.run_round(bid)))
    t.start()
    sampled = None
    try:
        for _ in range(60):   # wait for the CLI call to be under way (the lease is taken)
            time.sleep(0.05)
            if _lease(bid) is not None:
                break
        time.sleep(0.5)
        assert _lease(bid) is not None            # the lease is what marks the round
        sampled = get_engine().pool.checkedout()  # (the check above has returned its connection)
    finally:
        t.join(30)
    assert sampled == 0
    assert out == ["questions"]
    assert _lease(bid) is None                    # cleared when the round ended
    assert len(h.cards(bid)) == 1


def test_two_concurrent_claims_one_wins(new_build):
    bid = new_build()
    results: list[bool] = []
    barrier = threading.Barrier(2)

    def go():
        barrier.wait()
        results.append(service.claim_round(bid))

    threads = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == [False, True]
    assert _lease(bid) > utcnow() + timedelta(seconds=400)


def test_an_expired_lease_is_reclaimable_and_a_live_one_is_not(new_build):
    bid = new_build()
    assert service.claim_round(bid) and not service.claim_round(bid)
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == bid)
                  .values(intake_lease_until=utcnow() - timedelta(seconds=1)))
    assert service.claim_round(bid)
    service.release_round(bid)
    assert _lease(bid) is None


def test_claim_refuses_a_build_that_is_not_in_intake(new_build):
    bid = new_build()
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == bid).values(status="cancelled"))
    assert not service.claim_round(bid)


async def test_post_builds_and_mcp_rounds_run_on_intake_threads(client, sign_in, monkeypatch):
    from code0.zer0 import tools

    names: list[str] = []

    def fake_round(build_id, retry=False):
        names.append(threading.current_thread().name)
        return "noop"

    monkeypatch.setattr(service, "run_round", fake_round)
    monkeypatch.setattr(policy, "require_login", lambda tenant, kind: None)
    routes.register_hook()
    try:
        e = sign_in("editor")
        r = await client.post("/api/builds", json={"idea": "a booking page for our meeting rooms"},
                              headers=e.cookie_header | e.headers)
        assert r.status_code == 201
        tools._run_created_hooks(r.json()["id"])
        await asyncio.to_thread(loop.wait_in_flight, 10)
    finally:
        routes.unregister_hook()
    assert names and all(n.startswith("code0-intake") for n in names)


async def test_twenty_concurrent_ideas_with_a_tiny_pool(app, client, sign_in, scenario, rounds, h,
                                                        monkeypatch):
    rounds(2, 6)
    scenario(round_1="e2e/round_1.json")
    monkeypatch.setenv("CODE0_DB_POOL_SIZE", "2")
    monkeypatch.setenv("CODE0_DB_MAX_OVERFLOW", "0")
    from code0.config import reset_settings

    reset_settings()
    reset_engine()
    assert get_engine().pool.size() == 2
    routes.register_hook()
    try:
        # one signed-in person each: concurrent creates by ONE user can deadlock on that user's row in
        # ``apply_create_options`` (FK share lock vs ``FOR UPDATE``) — reported, outside 5I's files
        people = [sign_in("editor") for _ in range(20)]

        async def one(i):
            e = people[i]
            return await client.post("/api/builds", headers=e.cookie_header | e.headers,
                                     json={"idea": f"booking page number {i} for rooms"})

        rs = await asyncio.gather(*(one(i) for i in range(20)))
        assert all(r.status_code == 201 for r in rs), [r.status_code for r in rs]
        ids = [r.json()["id"] for r in rs]
        for _ in range(600):
            await asyncio.to_thread(loop.wait_in_flight, 1)
            if all(len(h.cards(b)) == 1 for b in ids):
                break
        assert all(len(h.cards(b)) == 1 for b in ids)
    finally:
        routes.unregister_hook()
        loop.shutdown()


def test_cancel_idle_goes_through_lifecycle_transition(new_build):
    bid = new_build()
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == bid)
                  .values(updated_at=utcnow() - timedelta(days=30), created_at=utcnow() - timedelta(days=30)))
    assert service.cancel_idle() == [bid]
    with session_scope() as s:
        assert s.get(Build, bid).status == "cancelled"
