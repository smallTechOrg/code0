"""Scaffold smoke: the app boots, /healthz reports DB + CLI, errors use the envelope."""

from code0.main import SLICE_MODULES


async def test_healthz_ok(client):
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "db": "ok", "claude_bin": True}


async def test_healthz_reports_missing_cli(client, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_CLAUDE_BIN", "/nonexistent/claude-binary")
    reset_settings()
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["claude_bin"] is False


async def test_healthz_db_down_is_503(client, monkeypatch):
    import code0.main as main

    monkeypatch.setattr(main, "ping", lambda: False)
    r = await client.get("/healthz")
    assert r.status_code == 503
    assert r.json() == {"ok": False, "db": "error", "claude_bin": True}


async def test_unknown_api_path_uses_error_envelope(client):
    r = await client.get("/api/does-not-exist")
    assert r.status_code == 404
    assert r.json() == {"error": {"code": "not_found", "message": "Not found.", "detail": {}}}


async def test_request_log_line(client, caplog):
    import json
    import logging

    from code0.logging import JsonFormatter

    caplog.set_level(logging.INFO, logger="code0.request")
    await client.get("/healthz")
    rec = next(r for r in caplog.records if r.getMessage() == "request")
    line = json.loads(JsonFormatter().format(rec))
    assert line["event"] == "request" and line["method"] == "GET" and line["path"] == "/healthz"
    assert line["status"] == 200 and isinstance(line["latency_ms"], float) and "ts" in line


def test_every_slice_module_has_router_and_hooks():
    import importlib

    for name in SLICE_MODULES:
        module = importlib.import_module(name)
        assert hasattr(module, "router"), name
        assert callable(module.start) and callable(module.stop), name
