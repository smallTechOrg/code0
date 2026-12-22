"""Slice 4B (B3 structural fix) — the worker's whole interface (spec/api.md → "Phase 4 — the worker's
whole interface"): one-time claim, per-build token scoping, idempotent events, transitions retiring the
token, storage grants confined to ``builds/<id>/``, local blob URLs (signed, short-lived, uncapped)."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select, update

from code0.builds import queue, worker_ops
from code0.db.engine import session_scope
from code0.db.models import Build, ClaudePoolStatus, utcnow
from code0.storage import get_storage

pytestmark = pytest.mark.usefixtures("_quiet_dispatch")


@pytest.fixture
def _quiet_dispatch(app):
    """``/finished`` dispatches; give it a runner that never starts anything."""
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
def slot_build(make_build):
    """``slot_build(**fields)`` → (build, claim code) for a build holding its slot."""
    def _make(**fields):
        now = utcnow()
        defaults = dict(status="running", title="T", brief="B", phase1_path="p", started_at=now,
                        queued_at=now, heartbeat_at=now)
        defaults.update(fields)
        b = make_build(**defaults)
        with session_scope() as s:
            code = worker_ops.issue_claim(s.get(Build, b.id))
        return b, code
    return _make


async def claim(client, build_id, code, execution="local:4242"):
    return await client.post(f"/internal/builds/{build_id}/claim", json={"execution": execution},
                             headers={"Authorization": f"Bearer {code}"})


@pytest.fixture
def claimed(client, slot_build):
    """``await claimed(**fields)`` → (build, bridge token, claim response json)."""
    async def _make(**fields):
        b, code = slot_build(**fields)
        r = await claim(client, b.id, code)
        assert r.status_code == 200, r.text
        return b, r.json()["token"], r.json()
    return _make


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


# ---- claim ---------------------------------------------------------------------------------------------


async def test_claim_is_single_use_and_returns_the_build_env_and_config(client, slot_build, monkeypatch,
                                                                        caplog):
    from code0.config import reset_settings

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sentinel-owner-oauth-token")
    monkeypatch.setenv("CODE0_ANSWER_TIMEOUT_MIN", "12")
    reset_settings()
    caplog.set_level(logging.INFO)
    b, code = slot_build(assumptions=["one list"], answer_timeout_min=5)
    row = load(b.id)
    assert row.claim_hash == worker_ops.hash_claim(code) and code not in row.claim_hash
    assert timedelta(minutes=14) < row.claim_expires_at - utcnow() <= timedelta(minutes=15)

    r = await claim(client, b.id, code)
    assert r.status_code == 200, r.text
    body = r.json()
    token = body["token"]
    assert len(token) >= 40
    assert body["claude_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": "sentinel-owner-oauth-token"}
    wb = body["build"]
    assert (wb["id"], wb["tenant"], wb["title"], wb["brief"], wb["assumptions"], wb["retry"],
            wb["revision"], wb["parent_build_id"], wb["lineage_requests"]) == \
        (b.id, "smalltech", "T", "B", ["one list"], None, 1, None, [])
    assert body["config"]["answer_timeout_min"] == 5          # the build's own timeout wins
    assert set(body["config"]) == {"answer_timeout_min", "build_model", "build_effort", "harness_mode",
                                   "build_max_hours", "internal_url"}
    assert (body["config"]["build_model"], body["config"]["build_effort"]) == ("claude-sonnet-5-5", "low")
    row = load(b.id)
    assert row.bridge_token_hash == queue.hash_token(token)
    assert row.claim_hash is None and row.claim_expires_at is None

    again = await claim(client, b.id, code, execution="local:4242")   # a replay (e.g. from /proc)
    assert again.status_code == 403 and again.json()["error"]["code"] == "forbidden"
    assert load(b.id).bridge_token_hash == queue.hash_token(token)    # the live token is untouched
    logs = caplog.text
    for secret in (code, token, "sentinel-owner-oauth-token"):
        assert secret not in logs


async def test_claim_without_owner_token_returns_an_empty_claude_env(client, slot_build, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    reset_settings()
    b, code = slot_build()
    assert (await claim(client, b.id, code)).json()["claude_env"] == {}


async def test_claim_expires_after_15_minutes(client, slot_build):
    b, code = slot_build()
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == b.id)
                  .values(claim_expires_at=utcnow() - timedelta(seconds=1)))
    r = await claim(client, b.id, code)
    assert r.status_code == 403
    assert load(b.id).bridge_token_hash is None


@pytest.mark.parametrize("status", ["queued", "succeeded", "failed", "cancelled", "intake"])
async def test_claim_refused_for_a_build_not_holding_its_slot(client, slot_build, status):
    b, code = slot_build(status=status)
    assert (await claim(client, b.id, code)).status_code == 403
    assert load(b.id).bridge_token_hash is None


@pytest.mark.parametrize("ref, execution, ok", [
    ("cloudrun:projects/p/locations/r/jobs/j/executions/e-2", "cloudrun:e-1", False),
    ("cloudrun:projects/p/locations/r/jobs/j/executions/e-2", "cloudrun:e-2", True),
    ("local:111", "local:222", False),
    (None, "local:222", True),
])
async def test_claim_refused_for_a_non_matching_execution(client, slot_build, ref, execution, ok):
    b, code = slot_build(runner_ref=ref)
    r = await claim(client, b.id, code, execution=execution)
    assert (r.status_code == 200) is ok, r.text


@pytest.mark.parametrize("headers, body", [
    ({}, {"execution": "local:1"}),
    ({"Authorization": "Bearer wrong"}, {"execution": "local:1"}),
    ({"Authorization": "Basic x"}, {"execution": "local:1"}),
    (None, {"execution": "not an execution"}),
    (None, {}),
])
async def test_claim_refused_for_bad_codes_and_executions(client, slot_build, headers, body):
    b, code = slot_build()
    h = {"Authorization": f"Bearer {code}"} if headers is None else headers
    r = await client.post(f"/internal/builds/{b.id}/claim", json=body, headers=h)
    assert r.status_code == 403
    assert load(b.id).claim_hash is not None if headers is not None else True


async def test_claim_hands_over_the_retry_and_clears_retry_pending(client, slot_build):
    hints = [{"hint": "use mango", "failure_kind": "agent_blocked", "failure_reason": "stuck"}]
    b, code = slot_build(retry_pending=True, retry_count=1, hints=hints)
    body = (await claim(client, b.id, code)).json()
    assert body["build"]["retry"] == {"attempt": 1, "hint": "use mango",
                                      "failure_kind": "agent_blocked", "failure_reason": "stuck"}
    assert load(b.id).retry_pending is False


async def test_dispatch_issues_a_claim_and_passes_nothing_secret(make_build, monkeypatch):
    seen = {}

    class Runner:
        def start(self, build_id, env):
            seen.update(env)
            return "local:777"

        def is_alive(self, ref):
            return True

        def stop(self, ref):
            pass

    b = make_build(title="T", brief="B")
    with session_scope() as s:
        queue.enqueue(s, b.id)
    assert queue.Dispatcher(Runner()).dispatch() == [b.id]
    assert set(seen) == {"CODE0_BUILD_CLAIM", "CODE0_STORAGE", "CODE0_INTERNAL_URL"}
    assert seen["CODE0_STORAGE"] == "service"
    row = load(b.id)
    assert row.claim_hash == worker_ops.hash_claim(seen["CODE0_BUILD_CLAIM"])
    assert row.bridge_token_hash is None            # minted only at the claim


async def test_concurrent_claim_redemptions_exactly_one_succeeds(slot_build):
    """Two (or more) executions racing to redeem the same one-time claim: exactly one gets a token."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from code0.errors import AppError
    from code0.builds import internal_routes

    b, code = slot_build()
    n = 6
    barrier = threading.Barrier(n)

    def redeem(i):
        barrier.wait()
        try:
            return internal_routes._claim(b.id, code, {"execution": "local:4242"})["token"]
        except AppError as e:
            return e

    with ThreadPoolExecutor(n) as pool:
        results = list(pool.map(redeem, range(n)))
    tokens = [r for r in results if isinstance(r, str)]
    refused = [r for r in results if isinstance(r, AppError)]
    assert len(tokens) == 1 and len(refused) == n - 1, results
    assert all(e.code == "forbidden" for e in refused)
    row = load(b.id)
    assert row.bridge_token_hash == queue.hash_token(tokens[0]) and row.claim_hash is None


# ---- per-build token scoping ---------------------------------------------------------------------------

WORKER_CALLS = [
    ("POST", "heartbeat", None),
    ("GET", "state", None),
    ("POST", "events", {"events": []}),
    ("GET", "events?since=0", None),
    ("POST", "session", {"claude_session_id": "s-1"}),
    ("POST", "claude-status", {"state": "near_limit", "resets_at": None, "message": "", "shape": 1}),
    ("POST", "transition", {"to": "cancelled"}),
    ("POST", "storage/grants", {"ops": [{"method": "GET", "key": "builds/B/state.json"}]}),
    ("POST", "questions", {"context": "c", "questions": []}),
    ("GET", "questions/00000000-0000-0000-0000-000000000000", None),
    ("POST", "questions/00000000-0000-0000-0000-000000000000/assume", None),
    ("POST", "finished", None),
]


async def test_build_a_token_is_refused_on_every_build_b_endpoint(client, claimed):
    a, token_a, _ = await claimed()
    b, token_b, _ = await claimed(tenant="other")
    for method, tail, body in WORKER_CALLS:
        if body and "ops" in body:
            body = {"ops": [{"method": "GET", "key": f"builds/{b.id}/state.json"}]}
        r = await client.request(method, f"/internal/builds/{b.id}/{tail}", json=body,
                                 headers=bearer(token_a))
        assert r.status_code == 401, (tail, r.status_code, r.text)
        assert r.json()["error"]["code"] == "unauthenticated"
    # nothing about B changed; B's own token still works
    assert (await client.post(f"/internal/builds/{b.id}/heartbeat", headers=bearer(token_b))).status_code == 200
    row = load(b.id)
    assert (row.status, row.claude_session_id, row.last_seq) == ("running", None, 0)


async def test_missing_token_and_claim_code_as_bearer_are_refused(client, slot_build):
    b, code = slot_build()
    for headers in ({}, bearer(code), bearer("")):
        r = await client.post(f"/internal/builds/{b.id}/heartbeat", headers=headers)
        assert r.status_code == 401


# ---- heartbeat / state / events ------------------------------------------------------------------------


async def test_heartbeat_reports_cancel_and_stores_heartbeat_at_at_most_every_30s(client, claimed):
    b, token, _ = await claimed(heartbeat_at=utcnow() - timedelta(minutes=2))
    with session_scope() as s:   # the claim refreshed it; make it old again
        s.execute(update(Build).where(Build.id == b.id)
                  .values(heartbeat_at=utcnow() - timedelta(minutes=2)))
    r = await client.post(f"/internal/builds/{b.id}/heartbeat", headers=bearer(token))
    assert r.json() == {"status": "running", "cancel_requested": False}
    first = load(b.id).heartbeat_at
    assert utcnow() - first < timedelta(seconds=5)
    await client.post(f"/internal/builds/{b.id}/heartbeat", headers=bearer(token))
    assert load(b.id).heartbeat_at == first                     # < 30 s later: not rewritten
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == b.id).values(cancel_requested=True))
    r = await client.post(f"/internal/builds/{b.id}/heartbeat", headers=bearer(token))
    assert r.json() == {"status": "running", "cancel_requested": True}


async def test_events_with_a_repeated_idem_are_appended_once(client, claimed):
    b, token, _ = await claimed()
    batch = {"events": [{"idem": "local:1:1", "kind": "stage", "title": "Build started",
                         "detail": {"stage": "build_started"}},
                        {"idem": "local:1:2", "kind": "commit", "title": "Committed: x",
                         "detail": {"sha": "abc1234"}}],
             "stage": "build_started"}
    r1 = await client.post(f"/internal/builds/{b.id}/events", json=batch, headers=bearer(token))
    r2 = await client.post(f"/internal/builds/{b.id}/events", json=batch, headers=bearer(token))  # retry
    assert r1.json() == {"last_seq": 2} and r2.json() == {"last_seq": 2}
    more = {"events": [batch["events"][1], {"idem": "local:1:3", "kind": "note", "title": "n",
                                            "detail": {}}]}
    assert (await client.post(f"/internal/builds/{b.id}/events", json=more,
                              headers=bearer(token))).json() == {"last_seq": 3}
    got = (await client.get(f"/internal/builds/{b.id}/events?since=0", headers=bearer(token))).json()
    assert [(e["seq"], e["kind"], e["title"]) for e in got["events"]] == [
        (1, "stage", "Build started"), (2, "commit", "Committed: x"), (3, "note", "n")]
    assert load(b.id).stage == "build_started"
    state = (await client.get(f"/internal/builds/{b.id}/state", headers=bearer(token))).json()
    assert state == {"status": "running", "last_seq": 3, "stage": "build_started",
                     "resume_attempts": 0, "claude_session_id": None}


@pytest.mark.parametrize("kind", ["status", "needs_you", "answered", "assumed", "demo_ready", "done",
                                  "failed", "cancelled", "retry", "paused", "brief_ready", "bogus"])
async def test_server_only_event_kinds_are_refused(client, claimed, kind):
    b, token, _ = await claimed()
    r = await client.post(f"/internal/builds/{b.id}/events", headers=bearer(token),
                          json={"events": [{"idem": "x:1", "kind": kind, "title": "t", "detail": {}}]})
    assert r.status_code == 422
    assert load(b.id).last_seq == 0


async def test_session_and_claude_status_apply_to_the_builds_own_pool(client, claimed):
    from code0.claude import limits

    b, token, _ = await claimed(tenant="acme")
    assert (await client.post(f"/internal/builds/{b.id}/session", json={"claude_session_id": "s-9"},
                              headers=bearer(token))).status_code == 204
    assert load(b.id).claude_session_id == "s-9"
    bad = await client.post(f"/internal/builds/{b.id}/session", json={"claude_session_id": "../x y"},
                            headers=bearer(token))
    assert bad.status_code == 422
    resets = (utcnow() + timedelta(hours=2)).isoformat()
    r = await client.post(f"/internal/builds/{b.id}/claude-status", headers=bearer(token),
                          json={"state": "near_limit", "resets_at": resets, "message": "m", "shape": 1,
                                "tenant": "smalltech"})
    assert r.status_code == 200
    with session_scope() as s:
        # acme has no login of its own: its build runs on (and reports to) the shared owner pool
        assert limits.read_pool_status(s, "owner")["state"] == "near_limit"
        # a worker can't name a pool: no tenant:acme row exists and only the owner row was written
        assert s.get(ClaudePoolStatus, "tenant:acme") is None
        assert [r.pool for r in s.execute(select(ClaudePoolStatus)).scalars()] == ["owner"]


# ---- transitions ---------------------------------------------------------------------------------------


async def test_pause_resume_and_the_24h_budget(client, claimed):
    b, token, _ = await claimed(paused_seconds=100)
    resets = utcnow() + timedelta(minutes=30)
    r = await client.post(f"/internal/builds/{b.id}/transition", headers=bearer(token), json={
        "to": "paused", "resets_at": resets.isoformat(),
        "paused_until": (resets + timedelta(seconds=60)).isoformat(), "shape": 1,
        "rate_limit_type": "five_hour"})
    # Phase 5 (H3): the answer tells the worker to checkpoint and exit
    assert r.json() == {"applied": True, "status": "paused", "paused_budget_s": 24 * 3600 - 100,
                        "exit": True}
    row = load(b.id)
    assert row.status == "paused" and row.paused_until is not None
    r = await client.post(f"/internal/builds/{b.id}/transition", headers=bearer(token),
                          json={"to": "running", "paused_seconds": 40})
    assert r.json()["applied"] is True
    row = load(b.id)
    assert (row.status, row.paused_seconds, row.paused_until) == ("running", 140, None)
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == b.id).values(paused_seconds=24 * 3600))
    r = await client.post(f"/internal/builds/{b.id}/transition", headers=bearer(token),
                          json={"to": "paused", "resets_at": resets.isoformat()})
    assert r.json() == {"applied": False, "status": "running", "paused_budget_s": 0}


@pytest.mark.parametrize("payload, status, fields", [
    ({"to": "succeeded", "result_summary": "CODE0_DONE phase=1"}, "succeeded",
     {"demo_status": "ready", "result_summary": "CODE0_DONE phase=1", "stage": "done"}),
    ({"to": "failed", "failure_kind": "agent_blocked", "reason": "stuck.", "output_tail": "a\nb"},
     "failed", {"failure_kind": "agent_blocked", "failure_reason": "stuck.", "output_tail": "a\nb"}),
])
async def test_terminal_transitions_retire_the_token_but_finished_accepts_it_for_an_hour(
        client, claimed, payload, status, fields):
    b, token, _ = await claimed()
    r = await client.post(f"/internal/builds/{b.id}/transition", json=payload, headers=bearer(token))
    assert r.json() == {"applied": True, "status": status}
    row = load(b.id)
    assert row.status == status and row.finished_at is not None
    assert row.bridge_token_hash == queue.RETIRED_PREFIX + queue.hash_token(token)
    for k, v in fields.items():
        assert getattr(row, k) == v
    # every other worker endpoint now answers 409 (the build ended) — except GET state
    for method, tail, body in WORKER_CALLS:
        if tail.startswith(("questions", "finished", "state")):
            continue
        if body and "ops" in body:
            body = {"ops": [{"method": "GET", "key": f"builds/{b.id}/state.json"}]}
        r = await client.request(method, f"/internal/builds/{b.id}/{tail}", json=body,
                                 headers=bearer(token))
        assert r.status_code == 409, (tail, r.text)
    st = await client.get(f"/internal/builds/{b.id}/state", headers=bearer(token))
    assert st.status_code == 200 and st.json()["status"] == status
    # the ask bridge's endpoints treat the retired token as dead (401)
    q = await client.get(f"/internal/builds/{b.id}/questions/00000000-0000-0000-0000-000000000000",
                         headers=bearer(token))
    assert q.status_code == 401
    # /finished still accepts it within the hour…
    assert (await client.post(f"/internal/builds/{b.id}/finished", headers=bearer(token))).status_code == 200
    # …and not after
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == b.id)
                  .values(finished_at=utcnow() - timedelta(hours=1, minutes=1)))
    assert (await client.post(f"/internal/builds/{b.id}/finished", headers=bearer(token))).status_code == 401


async def test_cancelled_transition_only_when_requested(client, claimed):
    b, token, _ = await claimed()
    r = await client.post(f"/internal/builds/{b.id}/transition", json={"to": "cancelled"},
                          headers=bearer(token))
    assert r.json() == {"applied": False, "status": "running"}
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == b.id).values(cancel_requested=True))
    r = await client.post(f"/internal/builds/{b.id}/transition", json={"to": "cancelled"},
                          headers=bearer(token))
    assert r.json() == {"applied": True, "status": "cancelled"}
    assert load(b.id).bridge_token_hash.startswith(queue.RETIRED_PREFIX)


@pytest.mark.parametrize("payload", [{"to": "nope"}, {"to": "failed", "failure_kind": "bogus"},
                                     {"to": "paused"}, {"to": "paused", "resets_at": "yesterday"}, []])
async def test_bad_transitions_are_422(client, claimed, payload):
    b, token, _ = await claimed()
    r = await client.post(f"/internal/builds/{b.id}/transition", json=payload, headers=bearer(token))
    assert r.status_code == 422
    assert load(b.id).status == "running"


# ---- storage grants ------------------------------------------------------------------------------------


async def test_grants_are_short_lived_and_scoped_to_the_builds_prefix(client, claimed):
    b, token, _ = await claimed()
    ops = [{"method": "PUT", "key": f"builds/{b.id}/state.json"},
           {"method": "GET", "key": f"builds/{b.id}/repo.bundle"},
           {"method": "PUT", "key": f"builds/{b.id}/stream/0.jsonl", "create_only": True}]
    r = await client.post(f"/internal/builds/{b.id}/storage/grants", json={"ops": ops},
                          headers=bearer(token))
    assert r.status_code == 200, r.text
    grants = r.json()["grants"]
    assert [(g["key"], g["method"], g["exists"]) for g in grants] == [
        (o["key"], o["method"], False) for o in ops]
    for g in grants:
        expires = datetime.fromisoformat(g["expires_at"])
        assert timedelta(minutes=14) < expires - datetime.now(UTC) <= timedelta(minutes=15)
        q = parse_qs(urlsplit(g["url"]).query)
        assert urlsplit(g["url"]).path == f"/internal/blob/{g['key']}"
        assert abs(int(q["exp"][0]) - expires.timestamp()) < 2 and q["sig"][0]
        assert token not in g["url"]


@pytest.mark.parametrize("key", [
    "builds/{other}/repo.bundle",                       # another build
    "builds/{id}x/repo.bundle",                         # a sibling prefix
    "builds/{id}/../{other}/repo.bundle",               # traversal
    "builds/{id}/%2e%2e/{other}/repo.bundle",           # URL-encoded traversal
    "builds/{id}/..%2f{other}/repo.bundle",
    "builds/{id}/stream/%2E%2E%2F%2E%2E",
    "builds/{id}",                                      # the prefix itself
    "builds/{id}/",                                     # empty part
    "/builds/{id}/state.json",                          # absolute
    "builds//{id}/state.json",
    "builds/{id}/./state.json",
    "builds/{id}/a\\b",
    "other/{id}/state.json",
    "",
])
async def test_grant_for_a_key_outside_the_build_is_403_and_nothing_is_granted(client, claimed, key):
    b, token, _ = await claimed()
    other, _, _ = await claimed()
    bad = key.format(id=b.id, other=other.id)
    ops = [{"method": "GET", "key": f"builds/{b.id}/state.json"}, {"method": "PUT", "key": bad}]
    r = await client.post(f"/internal/builds/{b.id}/storage/grants", json={"ops": ops},
                          headers=bearer(token))
    assert r.status_code == 403, (bad, r.text)
    assert r.json()["error"]["code"] == "forbidden" and "grants" not in r.json()


async def test_grant_ops_are_validated(client, claimed):
    b, token, _ = await claimed()
    key = f"builds/{b.id}/state.json"
    for body in ({"ops": []}, {"ops": [{"method": "DELETE", "key": key}]},
                 {"ops": [{"method": "GET", "key": key}] * 11}, {"ops": "x"}):
        r = await client.post(f"/internal/builds/{b.id}/storage/grants", json=body,
                              headers=bearer(token))
        assert r.status_code == 422, body


async def _grant(client, build_id, token, method, key, create_only=False):
    op = {"method": method, "key": key, "create_only": create_only}
    r = await client.post(f"/internal/builds/{build_id}/storage/grants", json={"ops": [op]},
                          headers=bearer(token))
    assert r.status_code == 200, r.text
    return r.json()["grants"][0]


async def test_local_blob_put_over_1_mib_is_not_413_but_api_bodies_are(client, claimed, sign_in):
    b, token, _ = await claimed()
    key = f"builds/{b.id}/repo.bundle"
    data = os.urandom(3 * 1024 * 1024)                       # a multi-MB checkpoint bundle
    g = await _grant(client, b.id, token, "PUT", key)
    r = await client.put(g["url"], content=data)
    assert r.status_code == 200, r.text[:300]
    assert get_storage().get_bytes(key) == data
    g = await _grant(client, b.id, token, "GET", key)
    assert g["exists"] is True
    r = await client.get(g["url"])
    assert r.status_code == 200 and r.content == data
    # the app-wide cap still holds for the JSON API and the rest of /internal/
    editor = sign_in("editor")
    big = b"x" * (1024 * 1024 + 1)
    r = await client.post("/api/builds", content=big, headers=editor.cookie_header | editor.headers
                          | {"Content-Type": "application/json"})
    assert r.status_code == 413 and r.json()["error"]["code"] == "payload_too_large"
    r = await client.post(f"/internal/builds/{b.id}/events", content=big,
                          headers=bearer(token) | {"Content-Type": "application/json"})
    assert r.status_code == 413


async def test_local_blob_urls_are_signed_short_lived_and_method_bound(client, claimed):
    b, token, _ = await claimed()
    key = f"builds/{b.id}/state.json"
    put = await _grant(client, b.id, token, "PUT", key)
    assert (await client.put(put["url"], content=b"{}")).status_code == 200
    get = await _grant(client, b.id, token, "GET", key)
    assert (await client.get(get["url"])).content == b"{}"
    # tampered signature / key / method → 403
    assert (await client.get(get["url"].replace("sig=", "sig=0"))).status_code == 403
    other_key = get["url"].replace("state.json", "repo.bundle")
    assert (await client.get(other_key)).status_code == 403
    assert (await client.put(get["url"], content=b"evil")).status_code == 403   # a GET grant can't PUT
    assert (await client.get(get["url"].split("?")[0])).status_code == 403      # unsigned
    # expired → 403 (re-sign with a past expiry)
    from code0.storage import grants

    past = grants.blob_url("http://testserver", key, "GET", int(utcnow().timestamp()) - 1, False)
    assert (await client.get(past)).status_code == 403
    traversal = (await client.get("/internal/blob/builds/../etc/passwd?m=GET&exp=9999999999&c=0&sig=x"))
    assert traversal.status_code in (403, 404)


async def test_create_only_blob_put_is_412_on_an_existing_key(client, claimed):
    b, token, _ = await claimed()
    key = f"builds/{b.id}/stream/0.jsonl"
    g = await _grant(client, b.id, token, "PUT", key, create_only=True)
    assert (await client.put(g["url"], content=b"line\n")).status_code == 200
    g2 = await _grant(client, b.id, token, "PUT", key, create_only=True)
    assert g2["exists"] is True
    r = await client.put(g2["url"], content=b"other\n")
    assert r.status_code == 412
    assert get_storage().get_bytes(key) == b"line\n"


# ---- 4B audit hardening: a re-queued build's lingering execution (zombie) can't write -------------------

WORKER_WRITES = [(m, t, b) for m, t, b in WORKER_CALLS
                 if m == "POST" and t in ("heartbeat", "events", "session", "claude-status", "transition",
                                          "storage/grants")] + [
    ("POST", "questions", {"context": "c", "questions": []}),
]


async def test_requeue_for_resume_clears_the_bridge_token(client, claimed, monkeypatch):
    b, token, _ = await claimed()
    d = queue.Dispatcher(object())
    monkeypatch.setattr(d, "_can_resume", lambda build_id: True)
    assert d._requeue_for_resume(b.id) is True
    row = load(b.id)
    assert row.status == "queued" and row.bridge_token_hash is None and row.claim_hash is None
    for method, tail, body in WORKER_WRITES:
        if body and "ops" in body:
            body = {"ops": [{"method": "GET", "key": f"builds/{b.id}/state.json"}]}
        r = await client.request(method, f"/internal/builds/{b.id}/{tail}", json=body,
                                 headers=bearer(token))
        assert r.status_code == 401, (tail, r.status_code, r.text)
    assert load(b.id).last_seq == row.last_seq and load(b.id).status == "queued"


async def test_a_live_token_on_a_build_not_holding_its_slot_cannot_write(client, claimed):
    """Defence in depth: even if a token survived on a queued build, every worker write is 409 and
    the ask bridge is 401; ``GET …/state`` still answers."""
    b, token, _ = await claimed()
    with session_scope() as s:   # a zombie: the build went back to the queue, its token did not
        s.execute(update(Build).where(Build.id == b.id).values(status="queued"))
    for method, tail, body in WORKER_WRITES:
        if body and "ops" in body:
            body = {"ops": [{"method": "GET", "key": f"builds/{b.id}/state.json"}]}
        r = await client.request(method, f"/internal/builds/{b.id}/{tail}", json=body,
                                 headers=bearer(token))
        expected = 401 if tail == "questions" else 409
        assert r.status_code == expected, (tail, r.status_code, r.text)
    row = load(b.id)
    assert (row.status, row.claude_session_id, row.last_seq) == ("queued", None, 0)
    st = await client.get(f"/internal/builds/{b.id}/state", headers=bearer(token))
    assert st.status_code == 200 and st.json()["status"] == "queued"


@pytest.mark.parametrize("status", ["running", "waiting", "paused"])
async def test_slot_holding_builds_can_still_write(client, claimed, status):
    b, token, _ = await claimed(status=status)
    r = await client.post(f"/internal/builds/{b.id}/heartbeat", headers=bearer(token))
    assert r.status_code == 200 and r.json()["status"] == status


# ---- 4B audit hardening: a worker can halt its tenant's dispatch for a bounded time only -----------------


@pytest.mark.parametrize("ahead, expect", [
    (timedelta(days=365), timedelta(days=8)),       # far future → clamped to now + 8 days
    (timedelta(days=-3), timedelta(0)),             # the past → now
    (timedelta(hours=3), timedelta(hours=3)),       # a real reset → kept
])
async def test_claude_status_limited_resets_at_is_clamped(client, claimed, ahead, expect):
    from code0.db.models import ClaudePoolStatus

    b, token, _ = await claimed()          # an owner-tenant build: today's 8-day bound (no shared clamp)
    before = utcnow()
    r = await client.post(f"/internal/builds/{b.id}/claude-status", headers=bearer(token),
                          json={"state": "limited", "resets_at": (before + ahead).isoformat(), "shape": 1})
    assert r.status_code == 200, r.text
    with session_scope() as s:
        row = s.get(ClaudePoolStatus, "owner")
        assert row.state == "limited"
        got = row.resets_at - before
    assert expect - timedelta(seconds=5) <= got <= expect + timedelta(seconds=5), got


async def test_claude_status_limited_without_resets_at_still_ends(client, claimed):
    from code0.claude import limits

    b, token, _ = await claimed()
    r = await client.post(f"/internal/builds/{b.id}/claude-status", headers=bearer(token),
                          json={"state": "limited", "resets_at": None, "shape": 1})
    assert r.status_code == 200
    with session_scope() as s:
        row = s.get(limits.ClaudePoolStatus, "owner")
        assert row.state == "limited" and row.resets_at is not None
        assert row.resets_at - utcnow() <= limits.FALLBACK_MAX
        # once that time has passed the tenant reads as ok again (dispatch resumes)
        assert limits.read_pool_status(s, "owner", now=row.resets_at + timedelta(seconds=1))["state"] == "ok"


async def test_pause_resets_at_and_paused_until_are_clamped(client, claimed):
    from code0.db.models import ClaudePoolStatus

    b, token, _ = await claimed()
    before = utcnow()
    far = before + timedelta(days=3650)
    r = await client.post(f"/internal/builds/{b.id}/transition", headers=bearer(token), json={
        "to": "paused", "resets_at": far.isoformat(), "paused_until": far.isoformat(), "shape": 1})
    assert r.status_code == 200 and r.json()["applied"] is True
    row = load(b.id)
    limit = timedelta(days=8, seconds=5)
    assert row.status == "paused" and row.paused_until - before <= limit
    with session_scope() as s:
        assert s.get(ClaudePoolStatus, "owner").resets_at - before <= limit
    # a past paused_until → now (the build resumes at once instead of waiting on a bogus value)
    b2, token2, _ = await claimed()
    past = utcnow() - timedelta(days=2)
    r = await client.post(f"/internal/builds/{b2.id}/transition", headers=bearer(token2), json={
        "to": "paused", "resets_at": past.isoformat(), "paused_until": past.isoformat(), "shape": 1})
    assert r.json()["applied"] is True
    assert abs((load(b2.id).paused_until - utcnow()).total_seconds()) < 10


# ---- 4B audit hardening: one local blob PUT is capped (2 GiB) while streaming -------------------------


def test_blob_cap_is_2_gib():
    from code0.storage import grants

    assert grants.MAX_BLOB_BYTES == 2 * 1024 ** 3


async def test_local_blob_put_over_the_cap_is_413_and_stores_nothing(client, claimed, monkeypatch):
    from code0.storage import grants

    monkeypatch.setattr(grants, "MAX_BLOB_BYTES", 64 * 1024)
    monkeypatch.setattr(grants, "WRITE_BUFFER_BYTES", 8 * 1024)    # several threaded writes
    b, token, _ = await claimed()
    key = f"builds/{b.id}/repo.bundle"
    # a declared Content-Length over the cap: refused before reading the body
    g = await _grant(client, b.id, token, "PUT", key)
    r = await client.put(g["url"], content=b"x" * (64 * 1024 + 1))
    assert r.status_code == 413 and r.json()["error"]["code"] == "payload_too_large"
    assert get_storage().get_bytes(key) is None

    # no Content-Length (chunked): counted while streaming, stopped at the cap
    async def body(n_chunks):
        for _ in range(n_chunks):
            yield b"y" * 10_000

    r = await client.put(g["url"], content=body(7))           # 70 000 > 65 536
    assert r.status_code == 413
    assert get_storage().get_bytes(key) is None
    leftovers = [p for p in get_storage().root.rglob("*") if p.is_file() and b.id in str(p)]
    assert leftovers == []                                     # the temp file is gone too
    # within the cap (streamed in several buffered writes): stored intact
    r = await client.put(g["url"], content=body(6))           # 60 000 ≤ 65 536
    assert r.status_code == 200, r.text
    assert get_storage().get_bytes(key) == b"y" * 60_000
    exact = os.urandom(64 * 1024)
    r = await client.put(g["url"], content=exact)
    assert r.status_code == 200 and get_storage().get_bytes(key) == exact
