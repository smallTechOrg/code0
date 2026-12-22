"""Slice 4F — ``/mcp`` itself: mounted only with ``CODE0_MCP_TOKEN``, the service bearer (HTTP 401
before MCP), the body cap, ``tools/list`` unfiltered with the right annotations, and the session
manager's lifecycle."""

from __future__ import annotations

import json

import httpx
import pytest

from code0.zer0 import server

from .conftest import BASE, MCP_TOKEN, Zer0, auth_lines, text_of

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "zer0", "version": "1"}}}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


async def _post(app, body=INIT, headers=None, content=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
        return await c.post("/mcp", json=None if content is not None else body,
                            content=content, headers={**MCP_HEADERS, **(headers or {})})


async def test_mcp_is_404_without_the_token(signer, monkeypatch):
    from code0.config import reset_settings
    from code0.main import create_app

    monkeypatch.delenv("CODE0_MCP_TOKEN", raising=False)
    monkeypatch.setenv("CODE0_ZER0_ISSUER", signer.url)
    reset_settings()
    app = create_app()
    assert not hasattr(app.state, "zer0_mcp")
    for headers in ({}, {"Authorization": f"Bearer {MCP_TOKEN}"}):
        resp = await _post(app, headers=headers)
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "not_found"


async def test_empty_token_reads_as_unset(signer, monkeypatch):
    from code0.config import reset_settings
    from code0.main import create_app

    monkeypatch.setenv("CODE0_MCP_TOKEN", "   ")
    reset_settings()
    resp = await _post(create_app(), headers={"Authorization": "Bearer    "})
    assert resp.status_code == 404


@pytest.mark.parametrize("auth", [None, "Bearer wrong-token", f"Bearer {MCP_TOKEN}x",
                                  f"Bearer {MCP_TOKEN[:-1]}", f"Basic {MCP_TOKEN}", MCP_TOKEN,
                                  "Bearer ", "Bearer"])
async def test_wrong_or_missing_bearer_is_http_401_before_mcp(mcp_app, auth, all_logs):
    resp = await _post(mcp_app, headers={"Authorization": auth} if auth is not None else {})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthenticated"
    assert resp.headers["www-authenticate"] == "Bearer"
    assert "mcp-session-id" not in resp.headers
    assert getattr(mcp_app.state.zer0_mcp, "manager", None) is None   # MCP never ran
    (line,) = auth_lines(all_logs)
    assert line.decision in ("no_bearer", "bad_bearer") and line.tool is None
    assert MCP_TOKEN not in json.dumps([r.__dict__ for r in all_logs.records], default=str)


async def test_real_client_with_a_wrong_bearer_cannot_connect(zer0, signer):
    with pytest.raises(Exception):  # noqa: B017 — the SDK surfaces the 401 as a connection error
        async with zer0.session(signer.mint_identity(), bearer="nope") as client:
            await client.call_tool("list_builds", {})


async def test_bearer_compare_is_constant_time(monkeypatch):
    import hmac

    calls = []
    real = hmac.compare_digest

    def recording(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(server.hmac, "compare_digest", recording)
    assert server.bearer_ok(f"Bearer {MCP_TOKEN}", MCP_TOKEN) is True
    assert server.bearer_ok("Bearer nope", MCP_TOKEN) is False
    assert server.bearer_ok(None, MCP_TOKEN) is False   # still compared (no early return on shape)
    assert len(calls) == 3


async def test_oversized_body_is_413_without_reading_it(mcp_app):
    big = b"{" + b" " * (server.MAX_MCP_BODY_BYTES + 10) + b"}"
    resp = await _post(mcp_app, content=big, headers={"Authorization": f"Bearer {MCP_TOKEN}"})
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "payload_too_large"
    # the bearer is checked first: an unauthenticated big body is a 401
    resp = await _post(mcp_app, content=big)
    assert resp.status_code == 401


async def test_a_normal_sized_idea_fits_the_cap(zer0, signer):
    result = await zer0.call("start_build", {"idea": "é" * 4000}, identity=signer.mint_identity())
    assert result.is_error is False, text_of(result)


async def test_initialize_is_answered_as_json_without_a_session(mcp_app):
    resp = await _post(mcp_app, headers={"Authorization": f"Bearer {MCP_TOKEN}"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    assert "mcp-session-id" not in resp.headers       # stateless
    body = resp.json()
    assert body["result"]["serverInfo"]["name"] == "code0"
    assert "tools" in body["result"]["capabilities"]


async def test_raw_tools_call_identity_failure_is_a_tool_result_not_a_jsonrpc_error(mcp_app):
    call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": "list_builds", "arguments": {}}}
    resp = await _post(mcp_app, body=call, headers={"Authorization": f"Bearer {MCP_TOKEN}",
                                                    "MCP-Protocol-Version": "2025-06-18"})
    assert resp.status_code == 200
    body = resp.json()
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert body["result"]["content"][0]["text"] == \
        "code0 needs to know who is asking — ask through Zer0."


async def test_tools_list_is_unfiltered_with_annotations_and_schemas(zer0):
    tools = {t.name: t for t in await zer0.list_tools()}       # no identity header at all
    assert set(tools) == {"list_builds", "get_status", "get_build", "start_build", "start_repo_change",
                          "approve_repo_change", "publish_repo_change", "ask_code"}
    assert tools["list_builds"].annotations.read_only_hint is True
    assert tools["get_build"].annotations.read_only_hint is True
    assert tools["start_build"].annotations.read_only_hint is not True   # Zer0 asks to confirm
    assert tools["start_build"].input_schema["required"] == ["idea"]
    assert tools["start_build"].input_schema["properties"]["idea"]["maxLength"] == 4000
    assert tools["list_builds"].input_schema["properties"]["limit"]["maximum"] == 50
    assert tools["get_build"].input_schema["required"] == ["build_id"]


async def test_unknown_arguments_are_refused_by_name_not_ignored(zer0, signer):
    # R4-C (zer0 agent standard §3): code0 no longer ignores arguments it does not declare
    result = await zer0.call("list_builds", {"audience": {"x": 1}, "asker_slack_id": "U1"},
                             identity=signer.mint_identity())
    assert result.is_error is True
    assert result.content[0].text == "Unknown argument: audience."


async def test_modern_protocol_client_works_too(zer0, signer):
    async with zer0.session(signer.mint_identity(role="viewer"), mode="auto") as client:
        result = await client.call_tool("list_builds", {})
    assert result.is_error is False


async def test_lifespan_start_and_stop_run_the_session_manager(mcp_app, signer):
    runtime = mcp_app.state.zer0_mcp
    await server.start(mcp_app)
    assert runtime.running
    first = runtime.manager
    result = await Zer0(mcp_app).call("list_builds", {}, identity=signer.mint_identity())
    assert result.is_error is False
    assert runtime.manager is first                   # no second manager while running
    await server.stop(mcp_app)
    assert not runtime.running
    # a request after a stop starts a fresh manager (a manager runs only once)
    result = await Zer0(mcp_app).call("list_builds", {}, identity=signer.mint_identity())
    assert result.is_error is False and runtime.manager is not first


async def test_full_app_lifespan_serves_mcp(mcp_app, signer):
    async with mcp_app.router.lifespan_context(mcp_app):
        assert mcp_app.state.zer0_mcp.running
        result = await Zer0(mcp_app).call("list_builds", {}, identity=signer.mint_identity())
        assert result.is_error is False
    assert not mcp_app.state.zer0_mcp.running
