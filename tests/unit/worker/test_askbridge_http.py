"""Ask bridge HTTP mode (spec/agent.md §5) against a scripted internal API (httpx.MockTransport)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from code0.askbridge.__main__ import (
    BridgeUnavailable,
    HttpBridge,
    HttpConfig,
    ToolInputError,
    validate_input,
)

ASK = validate_input("why", [{"question": "Pick", "options": [{"label": "A"}, {"label": "B"}],
                              "multi_select": False, "default": ["A"]}])
CFG = HttpConfig("http://code0", "b_abcdefghij", "tok", timeout_min=30, poll_s=0.01, grace_s=0.2)


def iso(dt):
    return dt.astimezone(UTC).isoformat()


def bridge(handler, cfg=CFG):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=cfg.api_url,
                               headers={"Authorization": f"Bearer {cfg.token}"})
    return HttpBridge(cfg, client), client


async def test_posts_then_polls_until_answered():
    seen = []
    polls = iter([{"status": "pending"}, {"status": "pending"},
                  {"status": "answered", "answered_by_name": "Ana",
                   "answers": [{"question_id": "q1", "selected": ["B"], "other": "note", "assumed": False}]}])

    def handler(req):
        seen.append((req.method, req.url.path, req.headers["authorization"]))
        if req.method == "POST":
            assert json.loads(req.content) == ASK.model_dump(mode="json")
            return httpx.Response(201, json={"card_id": "c1",
                                             "deadline_at": iso(datetime.now(UTC) + timedelta(minutes=30))})
        return httpx.Response(200, json=next(polls))

    b, client = bridge(handler)
    async with client:
        out = await b.ask(ASK)
    assert out == {"answers": [{"question": "Pick", "selected": ["B"], "other": "note", "assumed": False}],
                   "note": "Answered by Ana"}
    assert seen[0] == ("POST", "/internal/builds/b_abcdefghij/questions", "Bearer tok")
    assert [s[1] for s in seen[1:]] == ["/internal/builds/b_abcdefghij/questions/c1"] * 3


async def test_deadline_passed_calls_assume():
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path))
        if req.url.path.endswith("/questions"):
            return httpx.Response(201, json={"card_id": "c1", "deadline_at": iso(datetime.now(UTC))})
        if req.url.path.endswith("/assume"):
            return httpx.Response(200, json={"status": "assumed", "answered_by_name": None,
                                             "answers": [{"question_id": "q1", "selected": ["A"],
                                                          "other": None, "assumed": True}]})
        return httpx.Response(200, json={"status": "pending"})

    b, client = bridge(handler)
    async with client:
        out = await b.ask(ASK)
    assert calls[-1] == ("POST", "/internal/builds/b_abcdefghij/questions/c1/assume")
    assert out["answers"][0]["assumed"] is True and out["note"] == "Nobody answered in 30 min; defaults used"


async def test_let_code0_decide_note():
    def handler(req):
        if req.method == "POST":
            return httpx.Response(201, json={"card_id": "c1", "deadline_at": iso(datetime.now(UTC) + timedelta(hours=1))})
        return httpx.Response(200, json={"status": "assumed", "answered_by_name": "Ana",
                                         "answers": [{"question_id": "q1", "selected": ["A"], "other": None,
                                                      "assumed": True}]})

    b, client = bridge(handler)
    async with client:
        out = await b.ask(ASK)
    assert out["note"] == "Ana let code0 decide; defaults used"


async def test_network_errors_retry_then_own_defaults():
    attempts = []

    def handler(req):
        attempts.append(req.method)
        raise httpx.ConnectError("refused")

    b, client = bridge(handler, HttpConfig("http://code0", "b_abcdefghij", "tok", timeout_min=0.001,
                                           poll_s=0.01, grace_s=0.5))
    async with client:
        out = await b.ask(ASK)
    assert len(attempts) >= 1
    assert out == {"answers": [{"question": "Pick", "selected": ["A"], "other": None, "assumed": True}],
                   "note": "code0 was unreachable; defaults used"}


async def test_5xx_is_retried():
    responses = iter([httpx.Response(503), httpx.Response(201, json={"card_id": "c1", "deadline_at": None}),
                      httpx.Response(200, json={"status": "answered", "answers": [
                          {"question_id": "q1", "selected": ["B"], "other": None, "assumed": False}]})])
    b, client = bridge(lambda req: next(responses))
    async with client:
        out = await b.ask(ASK)
    assert out["answers"][0]["selected"] == ["B"] and out["note"] == "Answered"


async def test_finished_build_gets_defaults_without_retrying():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(401, json={"error": {"code": "unauthenticated", "message": "Invalid build token."}})

    b, client = bridge(handler)
    async with client:
        out = await b.ask(ASK)
    assert len(calls) == 1 and out["note"] == "code0 was unreachable; defaults used"


async def test_conflict_and_validation_become_tool_errors():
    b, client = bridge(lambda req: httpx.Response(409, json={"error": {"message": "not running"}}))
    async with client:
        with pytest.raises(BridgeUnavailable, match="not running"):
            await b.ask(ASK)
    b, client = bridge(lambda req: httpx.Response(422, json={"error": {"message": "Invalid ask_user input: x"}}))
    async with client:
        with pytest.raises(ToolInputError, match="Invalid ask_user input: x"):
            await b.ask(ASK)


async def test_cancelled_card_returns_defaults():
    def handler(req):
        if req.method == "POST":
            return httpx.Response(201, json={"card_id": "c1", "deadline_at": None})
        return httpx.Response(200, json={"status": "cancelled", "answers": None})

    b, client = bridge(handler)
    async with client:
        out = await b.ask(ASK)
    assert out["answers"][0]["selected"] == ["A"] and out["note"] == "The question was closed; defaults used"


def test_config_from_env():
    cfg = HttpConfig.from_env({"CODE0_API_URL": "http://x/", "CODE0_BUILD_ID": "b", "CODE0_BUILD_TOKEN": "t",
                               "CODE0_ANSWER_TIMEOUT_MIN": "0.05"})
    assert (cfg.api_url, cfg.timeout_min, cfg.poll_s, cfg.grace_s) == ("http://x", 0.05, 2.0, 300.0)
    bad = HttpConfig.from_env({"CODE0_API_URL": "u", "CODE0_BUILD_ID": "b", "CODE0_BUILD_TOKEN": "t",
                               "CODE0_ANSWER_TIMEOUT_MIN": "soon"})
    assert bad.timeout_min == 30.0
    with pytest.raises(BridgeUnavailable, match="CODE0_BUILD_TOKEN"):
        HttpConfig.from_env({"CODE0_API_URL": "u", "CODE0_BUILD_ID": "b"})
