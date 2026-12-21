"""R1-S intake follow-ups routed from the 5I audit: same-user concurrent creates (no deadlock), the
round_guard fallthrough, a lease released only if it is still ours, ``submit(retry=True)`` upgrading a
pending submission, and a failing round leaving no lease."""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta

from sqlalchemy import update

from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow
from code0.claude import policy
from code0.intake import loop, service


def _lease(build_id: str):
    with session_scope() as s:
        return s.get(Build, build_id).intake_lease_until


async def test_ten_concurrent_creates_by_one_user_give_no_5xx(client, sign_in, monkeypatch):
    monkeypatch.setattr(queue, "ON_BUILD_CREATED", [])
    monkeypatch.setattr(policy, "require_login", lambda tenant, kind: None)
    e = sign_in("editor")
    headers = e.cookie_header | e.headers

    async def create(i: int):
        return await client.post("/api/builds", json={"idea": f"a booking page number {i}"},
                                 headers=headers)

    responses = await asyncio.wait_for(asyncio.gather(*(create(i) for i in range(10))), 60)
    assert [r.status_code for r in responses] == [201] * 10, [r.text for r in responses if r.status_code != 201]


def test_a_failed_claim_on_an_intake_build_is_busy_even_if_the_lease_vanishes(new_build, monkeypatch):
    bid = new_build()
    assert service.claim_round(bid)                      # another process holds the lease
    real_claim = service._claim

    def claim_then_other_releases(build_id, now=None):
        got = real_claim(build_id, now)                  # fails: held
        service.release_round(build_id)                  # …and the holder releases before our check
        return got

    monkeypatch.setattr(service, "_claim", claim_then_other_releases)
    with service.round_guard(bid) as mine:
        assert mine is False
    assert service.in_flight(bid) is False


def test_a_build_outside_intake_still_yields_true_for_the_noop(new_build):
    bid = new_build()
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == bid).values(status="cancelled"))
    with service.round_guard(bid) as mine:
        assert mine is True


def test_release_round_clears_only_the_lease_it_set(new_build):
    bid = new_build()
    now = utcnow()
    first = service._claim(bid, now)
    assert first is not None
    other = now + timedelta(seconds=999)
    with session_scope() as s:                           # ours expired; another process re-claimed
        s.execute(update(Build).where(Build.id == bid).values(intake_lease_until=other))
    service.release_round(bid, first)
    assert _lease(bid) == other                          # theirs survives
    service.release_round(bid, other)
    assert _lease(bid) is None


def test_a_round_never_clears_a_lease_another_process_took_over(new_build, monkeypatch):
    bid = new_build()
    other = utcnow() + timedelta(seconds=900)

    def round_whose_lease_is_taken(build_id, *, retry):
        with session_scope() as s:
            s.execute(update(Build).where(Build.id == build_id).values(intake_lease_until=other))
        return "noop"

    monkeypatch.setattr(service, "_run_round", round_whose_lease_is_taken)
    assert service.run_round(bid) == "noop"
    assert _lease(bid) == other


def test_submit_retry_upgrades_a_pending_submission(monkeypatch):
    calls: list[tuple[str, bool]] = []
    gate = threading.Event()
    started = threading.Barrier(loop.MAX_PARALLEL_ROUNDS + 1)

    def fake_round(build_id, retry=False):
        if build_id.startswith("blocker"):
            started.wait(10)
            gate.wait(10)
        else:
            calls.append((build_id, retry))
        return "noop"

    monkeypatch.setattr(service, "run_round", fake_round)
    try:
        for i in range(loop.MAX_PARALLEL_ROUNDS):
            loop.submit(f"blocker{i}")
        started.wait(10)                                 # every worker is busy → the next one queues
        assert loop.submit("b-1") is not None
        assert loop.submit("b-1", retry=True) is None    # already pending: upgraded, not duplicated
        gate.set()
        assert loop.wait_in_flight(10)
        assert calls == [("b-1", True)]
        assert loop.submit("b-2") is not None and loop.wait_in_flight(10)
        assert calls[-1] == ("b-2", False)
    finally:
        gate.set()
        loop.shutdown()


def test_a_round_that_raises_leaves_no_lease(new_build, monkeypatch):
    bid = new_build()
    seen: list = []

    def boom(build_id, *, retry):
        seen.append(_lease(build_id))
        raise RuntimeError("boom")

    monkeypatch.setattr(service, "_run_round", boom)
    assert service.run_round(bid) == "error"
    assert seen and seen[0] is not None                  # it did hold the lease while it ran
    assert _lease(bid) is None

