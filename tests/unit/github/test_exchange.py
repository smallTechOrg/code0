"""R3-C required tests 1-2: the Zer0 token-exchange wire format and its error mapping."""

from __future__ import annotations

import base64
import logging
from urllib.parse import quote

import httpx
import pytest

from code0.config import get_settings
from code0.github import exchange as exchange_mod
from code0.github.exchange import (
    BorrowedToken, Delegation, GitHubAccessError, Zer0Exchange, TYPE_ACCESS_TOKEN, TYPE_DELEGATION,
)


@pytest.fixture(autouse=True)
def _no_tokens_in_logs(caplog):
    caplog.set_level(logging.DEBUG)
    yield
    blob = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
    assert "z0d_" not in blob and "ghs_" not in blob


@pytest.fixture
def ex(fake_exchange):
    fake_exchange.connected["acme"] = "acme-org"
    return Zer0Exchange(get_settings())


def _delegation(fake_exchange, tenant="acme", sub="u1"):
    return fake_exchange.make_delegation(tenant, sub)


def test_borrow_wire_format(ex, fake_exchange):
    z0d = _delegation(fake_exchange)
    got = ex.borrow(z0d, ["github:code.write", "github:read"])
    assert isinstance(got, BorrowedToken) and got.account == "acme-org"
    assert got.token.startswith("ghs_fake_acme_")
    assert got.scopes == ("github:code.write", "github:read")
    (req,) = fake_exchange.requests
    assert req["kind"] == "github" and req["subject_kind"] == "delegation" and req["tenant"] == "acme"
    assert req["params"] == {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token_type": TYPE_DELEGATION, "requested_token_type": TYPE_ACCESS_TOKEN,
        "audience": "github", "scope": "github:code.write github:read"}
    assert req["form_keys"] == ["audience", "grant_type", "requested_token_type", "scope",
                                "subject_token", "subject_token_type"]
    assert req["query"] == ""                                   # parameters only in the body
    assert req["content_type"].startswith("application/x-www-form-urlencoded")
    secret = get_settings().zer0_client_secret.get_secret_value()
    assert req["basic"] == f"{quote('code0', safe='')}:{quote(secret, safe='')}"


def test_delegate_wire_format_and_client_secret_is_urlencoded(fake_exchange, monkeypatch):
    from code0.config import reset_settings

    fake_exchange.client_secret = "se:cr et/+%"                # characters that need url-encoding
    fake_exchange.issuer.client_secret = "se:cr et/+%"
    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", "se:cr et/+%")
    reset_settings()
    token = fake_exchange.issuer.mint(nonce="n-1")
    d = Zer0Exchange(get_settings()).delegate(token, tenant="smalltech", sub="s")
    assert isinstance(d, Delegation) and d.token.startswith("z0d_")
    (req,) = fake_exchange.requests
    assert req["kind"] == "delegation" and req["subject_kind"] == "jwt"
    assert req["params"] == {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "requested_token_type": TYPE_DELEGATION}
    assert req["basic"] == "code0:" + quote("se:cr et/+%", safe="")
    raw = base64.b64decode(fake_exchange.issuer.exchange_requests[0]["authorization"][6:]).decode()
    assert raw == req["basic"]


def test_reprs_never_contain_a_token(ex, fake_exchange):
    got = ex.borrow(_delegation(fake_exchange), ["github:read"])
    d = Delegation(token="z0d_secret_value", expires_at=got.expires_at)
    for obj in (got, d, ex):
        for text in (repr(obj), str(obj)):
            assert got.token not in text and "z0d_secret_value" not in text
            assert get_settings().zer0_client_secret.get_secret_value() not in text


def _err(ex, fake_exchange, scopes=("github:read",), sub="u1", tenant="acme"):
    with pytest.raises(GitHubAccessError) as info:
        ex.borrow(fake_exchange.make_delegation(tenant, sub), list(scopes))
    return info.value


def test_invalid_grant_is_no_delegation(ex, fake_exchange):
    with pytest.raises(GitHubAccessError) as info:
        ex.borrow("z0d_never_issued", ["github:read"])
    assert info.value.reason == "no_delegation" and info.value.status == 409
    assert info.value.message == "Sign out and sign in again so code0 can use GitHub for you."


def test_invalid_target_is_not_connected_with_zer0s_sentence(ex, fake_exchange):
    e = _err(ex, fake_exchange, tenant="beta")
    assert e.reason == "not_connected" and e.status == 409
    assert "GitHub is not connected for beta" in e.zer0_message
    fake_exchange.link_enabled["acme"] = False
    e = _err(ex, fake_exchange)
    assert e.reason == "not_connected" and "enable the agent link" in e.zer0_message


def test_invalid_scope(ex, fake_exchange):
    fake_exchange.link_scopes["acme"] = {"github:read"}
    e = _err(ex, fake_exchange, scopes=["github:code.write"])
    assert e.reason == "scope" and "Scope github:code.write is not allowed" in e.zer0_message
    fake_exchange.link_scopes.pop("acme")
    fake_exchange.roles[("acme", "viewer1")] = "viewer"
    e = _err(ex, fake_exchange, scopes=["github:code.write"], sub="viewer1")
    assert e.reason == "scope" and "can only read" in e.zer0_message


@pytest.mark.parametrize("how", ["temporarily_unavailable", "http500", "redirect"])
def test_unavailable_mappings(ex, fake_exchange, how):
    if how == "temporarily_unavailable":
        fake_exchange.fail_next(1, "temporarily_unavailable", 400)
    elif how == "http500":
        fake_exchange.fail_next(1, "server_error", 500)
    else:
        fake_exchange.fail_next(1, "moved", 307)
    e = _err(ex, fake_exchange)
    assert e.reason == "unavailable" and e.status == 503
    assert e.message == "GitHub or Zer0 is unavailable right now. Try again in a minute."


def test_timeout_is_unavailable(ex, fake_exchange, monkeypatch):
    monkeypatch.setattr(exchange_mod, "TIMEOUT", 0.5)
    fake_exchange.delay_s = 1.5
    e = _err(ex, fake_exchange)
    assert e.reason == "unavailable" and e.status == 503


def test_invalid_client_is_refused_and_logged_at_error(ex, fake_exchange, caplog):
    fake_exchange.client_secret = "someone-elses-secret"
    e = _err(ex, fake_exchange)
    assert e.reason == "refused" and e.status == 409
    assert e.message == "code0 couldn't get GitHub access for you."
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert [r.getMessage() for r in errors] == ["zer0_exchange_unauthorized"]


def test_other_400s_are_refused(ex, fake_exchange):
    fake_exchange.fail_next(1, "invalid_request", 400)
    assert _err(ex, fake_exchange).reason == "refused"


@pytest.mark.parametrize("account", [None, "bad org!", "-leading", ""])
def test_a_200_without_a_valid_github_account_is_refused(ex, fake_exchange, account):
    fake_exchange.next_account(account)
    e = _err(ex, fake_exchange)
    assert e.reason == "refused"


def test_not_configured_without_issuer_or_secret(monkeypatch):
    from code0.config import reset_settings

    reset_settings()
    with pytest.raises(GitHubAccessError) as info:
        Zer0Exchange(get_settings()).borrow("z0d_x", ["github:read"])
    assert info.value.reason == "not_configured"
    assert info.value.message == "GitHub via Zer0 isn't set up for this code0 yet."


def test_discovery_failure_is_unavailable(ex, fake_exchange):
    fake_exchange.issuer.discovery_down = True
    e = _err(ex, fake_exchange)
    assert e.reason == "unavailable"


def test_discovery_is_cached_and_the_response_is_size_capped(fake_exchange):
    fake_exchange.connected["acme"] = "acme-org"
    ex = Zer0Exchange(get_settings())
    ex.borrow(fake_exchange.make_delegation("acme", "u"), ["github:read"])
    ex.borrow(fake_exchange.make_delegation("acme", "u"), ["github:read"])
    assert fake_exchange.issuer.discovery_fetches == 1

    def huge(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json={"issuer": get_settings().zer0_issuer,
                                             "token_endpoint": "http://zer0.test/oauth2/token"})
        return httpx.Response(200, content=b"x" * (70 * 1024))

    big = Zer0Exchange(get_settings(), transport=httpx.MockTransport(huge))
    with pytest.raises(GitHubAccessError) as info:
        big.borrow("z0d_x", ["github:read"])
    assert info.value.reason == "refused"


def test_zer0_message_is_cleaned_and_capped(ex, fake_exchange):
    fake_exchange.fail_next(1, "invalid_target", 400)
    e = _err(ex, fake_exchange)
    assert e.zer0_message == "Forced failure: invalid_target."
    assert exchange_mod.clean_message("a\x00b\nc" + "x" * 400) == "a b c" + "x" * 295
    assert exchange_mod.clean_message(5) is None and exchange_mod.clean_message("  ") is None


def test_authorization_code_requests_are_not_the_exchange(fake_exchange):
    status, body, _ = fake_exchange.handle_token(
        "Basic " + base64.b64encode(f"code0:{fake_exchange.client_secret}".encode()).decode(),
        {"grant_type": "authorization_code"})
    assert status == 400 and body["error"] == "unsupported_grant_type"
