"""R4-C — ``/health`` and ``/healthz`` carry ``status`` and ``version`` (zer0 agent standard §4); the old keys stay."""

import pytest


@pytest.mark.parametrize("path", ["/health", "/healthz"])
async def test_health_has_status_and_the_default_version(client, path, monkeypatch):
    monkeypatch.delenv("CODE0_VERSION", raising=False)
    from code0.config import reset_settings

    reset_settings()
    r = await client.get(path)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["db"] == "ok" and body["status"] == "ok" and body["version"] == "dev"
    assert "claude_bin" in body


async def test_version_comes_from_code0_version(client, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_VERSION", "3f2c1a9")
    reset_settings()
    assert (await client.get("/health")).json()["version"] == "3f2c1a9"
    assert (await client.get("/healthz")).json()["version"] == "3f2c1a9"


async def test_a_blank_version_is_dev(client, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_VERSION", "  ")
    reset_settings()
    assert (await client.get("/health")).json()["version"] == "dev"


async def test_health_with_the_database_down_is_503_with_status_error(client, monkeypatch):
    import code0.main as main

    monkeypatch.setattr(main, "ping", lambda: False)
    r = await client.get("/health")
    assert r.status_code == 503
    body = r.json()
    assert (body["ok"], body["db"], body["status"]) == (False, "error", "error") and body["version"] == "dev"
