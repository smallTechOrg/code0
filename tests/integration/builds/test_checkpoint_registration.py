"""Phase 5 slice 5G (H5/H2): ``POST /internal/builds/{id}/checkpoint {head}`` (spec/api.md) — the worker's
uploader stored ``builds/<id>/repo.bundle`` → 204 and ``bundle_kind = 'repo'``; bridge-token rules as the
other worker writes (another build's token → 401, retired token → 409, a build not holding its slot →
409); a malformed ``head`` → 422. The last test runs the real worker (a subprocess with no database,
over the internal API): a build that fails after its commits still has ``bundle_kind = 'repo'``, set by
the uploader's registration (``succeeded`` sets it anyway; ``failed`` does not)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy import update

from code0.builds import queue, worker_ops
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow

pytestmark = pytest.mark.usefixtures("_quiet_dispatch")

HEAD = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def _quiet_dispatch(app):
    class Runner:
        def start(self, build_id, env):
            return "local:999999"

        def is_alive(self, ref):
            return False

        def stop(self, ref):
            pass

    app.state.dispatcher = queue.Dispatcher(Runner())


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


@pytest.fixture
def claimed(client, make_build):
    """``await claimed(**fields)`` → (build, bridge token) for a running build whose worker claimed it."""
    async def _make(**fields):
        now = utcnow()
        defaults = dict(status="running", title="T", brief="B", phase1_path="p", started_at=now,
                        queued_at=now, heartbeat_at=now)
        defaults.update(fields)
        b = make_build(**defaults)
        with session_scope() as s:
            code = worker_ops.issue_claim(s.get(Build, b.id))
        r = await client.post(f"/internal/builds/{b.id}/claim", json={"execution": "local:4242"},
                              headers={"Authorization": f"Bearer {code}"})
        assert r.status_code == 200, r.text
        return b, r.json()["token"]
    return _make


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def test_checkpoint_sets_bundle_kind_repo(client, claimed):
    b, token = await claimed()
    assert load(b.id).bundle_kind is None
    r = await client.post(f"/internal/builds/{b.id}/checkpoint", json={"head": HEAD}, headers=bearer(token))
    assert r.status_code == 204 and r.content == b""
    assert load(b.id).bundle_kind == "repo"
    # idempotent: every later bundle upload registers again
    r = await client.post(f"/internal/builds/{b.id}/checkpoint", json={"head": "abcd"},
                          headers=bearer(token))
    assert r.status_code == 204 and load(b.id).bundle_kind == "repo"


async def test_a_revision_on_its_base_bundle_becomes_repo(client, claimed):
    b, token = await claimed(bundle_kind="base")
    r = await client.post(f"/internal/builds/{b.id}/checkpoint", json={"head": HEAD}, headers=bearer(token))
    assert r.status_code == 204 and load(b.id).bundle_kind == "repo"


async def test_another_builds_token_is_refused_401(client, claimed):
    b, _ = await claimed()
    other, other_token = await claimed()
    r = await client.post(f"/internal/builds/{b.id}/checkpoint", json={"head": HEAD},
                          headers=bearer(other_token))
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"
    assert load(b.id).bundle_kind is None and load(other.id).bundle_kind is None
    for headers in ({}, bearer("not-a-token"), {"Authorization": "Basic abc"}):
        r = await client.post(f"/internal/builds/{b.id}/checkpoint", json={"head": HEAD}, headers=headers)
        assert r.status_code == 401
    assert load(b.id).bundle_kind is None


@pytest.mark.parametrize("body", [{}, {"head": None}, {"head": 123}, {"head": "abc"}, {"head": "x" * 40},
                                  {"head": "a" * 65}, {"head": "0123 4567"}, ["head"], None])
async def test_a_malformed_head_is_422(client, claimed, body):
    b, token = await claimed()
    r = await client.post(f"/internal/builds/{b.id}/checkpoint", json=body, headers=bearer(token))
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation"
    assert load(b.id).bundle_kind is None


async def test_after_the_build_ended_its_retired_token_gets_409(client, claimed):
    b, token = await claimed()
    r = await client.post(f"/internal/builds/{b.id}/transition", headers=bearer(token),
                          json={"to": "failed", "failure_kind": "crashed", "reason": "boom"})
    assert r.status_code == 200 and r.json()["applied"] is True
    r = await client.post(f"/internal/builds/{b.id}/checkpoint", json={"head": HEAD}, headers=bearer(token))
    assert r.status_code == 409
    assert load(b.id).bundle_kind is None


async def test_a_build_not_holding_its_slot_gets_409(client, claimed):
    """A lingering execution of a build re-queued for resume (token kept here on purpose) can't write."""
    b, token = await claimed()
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == b.id).values(status="queued"))
    r = await client.post(f"/internal/builds/{b.id}/checkpoint", json={"head": HEAD}, headers=bearer(token))
    assert r.status_code == 409
    assert load(b.id).bundle_kind is None


async def test_a_paused_build_can_register_before_it_parks(client, claimed):
    b, token = await claimed()
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == b.id).values(status="paused"))
    r = await client.post(f"/internal/builds/{b.id}/checkpoint", json={"head": HEAD}, headers=bearer(token))
    assert r.status_code == 204 and load(b.id).bundle_kind == "repo"


# ---- the real worker registers its uploads ----------------------------------------------------------------


def _harness():
    import importlib.util

    name = "code0_tests_worker_harness"
    if name not in sys.modules:
        path = Path(__file__).resolve().parents[2] / "fixtures" / "worker_harness.py"
        spec = importlib.util.spec_from_file_location(name, path)
        sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[name])
    return sys.modules[name]


def test_the_worker_registers_its_bundle_uploads(fake_claude, make_build, monkeypatch, tmp_path, capfd):
    import json

    streams = Path(__file__).resolve().parents[2] / "fixtures" / "streams"
    harness = _harness()
    service = harness.start_live_service(monkeypatch)
    try:
        fake_claude.use(streams / "build_partial_fail.jsonl")      # 2 commits, then CODE0_BLOCKED
        now = utcnow()
        b = make_build(idea="a grocery list", status="running", title="Groceries", brief="A list.",
                       phase1_path="add an item", started_at=now, queued_at=now, heartbeat_at=now)
        status = harness.WorkerHarness(service.url, tmp_path / "wh").run(b.id)
    finally:
        service.stop()
    assert status == "failed"
    row = load(b.id)
    assert (row.status, row.failure_kind) == ("failed", "agent_blocked")
    assert row.bundle_kind == "repo"                     # only the registration sets it on a failure
    service_log = [json.loads(line) for line in capfd.readouterr().out.splitlines()
                   if line.startswith("{")]
    events = [rec["event"] for rec in service_log if rec.get("build_id") == b.id
              and rec.get("event") in ("checkpoint_registered", "worker_done")]
    assert events[0] == "checkpoint_registered" and events[-1] == "worker_done"
