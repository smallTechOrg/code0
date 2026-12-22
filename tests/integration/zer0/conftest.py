"""Fixtures for the slice 4F Zer0 MCP surface tests.

- ``signer`` — ``tests/fixtures/fake_zer0_signer.py`` on a free port (discovery + JWKS, mints tokens);
- ``mcp_on`` — ``CODE0_ZER0_ISSUER`` = the signer, ``CODE0_MCP_TOKEN`` = ``MCP_TOKEN``; fresh settings,
  replay cache and kid-refetch limiter;
- ``mcp_app`` — ``create_app()`` with those settings (the MCP runtime is stopped at teardown);
- ``zer0`` — a REAL ``mcp`` SDK client (``mcp.Client`` over ``streamable_http_client``) talking
  streamable HTTP to the ASGI app through ``httpx2.ASGITransport``, as Zer0's ``McpClient`` does:
  ``await zer0.call(tool, args, identity=<token>)`` → ``CallToolResult``. Each call carries the bearer
  and the given ``X-Zer0-Identity`` (omitted when ``identity=None``);
- ``no_claude_login`` — installs a policy under which every tenant has no Claude login (source ``none``).
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parents[1] / "fixtures"
MCP_TOKEN = "mcp-SENTINEL-bearer-4f-" + "Q" * 20
BASE = "http://code0.test"


def load_signer_module():
    name = "code0_tests_fake_zer0_signer"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "fake_zer0_signer.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


@pytest.fixture
def signer():
    s = load_signer_module().FakeZer0Signer().start()
    try:
        yield s
    finally:
        s.stop()


def _reset_zer0_state() -> None:
    from code0.zer0 import identity

    identity.replay_cache.clear()
    identity.reset_refetch_limit()


@pytest.fixture
def mcp_on(signer, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_ZER0_ISSUER", signer.url)
    monkeypatch.setenv("CODE0_MCP_TOKEN", MCP_TOKEN)
    monkeypatch.setenv("CODE0_PUBLIC_URL", BASE)
    monkeypatch.delenv("CODE0_ZER0_TENANT", raising=False)
    monkeypatch.delenv("CODE0_ZER0_CLIENT_ID", raising=False)
    reset_settings()
    _reset_zer0_state()
    yield signer
    _reset_zer0_state()


@pytest.fixture
async def mcp_app(mcp_on):
    from code0.main import create_app
    from code0.zer0 import server

    app = create_app()
    yield app
    await server.stop(app)


class Zer0:
    """Zer0's side of the wire: a real MCP client per call batch."""

    def __init__(self, app) -> None:
        self.app = app

    @asynccontextmanager
    async def session(self, identity: str | None = None, *, bearer: str | None = MCP_TOKEN,
                      mode: str = "legacy"):
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        headers = {}
        if bearer is not None:
            headers["Authorization"] = f"Bearer {bearer}"
        http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app), base_url=BASE,
                                  headers=headers, timeout=30)
        async with http:
            transport = streamable_http_client(f"{BASE}/mcp", http_client=http)
            async with Client(transport, mode=mode, cache=None) as client:
                client.http = http  # type: ignore[attr-defined]
                if identity is not None:
                    http.headers["X-Zer0-Identity"] = identity
                yield client

    def use_identity(self, client, identity: str | None) -> None:
        if identity is None:
            client.http.headers.pop("X-Zer0-Identity", None)
        else:
            client.http.headers["X-Zer0-Identity"] = identity

    async def call(self, tool: str, args: dict | None = None, *, identity: str | None):
        async with self.session(identity) as client:
            return await client.call_tool(tool, args or {})

    async def list_tools(self):
        async with self.session(None) as client:
            return (await client.list_tools()).tools


@pytest.fixture
def zer0(mcp_app) -> Zer0:
    return Zer0(mcp_app)


@pytest.fixture
def no_claude_login():
    """R2-D: a policy under which no tenant has a usable login (source ``none``)."""
    from code0.claude import policy

    class NoLogin:
        name = "no_login"

        def decide(self, tenant, kind, *, session=None):
            return policy.LoginDecision(tenant, "none", None, False, False, policy.NO_LOGIN_MESSAGE)

        def pools(self, session, tenants):
            return {t: "owner" for t in tenants}

    policy.set_policy(NoLogin())


@pytest.fixture
def all_logs(caplog):
    """Every log record at DEBUG and above, from every logger (code0, mcp, httpx…)."""
    caplog.set_level(logging.DEBUG)
    return caplog


def text_of(result) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", None) == "text")


def auth_lines(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "code0.zer0" and r.getMessage() == "auth"]


# ---- R4-B: Zer0's GitHub exchange + a fake GitHub behind the MCP identities ---------------------------------

ACME_REPO = "acme-org/greeter"
OTHER_REPO = "smallTechOrg/app"
EXCHANGE_SECRET = "fake-zer0-exchange-secret-r4b"


@pytest.fixture
def github_world(signer, mcp_on, fake_github, monkeypatch):
    """The signer with an attached fake exchange (its key verifies identity subjects), a fake GitHub seeded with
    ``acme-org/greeter`` (from ``tests/fixtures/repo_pyapp``) and ``smallTechOrg/app``, connections ``acme →
    acme-org`` and ``smalltech → smallTechOrg``, and settings wired like R3-C's ``fake_exchange`` (the signer is
    the issuer, so ``/oauth2/token`` reaches the exchange). Identities: ``signer.mint_identity(...)``."""
    from types import SimpleNamespace

    from code0.config import reset_settings
    from code0.github import access

    exchange = _load_fixture("fake_zer0_exchange.py", "code0_tests_fake_zer0_exchange").FakeZer0Exchange(
        client_id="code0", client_secret=EXCHANGE_SECRET, github=fake_github, signer=signer)
    signer.exchange = exchange
    exchange.connected.update({"acme": "acme-org", "smalltech": "smallTechOrg"})
    fake_github.seed_repo(ACME_REPO, FIXTURES / "repo_pyapp")
    fake_github.seed_repo(OTHER_REPO, FIXTURES / "repo_pyapp")
    fake_github.exchange = exchange
    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", EXCHANGE_SECRET)
    reset_settings()
    access.reset_caches()
    try:
        yield SimpleNamespace(github=fake_github, exchange=exchange, signer=signer, repo=ACME_REPO,
                              other_repo=OTHER_REPO)
    finally:
        access.set_access(None)
        access.reset_caches()
        reset_settings()


def _load_fixture(filename: str, name: str):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]
