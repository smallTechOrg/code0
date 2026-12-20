"""R1-D — the canonical host middleware (spec/architecture.md → "Custom domain and canonical host").

In production a page GET/HEAD on a host other than ``CODE0_PUBLIC_URL``'s gets 302 to the same path and
query there; everything a machine calls (and the OIDC callback) is never redirected; locally nothing is.
"""

from __future__ import annotations

import logging

import httpx
import pytest

PUBLIC = "https://code0.smalltech.in"
RUN_APP_HOST = "code0-870371939888.us-central1.run.app"
INTERNAL = f"https://{RUN_APP_HOST}"
DEMOS = "https://code0-demos-870371939888.us-central1.run.app"


@pytest.fixture
def prod_env(monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_ENV", "production")
    monkeypatch.setenv("CODE0_PUBLIC_URL", PUBLIC)
    monkeypatch.setenv("CODE0_INTERNAL_URL", INTERNAL)
    monkeypatch.setenv("CODE0_DEMOS_URL", DEMOS)
    reset_settings()
    yield
    reset_settings()


async def _request(method: str, path: str, host: str, base_url: str = INTERNAL, app=None):
    from code0.main import create_app

    transport = httpx.ASGITransport(app=app or create_app())
    async with httpx.AsyncClient(transport=transport, base_url=base_url) as c:
        return await c.request(method, path, headers={"Host": host}, follow_redirects=False)


@pytest.mark.parametrize("path", ["/", "/b/b_aaaaaaaaaa?x=1", "/login?next=/b/b_x", "/settings"])
async def test_page_get_on_the_run_app_host_redirects_to_the_custom_domain(prod_env, path, caplog):
    from code0.main import create_app

    app = create_app()     # setup_logging replaces the root handlers: re-attach caplog's afterwards
    logging.getLogger().addHandler(caplog.handler)
    with caplog.at_level(logging.INFO, logger="code0.canonical_host"):
        r = await _request("GET", path, RUN_APP_HOST, app=app)
    assert r.status_code == 302
    assert r.headers["location"] == PUBLIC + path
    assert r.headers["cache-control"] == "no-store"
    assert any(rec.message == "canonical_redirect" for rec in caplog.records)


async def test_root_redirect_location(prod_env):
    r = await _request("GET", "/", RUN_APP_HOST)
    assert r.status_code == 302 and r.headers["location"] == "https://code0.smalltech.in/"


async def test_head_redirects_too(prod_env):
    r = await _request("HEAD", "/b/b_aaaaaaaaaa", RUN_APP_HOST)
    assert r.status_code == 302 and r.headers["location"] == PUBLIC + "/b/b_aaaaaaaaaa"


async def test_host_port_and_case_are_ignored_for_the_canonical_host(prod_env):
    r = await _request("GET", "/login", "Code0.SmallTech.in:443")
    assert r.status_code != 302


async def test_post_on_the_run_app_host_is_not_redirected(prod_env):
    r = await _request("POST", "/auth/logout", RUN_APP_HOST)
    assert r.status_code != 302


@pytest.mark.parametrize("path", [
    "/api/me", "/internal/tick", "/internal/demos/b_aaaaaaaaaa", "/mcp", "/health", "/healthz",
    "/static/app.css", "/apps/b_aaaaaaaaaa/", "/favicon.ico", "/auth/zer0/callback?code=x&state=y",
])
async def test_machine_paths_and_the_callback_are_never_redirected(prod_env, path):
    r = await _request("GET", path, RUN_APP_HOST)
    assert not r.headers.get("location", "").startswith(PUBLIC), (path, r.status_code, r.headers)
    assert r.headers.get("cache-control") != "no-store" or r.status_code != 302


async def test_the_custom_domain_itself_is_not_redirected(prod_env):
    r = await _request("GET", "/login", "code0.smalltech.in", base_url=PUBLIC)
    assert not r.headers.get("location", "").startswith(PUBLIC)


async def test_local_never_redirects(client):
    for host in ("127.0.0.1:8011", "elsewhere.example"):
        r = await client.get("/login", headers={"Host": host}, follow_redirects=False)
        assert "localhost:8001" not in r.headers.get("location", ""), host
        assert r.headers.get("cache-control") != "no-store" or r.status_code != 302
