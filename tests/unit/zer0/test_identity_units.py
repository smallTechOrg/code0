"""Slice 4F — unit pieces of the Zer0 MCP surface: role mapping, the jti replay cache, the early
refusals of ``verify_identity``, the tools' argument checks, the bearer check and ``mount``."""

from __future__ import annotations

import pytest

from code0.db.models import Role
from code0.zer0 import identity, server, tools


@pytest.mark.parametrize("roles,expected", [
    (["viewer"], Role.viewer), (["editor"], Role.editor), (["admin"], Role.admin),
    (["viewer", "admin"], Role.viewer),      # roles[0], never the highest of a list
    (["owner"], None), ([], None), (None, None), ("editor", None), ([1], None), (["Editor"], None),
])
def test_first_role(roles, expected):
    assert identity.first_role(roles) == expected


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_replay_cache_refuses_a_jti_within_the_ttl_and_forgets_it_after():
    clock = Clock()
    cache = identity.ReplayCache(ttl_s=600, clock=clock)
    assert cache.accept("j1") is True
    assert cache.accept("j1") is False
    assert cache.accept("j2") is True
    clock.now += 599
    assert cache.accept("j1") is False
    clock.now += 2
    assert cache.accept("j1") is True           # expired → a new acceptance
    assert len(cache) == 1                       # j2 expired and was purged


def test_replay_cache_is_bounded():
    clock = Clock()
    cache = identity.ReplayCache(ttl_s=600, max_entries=3, clock=clock)
    for j in ("a", "b", "c"):
        assert cache.accept(j)
    clock.now += 1
    assert cache.accept("d") is True             # full of live entries: the oldest goes
    assert len(cache) == 3
    assert cache.accept("d") is False


def test_replay_ttl_outlives_any_token():
    assert identity.REPLAY_TTL_S > identity.MAX_LIFETIME_S + identity.LEEWAY_S


async def test_no_issuer_is_refused_before_anything_else(settings):
    assert settings.zer0_issuer is None
    for header in (None, "", "a.b.c"):
        with pytest.raises(identity.IdentityRefused) as exc:
            await identity.verify_identity(header, settings, None)
        assert (exc.value.reason, exc.value.decision) == (identity.NO_ISSUER, "no_issuer")


async def test_missing_header_is_refused_without_any_fetch(settings, monkeypatch):
    from code0.auth.oidc import OidcClient

    monkeypatch.setenv("CODE0_ZER0_ISSUER", "http://127.0.0.1:9")   # nothing listens there
    from code0.config import get_settings, reset_settings

    reset_settings()
    s = get_settings()
    for header in (None, "", "   "):
        with pytest.raises(identity.IdentityRefused) as exc:
            await identity.verify_identity(header, s, OidcClient(s))
        assert (exc.value.reason, exc.value.decision) == (identity.MISSING, "missing")


@pytest.mark.parametrize("status,mine,limit,expected", [
    (None, None, None, ("all", False, 20)),
    ("active", True, 1, ("active", True, 1)),
    ("failed", False, 20, ("failed", False, 20)),
    ("all", False, 50, ("all", False, 50)),
])
def test_list_args_ok(status, mine, limit, expected):
    assert tools._check_list_args(status, mine, limit) == expected


@pytest.mark.parametrize("status,mine,limit", [
    ("done", None, None), (1, None, None), (None, "true", None), (None, 1, None),
    (None, None, 0), (None, None, 51), (None, None, 2.5), (None, None, True), (None, None, "3"),
])
def test_list_args_refused(status, mine, limit):
    with pytest.raises(tools._Refused):
        tools._check_list_args(status, mine, limit)


def test_start_args():
    assert tools._check_start_args("  " + "x" * 10 + "  ", None) == ("x" * 10, "phase1")
    assert tools._check_start_args("x" * 4000, "full") == ("x" * 4000, "full")
    for idea, scope in (("x" * 9, None), ("x" * 4001, None), (None, None), (["an idea"], None),
                        ("x" * 20, "Full"), ("x" * 20, 1)):
        with pytest.raises(tools._Refused):
            tools._check_start_args(idea, scope)


@pytest.mark.parametrize("header,ok", [
    ("Bearer s3cret-token", True), ("bearer s3cret-token", True), ("Bearer  s3cret-token ", True),
    ("Bearer s3cret-tokeN", False), ("Bearer s3cret", False), ("Basic s3cret-token", False),
    ("s3cret-token", False), ("Bearer", False), ("", False), (None, False),
])
def test_bearer_ok(header, ok):
    assert server.bearer_ok(header, "s3cret-token") is ok


def test_mount_without_token_adds_no_route(settings):
    from fastapi import FastAPI

    app = FastAPI()
    server.mount(app)
    assert not any(getattr(r, "path", None) == server.MCP_PATH for r in app.router.routes)


def test_mount_with_token_adds_mcp(monkeypatch):
    from fastapi import FastAPI

    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_MCP_TOKEN", "t" * 32)
    reset_settings()
    app = FastAPI()
    server.mount(app)
    assert [r.path for r in app.router.routes if getattr(r, "path", None) == "/mcp"] == ["/mcp"]
    assert isinstance(app.state.zer0_mcp, server.McpRuntime)


def test_result_shapes():
    ok = tools.ok_result("One sentence.", [{"id": "b_1"}], {"builds": [{"id": "b_1"}]})
    assert ok.is_error is not True and ok.structured_content == {"builds": [{"id": "b_1"}]}
    assert ok.content[0].text.startswith("One sentence.\n\n[")
    err = tools.error_result("Nope.")
    assert err.is_error is True and err.content[0].text == "Nope." and err.structured_content is None
