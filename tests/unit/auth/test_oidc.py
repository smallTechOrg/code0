"""Unit tests for code0.auth.oidc — helpers, login-state cookie, ID-token verification vs the fake issuer."""

from __future__ import annotations

import base64
import hashlib
import time

import pytest

from code0.auth import oidc
from code0.auth.oidc import LoginState, OidcClient, OidcError
from code0.db.models import Role


# ---- helpers ------------------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("/b/123?tab=x", "/b/123?tab=x"),
    ("/", "/"),
    (None, "/"),
    ("", "/"),
    ("//evil.example/x", "/"),
    ("/\\evil.example", "/"),
    ("https://evil.example/", "/"),
    ("javascript:alert(1)", "/"),
    ("evil.example", "/"),
    ("/ok\r\nSet-Cookie: x=1", "/"),
])
def test_safe_next_only_allows_local_paths(value, expected):
    assert oidc.safe_next(value) == expected


def test_code_challenge_is_s256_base64url_without_padding():
    verifier = "a" * 64
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert oidc.code_challenge(verifier) == expected
    assert "=" not in oidc.code_challenge(verifier)


@pytest.mark.parametrize("roles,expected", [
    (["editor"], Role.editor),
    (["viewer"], Role.viewer),
    (["viewer", "admin"], Role.admin),
    (["superuser", "viewer"], Role.viewer),  # unknown ignored, least privilege
    (["superuser"], None),
    ([], None),
    (None, None),
    ("editor", None),  # not a list
])
def test_map_role(roles, expected):
    assert oidc.map_role(roles) == expected


def test_login_state_roundtrip_and_tamper(settings):
    ls = LoginState.new("/b/1")
    cookie = oidc.dump_login_state(settings, ls)
    assert oidc.load_login_state(settings, cookie) == ls
    with pytest.raises(OidcError) as exc:
        oidc.load_login_state(settings, cookie[:-2] + ("AA" if not cookie.endswith("AA") else "BB"))
    assert exc.value.decision == "bad_login_state"
    with pytest.raises(OidcError):
        oidc.load_login_state(settings, None)


def test_login_state_new_sanitises_next():
    assert LoginState.new("https://evil.example").next == "/"
    a, b = LoginState.new("/"), LoginState.new("/")
    assert a.state != b.state and a.nonce != b.nonce and a.verifier != b.verifier
    assert len(a.verifier) >= 43  # RFC 7636 minimum


def test_login_state_expires(settings, monkeypatch):
    cookie = oidc.dump_login_state(settings, LoginState.new("/"))
    monkeypatch.setattr(oidc, "LOGIN_MAX_AGE", -1)
    with pytest.raises(OidcError) as exc:
        oidc.load_login_state(settings, cookie)
    assert exc.value.reason == oidc.EXPIRED


def test_check_state():
    ls = LoginState.new("/")
    oidc.check_state(ls, ls.state)
    for bad in ("", None, ls.state + "x"):
        with pytest.raises(OidcError) as exc:
            oidc.check_state(ls, bad)
        assert exc.value.decision == "state_mismatch"


def test_is_configured_needs_issuer_and_secret(settings, monkeypatch):
    from code0.config import get_settings, reset_settings

    assert not oidc.is_configured(settings)
    monkeypatch.setenv("CODE0_ZER0_ISSUER", "http://127.0.0.1:9")
    reset_settings()
    assert not oidc.is_configured(get_settings())  # no client secret yet
    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", "s")
    reset_settings()
    assert oidc.is_configured(get_settings())


# ---- ID token verification against the real local fake issuer ----------------------------------

@pytest.fixture
def client(fake_issuer):
    from code0.config import get_settings

    return OidcClient(get_settings())


async def test_valid_token_verifies(fake_issuer, client):
    ident = await client.verify_id_token(fake_issuer.mint(nonce="n1"), "n1")
    assert ident.sub == fake_issuer.subject
    assert ident.tenant == "smalltech"
    assert ident.role is Role.editor
    assert ident.email == "ana@smalltech.in" and ident.name == "Ana Rao"
    assert ident.picture == "https://example.test/ana.png"


@pytest.mark.parametrize("overrides,decision,reason_part", [
    ({"aud": "sales0"}, "wrong_aud", "not issued for code0"),
    ({"iss": "https://evil.example"}, "wrong_iss", "unexpected issuer"),
    ({"exp": int(time.time()) - 120, "iat": int(time.time()) - 500}, "expired", "expired"),
    ({"tenant": "Acme"}, "bad_tenant", "could not be verified"),
    ({"tenant": "a"}, "bad_tenant", "could not be verified"),
    ({"tenant": "x" * 32}, "bad_tenant", "could not be verified"),
    ({"tenant": 7}, "bad_tenant", "could not be verified"),
    ({"tenant": ["acme"]}, "bad_tenant", "could not be verified"),
    ({"tenant": None}, "bad_tenant", "could not be verified"),
    ({"tenant": "acme", "roles": []}, "no_role", "don't have access to code0 in acme"),
    ({"roles": None}, "no_role", "Ask a Zer0 admin"),
    ({"roles": ["superuser"]}, "no_role", "Ask a Zer0 admin"),
    ({"typ": "something-else"}, "wrong_typ", "could not be verified"),
    ({"typ": "zer0-identity"}, "wrong_typ", "could not be verified"),
    ({"aud": ["code0", "other"]}, "wrong_aud", "not issued for code0"),
    ({"nonce": "other"}, "nonce_mismatch", "expired"),
    ({"nonce": None}, "nonce_mismatch", "expired"),
    ({"exp": None}, None, "could not be verified"),
])
async def test_refusals(fake_issuer, client, overrides, decision, reason_part):
    token = fake_issuer.mint(**({"nonce": "n1"} | overrides))
    with pytest.raises(OidcError) as exc:
        await client.verify_id_token(token, "n1")
    if decision:
        assert exc.value.decision == decision
    assert reason_part.lower() in exc.value.reason.lower()


async def test_other_tenant_is_accepted(fake_issuer, client):
    ident = await client.verify_id_token(fake_issuer.mint(nonce="n1", tenant="acme"), "n1")
    assert ident.tenant == "acme" and ident.role is Role.editor


async def test_clock_skew_within_60s_is_accepted(fake_issuer, client):
    now = int(time.time())
    ident = await client.verify_id_token(fake_issuer.mint(nonce="n", exp=now - 30, iat=now - 330), "n")
    assert ident.role is Role.editor


async def test_bad_signature_refused(fake_issuer, client):
    fake_issuer.sign_with_other_key = True
    with pytest.raises(OidcError) as exc:
        await client.verify_id_token(fake_issuer.mint(nonce="n"), "n")
    assert exc.value.decision == "bad_signature"


async def test_unknown_kid_refetches_jwks_exactly_once(fake_issuer, client):
    await client.verify_id_token(fake_issuer.mint(nonce="n"), "n")
    assert fake_issuer.jwks_fetches == 1
    await client.verify_id_token(fake_issuer.mint(nonce="n"), "n")
    assert fake_issuer.jwks_fetches == 1  # cached
    fake_issuer.rotate_key()
    ident = await client.verify_id_token(fake_issuer.mint(nonce="n"), "n")
    assert ident.sub == fake_issuer.subject
    assert fake_issuer.jwks_fetches == 2  # exactly one refetch


async def test_kid_unknown_even_after_refetch_refused(fake_issuer, client):
    import jwt as pyjwt

    token = pyjwt.encode({"sub": "x"}, fake_issuer.key, algorithm="RS256", headers={"kid": "nope"})
    with pytest.raises(OidcError) as exc:
        await client.verify_id_token(token, "n")
    assert exc.value.decision == "unknown_kid"
    assert fake_issuer.jwks_fetches == 2


async def test_malformed_token_refused(fake_issuer, client):
    with pytest.raises(OidcError) as exc:
        await client.verify_id_token("not-a-jwt", "n")
    assert exc.value.decision == "malformed_token"


async def test_discovery_down_is_unavailable(fake_issuer, client):
    fake_issuer.discovery_down = True
    with pytest.raises(OidcError) as exc:
        await client.discovery()
    assert exc.value.reason == oidc.UNAVAILABLE


async def test_discovery_is_cached(fake_issuer, client):
    await client.discovery()
    await client.discovery()
    assert fake_issuer.discovery_fetches == 1


async def test_authorize_url_carries_pkce_and_no_tenant(fake_issuer, client):
    from urllib.parse import parse_qs, urlsplit

    ls = LoginState.new("/")
    q = {k: v[0] for k, v in parse_qs(urlsplit(await client.authorize_url(ls)).query).items()}
    assert q["response_type"] == "code" and q["client_id"] == "code0"
    assert q["scope"] == "openid email profile"
    assert q["state"] == ls.state and q["nonce"] == ls.nonce
    assert q["code_challenge_method"] == "S256"
    assert q["code_challenge"] == oidc.code_challenge(ls.verifier)
    assert "tenant" not in q
    assert q["redirect_uri"] == "http://localhost:8001/auth/zer0/callback"


async def test_exchange_code_failure_is_refused(fake_issuer, client):
    fake_issuer.token_status = 400
    with pytest.raises(OidcError) as exc:
        await client.exchange_code("c", "v")
    assert exc.value.decision == "code_exchange_400"
    assert exc.value.reason == oidc.EXPIRED


@pytest.mark.parametrize("issuer_value", [None, "https://evil.example"])
async def test_discovery_issuer_is_required_and_must_match(fake_issuer, client, issuer_value):
    """A discovery doc without ``issuer`` used to be accepted (it defaulted to ours)."""
    fake_issuer.discovery_overrides = {"issuer": issuer_value}
    with pytest.raises(OidcError) as exc:
        await client.discovery()
    assert exc.value.reason == oidc.UNAVAILABLE and exc.value.decision.startswith("discovery_failed")


async def test_malformed_jwk_is_a_plain_refusal(fake_issuer, client):
    """A JWK with our kid but broken key material: OidcError("bad_jwk"), not a 500."""
    fake_issuer.jwks_override = {"keys": [{"kid": fake_issuer.kid, "kty": "RSA", "n": "!!", "e": "AQAB"}]}
    with pytest.raises(OidcError) as exc:
        await client.verify_id_token(fake_issuer.mint(nonce="n"), "n")
    assert exc.value.decision == "bad_jwk"
    assert "could not be verified" in exc.value.reason


@pytest.mark.parametrize("body", [b"[]", b"null", b'"a string"', b"42", b'[{"issuer": "x"}]'])
async def test_malformed_discovery_document_is_unavailable(settings, monkeypatch, body):
    """A discovery body that is valid JSON but not an object (4F audit): the same plain
    "sign-in unavailable" OidcError as a missing field — never an AttributeError/TypeError 500."""
    import httpx

    from code0.config import get_settings, reset_settings

    monkeypatch.setenv("CODE0_ZER0_ISSUER", "https://issuer.example")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    client = OidcClient(get_settings(), transport=httpx.MockTransport(handler))
    with pytest.raises(OidcError) as exc:
        await client.discovery()
    assert exc.value.reason == oidc.UNAVAILABLE
    assert exc.value.decision in ("discovery_failed:AttributeError", "discovery_failed:TypeError")


async def test_discovery_type_error_is_unavailable(settings, monkeypatch):
    """A TypeError while reading the document (e.g. a JSON decoder handed an odd body) degrades the
    same way."""
    import httpx

    from code0.config import get_settings, reset_settings

    monkeypatch.setenv("CODE0_ZER0_ISSUER", "https://issuer.example")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{}")

    def bad_json(self, **kw):
        raise TypeError("unhashable")

    monkeypatch.setattr(httpx.Response, "json", bad_json)
    client = OidcClient(get_settings(), transport=httpx.MockTransport(handler))
    with pytest.raises(OidcError) as exc:
        await client.discovery()
    assert exc.value.reason == oidc.UNAVAILABLE
    assert exc.value.decision == "discovery_failed:TypeError"
