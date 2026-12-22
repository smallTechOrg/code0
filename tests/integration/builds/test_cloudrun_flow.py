"""Slice 2B: the finished → dispatch-next endpoint, and the dispatcher driving CloudRunJobRunner
(Jobs API faked; the "execution" is the stub worker as a local process) end-to-end on a live server.
Phase 4 (4B): the execution gets a one-time claim, redeems it over the internal API (the stub worker has
no database access) and the overrides carry nothing secret."""

from __future__ import annotations

import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from code0.builds import internal_routes, queue
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow

TOKEN = "tok-" + "f" * 40
EXEC = "projects/proj-x/locations/us-central1/jobs/code0-worker/executions/"


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


class RecordingRunner:
    def __init__(self):
        self.started: list[tuple[str, dict]] = []

    def start(self, build_id, env):
        self.started.append((build_id, env))
        return f"cloudrun:{EXEC}e-{len(self.started)}"

    def is_alive(self, ref):
        return True

    def stop(self, ref):
        pass


@pytest.fixture
def recording(app):
    runner = RecordingRunner()
    app.state.dispatcher = queue.Dispatcher(runner)
    return runner


def finished_build(make_build, token=TOKEN, ago_s: float = 1.0, **fields):
    return make_build(status="succeeded", finished_at=utcnow() - timedelta(seconds=ago_s),
                      bridge_token_hash=queue.RETIRED_PREFIX + queue.hash_token(token), **fields)


# ---- endpoint: auth -----------------------------------------------------------------------------


async def test_finished_auth_rejects_bad_tokens(client, make_build, recording):
    done = finished_build(make_build)
    old = finished_build(make_build, ago_s=internal_routes.FINISHED_WINDOW_S + 60)
    for build_id, headers in [
        (done.id, {}),
        (done.id, {"Authorization": "Bearer wrong-token"}),
        (done.id, {"Authorization": f"Basic {TOKEN}"}),
        (done.id, {"Authorization": f"Bearer {queue.RETIRED_PREFIX}{queue.hash_token(TOKEN)}"}),
        ("b_doesnotexi", {"Authorization": f"Bearer {TOKEN}"}),
        (old.id, {"Authorization": f"Bearer {TOKEN}"}),           # retired token past the window
    ]:
        r = await client.post(f"/internal/builds/{build_id}/finished", headers=headers)
        assert r.status_code == 401, (build_id, headers)
        assert r.json()["error"]["code"] == "unauthenticated"
    assert recording.started == []


async def test_retired_token_no_longer_works_for_the_ask_bridge(client, make_build):
    done = finished_build(make_build)
    r = await client.get(f"/internal/builds/{done.id}/questions/00000000-0000-0000-0000-000000000000",
                         headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 401


def test_server_side_finish_retires_the_token(make_build):
    b = make_build(status="running", bridge_token_hash=queue.hash_token(TOKEN), started_at=utcnow())
    with session_scope() as s:
        queue.finish(s, queue.lock_build(s, b.id), "failed", failure_kind="internal", reason="x")
    assert load(b.id).bridge_token_hash == queue.RETIRED_PREFIX + queue.hash_token(TOKEN)


# ---- endpoint: behaviour ------------------------------------------------------------------------


async def test_finished_starts_next_queued_build(client, make_build, queued_build, recording):
    done = finished_build(make_build)
    nxt, later = queued_build(), queued_build()
    r = await client.post(f"/internal/builds/{done.id}/finished",
                          headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and r.json() == {"started": 1}
    row = load(nxt.id)
    assert row.status == "running" and row.runner_ref == f"cloudrun:{EXEC}e-1"
    assert [bid for bid, _ in recording.started] == [nxt.id]
    assert load(later.id).status == "queued"   # still one build at a time per tenant
    # a repeat nudge (e.g. a retried request) is harmless: the slot is now held
    r = await client.post(f"/internal/builds/{done.id}/finished",
                          headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and r.json() == {"started": 0}


async def test_finished_with_live_token_and_nothing_queued(client, make_build, recording):
    b = make_build(status="running", bridge_token_hash=queue.hash_token(TOKEN), started_at=utcnow())
    r = await client.post(f"/internal/builds/{b.id}/finished",
                          headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and r.json() == {"started": 0}
    assert load(b.id).status == "running"   # the nudge never ends a build


# ---- dispatcher recovery / watchdog with cloudrun refs ------------------------------------------


def test_recover_and_watchdog_use_execution_state(make_build):
    from code0.builds.runner_cloudrun import CloudRunJobRunner

    alive = {f"{EXEC}live": None, f"{EXEC}gone": utcnow()}

    class Executions:
        def get_execution(self, *, name, retry=None, timeout=None):
            if name not in alive:
                from google.api_core import exceptions
                raise exceptions.NotFound("deleted")
            return SimpleNamespace(name=name, completion_time=alive[name])

    runner = CloudRunJobRunner(executions_client=Executions(), alive_ttl_s=0)
    now = utcnow()
    live = make_build(status="running", runner_ref=f"cloudrun:{EXEC}live", started_at=now,
                      heartbeat_at=now)
    gone = make_build(status="running", runner_ref=f"cloudrun:{EXEC}gone", started_at=now,
                      heartbeat_at=now)
    deleted = make_build(status="waiting", runner_ref=f"cloudrun:{EXEC}deleted", started_at=now,
                         heartbeat_at=now)
    d = queue.Dispatcher(runner)
    assert sorted(d.recover()) == sorted([gone.id, deleted.id])
    assert load(live.id).status == "running"
    assert load(gone.id).failure_kind == "interrupted"
    alive[f"{EXEC}live"] = utcnow()   # the execution ends without the worker recording an outcome
    d.watchdog()
    row = load(live.id)
    assert row.status == "failed" and row.failure_kind == "interrupted"


# ---- live server + CloudRunJobRunner (fake Jobs API) + stub worker ------------------------------


def test_cloud_builds_chain_via_finished_nudge(start_server, fake_cloudrun, stub_worker,
                                               queued_build, monkeypatch, h):
    monkeypatch.setenv("STUB_WORKER_NOTIFY", "1")
    first, second = queued_build(), queued_build()
    start_server()
    monkeypatch.setattr(queue, "DISPATCH_INTERVAL_S", 60.0)  # after the first tick only the nudge dispatches
    h.wait_for(lambda: load(first.id).status == "running", timeout=10)
    rec = h.wait_for(lambda: stub_worker.record(first.id).get("token_sha256")
                     and stub_worker.record(first.id), timeout=10)
    req = fake_cloudrun.requests[0]
    [co] = req.overrides.container_overrides
    assert list(co.args) == ["worker", "run", first.id]
    env = {e.name: e.value for e in co.env}
    # B3 (4B): only the one-time claim + the service URL + CODE0_STORAGE=service — nothing secret
    assert set(env) == {"CODE0_BUILD_CLAIM", "CODE0_STORAGE", "CODE0_INTERNAL_URL"}
    assert env["CODE0_STORAGE"] == "service" and len(env["CODE0_BUILD_CLAIM"]) >= 40
    # Phase 5 (H3): pauses checkpoint and exit, so the timeout is the active cap + 30 min
    assert req.overrides.task_count == 1 and req.overrides.timeout.total_seconds() == 23400
    assert rec["env_claim"] is True and rec["claimed"] is True
    row = load(first.id)
    assert row.runner_ref == f"cloudrun:{EXEC}code0-worker-00001"
    assert row.bridge_token_hash == rec["token_sha256"]   # the token minted at the claim is the live one
    assert row.claim_hash is None and row.claim_expires_at is None       # the claim is spent
    from code0.builds import worker_ops

    assert worker_ops.hash_claim(env["CODE0_BUILD_CLAIM"]) != row.bridge_token_hash
    time.sleep(0.5)
    assert load(second.id).status == "queued"
    stub_worker.release(first.id)
    h.wait_for(lambda: load(first.id).status == "succeeded", timeout=10)
    released = time.monotonic()
    h.wait_for(lambda: load(second.id).status == "running", timeout=10)
    assert time.monotonic() - released < 10               # well inside the 60 s tick: the nudge did it
    assert h.wait_for(lambda: stub_worker.record(first.id).get("notified"), timeout=15) is True
    assert load(second.id).runner_ref == f"cloudrun:{EXEC}code0-worker-00002"
    stub_worker.release(second.id)
    h.wait_for(lambda: load(second.id).status == "succeeded", timeout=10)
    assert h.wait_for(lambda: stub_worker.record(second.id).get("notified"), timeout=15) is True
    assert len(fake_cloudrun.requests) == 2


def test_cloud_execution_crash_and_cancel(start_server, fake_cloudrun, stub_worker, queued_build,
                                          sign_in, h):
    live = start_server()
    stub_worker.mode("crash")
    crashed = queued_build()
    h.wait_for(lambda: load(crashed.id).status == "failed", timeout=15)
    assert load(crashed.id).failure_kind == "interrupted"   # execution completed, no outcome → watchdog
    stub_worker.mode("ignore_term")
    stuck = queued_build()
    h.wait_for(lambda: stub_worker.record(stuck.id).get("pid"), timeout=10)
    e = sign_in("editor")
    with h.http(live, e) as c:
        assert c.post(f"/api/builds/{stuck.id}/cancel").status_code == 202
    h.wait_for(lambda: load(stuck.id).status == "cancelled", timeout=15)
    ref = load(stuck.id).runner_ref
    assert ref.removeprefix("cloudrun:") in fake_cloudrun.cancelled   # executions.cancel was used
    h.wait_for(lambda: not h.pid_alive(stub_worker.record(stuck.id)["pid"]), timeout=10)


def test_claim_only_for_slot_holding_builds(make_build):
    from code0.builds import worker_ops

    b = make_build(status="running", bridge_token_hash=queue.hash_token(TOKEN), started_at=utcnow())
    with session_scope() as s:
        code = worker_ops.issue_claim(s.get(Build, b.id))
    with session_scope() as s:
        tok = worker_ops.claim(s, b.id, code, "cloudrun:e-1")["token"]
    assert len(tok) >= 40 and tok != TOKEN
    assert load(b.id).bridge_token_hash == queue.hash_token(tok)
    done = finished_build(make_build)
    with session_scope() as s:
        code = worker_ops.issue_claim(s.get(Build, done.id))
    with pytest.raises(worker_ops.ClaimRefused), session_scope() as s:
        worker_ops.claim(s, done.id, code, "cloudrun:e-1")
    assert load(done.id).bridge_token_hash == queue.RETIRED_PREFIX + queue.hash_token(TOKEN)
    with pytest.raises(worker_ops.ClaimRefused), session_scope() as s:
        worker_ops.claim(s, "b_doesnotexi", code, "cloudrun:e-1")
