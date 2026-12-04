"""``code0.worker.api.WorkerApi`` — the worker's internal-API client (slice 4B, spec/agent.md §4.9):
claim, bearer handling, retry/backoff budget, error mapping; secrets never in reprs or messages."""

from __future__ import annotations

import json

import httpx
import pytest

from code0.worker import api as wapi

CLAIM_BODY = {
    "token": "bridge-" + "t" * 40,
    "build": {"id": "b_abcdefghij", "tenant": "smalltech", "title": "T", "brief": "B",
              "phase1_path": "p", "assumptions": ["a"], "scope": "phase1", "status": "running",
              "claude_session_id": None, "resume_attempts": 1, "paused_seconds": 5,
              "retry": {"attempt": 2, "hint": "h", "failure_kind": "crashed", "failure_reason": "r"},
              "revision": 2, "parent_build_id": "b_parentxxxx", "change_request": "add x",
              "lineage_requests": [{"revision": 1, "change_request": None, "status": "succeeded"}]},
    "claude_env": {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-secret"},
    "config": {"answer_timeout_min": 15, "build_model": "", "harness_mode": "slash",
               "build_max_hours": 6, "internal_url": "http://svc"},
}


def make(handler, **kw):
    sleeps: list[float] = []
    kw.setdefault("retry_budget_s", 5)
    client = wapi.WorkerApi("http://svc", "b_abcdefghij", transport=httpx.MockTransport(handler),
                            sleep=sleeps.append, **kw)
    return client, sleeps


def test_claim_sends_the_code_as_bearer_with_the_execution_and_parses_everything(monkeypatch):
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "code0-worker-00003")
    seen = {}

    def handler(req):
        seen.update(path=req.url.path, auth=req.headers["authorization"], body=json.loads(req.content))
        return httpx.Response(200, json=CLAIM_BODY)

    api, _ = make(handler)
    claim = api.claim("one-time-code")
    assert seen == {"path": "/internal/builds/b_abcdefghij/claim", "auth": "Bearer one-time-code",
                    "body": {"execution": "cloudrun:code0-worker-00003"}}
    assert claim.token == api.token == CLAIM_BODY["token"]
    b = claim.build
    assert (b.id, b.tenant, b.resume_attempts, b.revision, b.parent_build_id, b.change_request) == \
        ("b_abcdefghij", "smalltech", 1, 2, "b_parentxxxx", "add x")
    assert b.retry == wapi.RetryInfo(2, "h", "crashed", "r")
    assert claim.claude_env == {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-secret"}
    assert claim.config.answer_timeout_min == 15 and claim.config.internal_url == "http://svc"
    for secret in ("one-time-code", CLAIM_BODY["token"], "oauth-secret"):
        assert secret not in repr(claim) and secret not in repr(api)


def test_after_the_claim_every_call_uses_the_bridge_token():
    auths = []

    def handler(req):
        auths.append(req.headers["authorization"])
        if req.url.path.endswith("/claim"):
            return httpx.Response(200, json=CLAIM_BODY)
        return httpx.Response(200, json={"status": "running", "cancel_requested": False})

    api, _ = make(handler)
    api.claim("code")
    api.heartbeat()
    assert auths == ["Bearer code", f"Bearer {CLAIM_BODY['token']}"]


def test_local_execution_identity(monkeypatch):
    import os

    monkeypatch.delenv("CLOUD_RUN_EXECUTION", raising=False)
    assert wapi.current_execution() == f"local:{os.getpid()}"


@pytest.mark.parametrize("status, exc", [(401, wapi.ApiGone), (409, wapi.ApiGone),
                                         (403, wapi.ApiRefused), (422, wapi.ApiRejected),
                                         (404, wapi.ApiRejected)])
def test_client_errors_map_without_retrying(status, exc):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(status, json={"error": {"code": "x", "message": "m"}})

    api, sleeps = make(handler, token="secret-token")
    with pytest.raises(exc) as info:
        api.heartbeat()
    assert len(calls) == 1 and sleeps == []
    assert "secret-token" not in str(info.value)


@pytest.mark.parametrize("failure", [503, 500, 429, "connect"])
def test_transient_failures_retry_with_backoff_then_succeed(failure):
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) < 4:
            if failure == "connect":
                raise httpx.ConnectError("refused", request=req)
            return httpx.Response(failure)
        return httpx.Response(200, json={"last_seq": 7})

    api, sleeps = make(handler, retry_budget_s=300)
    assert api.post_events([{"idem": "x:1", "kind": "note", "title": "t", "detail": {}}]) == 7
    assert len(calls) == 4 and sleeps == [1.0, 2.0, 4.0]


def test_backoff_is_capped_at_30s_and_gives_up_after_the_budget(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(wapi.time, "monotonic", lambda: clock[0])

    def handler(req):
        return httpx.Response(503)

    sleeps: list[float] = []

    def sleep(s):
        sleeps.append(s)
        clock[0] += s

    api = wapi.WorkerApi("http://svc", "b_x", token="t", transport=httpx.MockTransport(handler),
                         retry_budget_s=300, sleep=sleep)
    with pytest.raises(wapi.ApiUnavailable):
        api.transition({"to": "running", "paused_seconds": 1})
    assert max(sleeps) == 30.0 and sleeps[:6] == [1, 2, 4, 8, 16, 30]
    assert sum(sleeps) == pytest.approx(300)


def test_budget_can_be_shortened_for_tests_by_env(monkeypatch):
    monkeypatch.setenv("CODE0_WORKER_API_RETRY_BUDGET_S", "7")
    api = wapi.WorkerApi("http://svc", "b_x")
    assert api.retry_budget_s == 7.0


def test_grants_and_events_since_shapes():
    def handler(req):
        if req.url.path.endswith("/storage/grants"):
            ops = json.loads(req.content)["ops"]
            return httpx.Response(200, json={"grants": [{**o, "url": "u", "headers": {},
                                                         "expires_at": "x", "exists": False}
                                                        for o in ops]})
        assert req.url.params["since"] == "0"
        return httpx.Response(200, json={"events": [{"seq": 1, "kind": "stage", "title": "t",
                                                     "detail": {}}]})

    api, _ = make(handler, token="t")
    g = api.grants([{"method": "GET", "key": "builds/b_abcdefghij/state.json"}])
    assert g[0]["key"] == "builds/b_abcdefghij/state.json"
    assert api.events_since(0)[0]["seq"] == 1
