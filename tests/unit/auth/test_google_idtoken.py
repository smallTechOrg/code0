"""Slice 5D — internal-caller auth with Google ID tokens (spec/api.md → "Phase 5 — internal callers",
spec/architecture.md → "Demos on their own origin") and the demos service's metadata-server token
provider (``demos.source.MetadataIdTokenProvider``), against ``tests/fixtures/fake_google_oidc.py``."""

from __future__ import annotations

import importlib.util
import logging
import sys
import time
from pathlib import Path

import pytest

from code0.errors import AppError

_PATH = Path(__file__).resolve().parents[2] / "fixtures" / "fake_google_oidc.py"
AUD = "http://testserver"


def _fake_module():
    name = "code0_tests_fake_google_oidc"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, _PATH)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


G = _fake_module()


@pytest.fixture
def google():
    from code0.auth import google_idtoken

    google_idtoken.reset_key_cache()
    fake = G.FakeGoogleOidc().start()
    try:
        yield fake
    finally:
        fake.stop()
        google_idtoken.reset_key_cache()


@pytest.fixture
def clock(monkeypatch):
    """A controllable monotonic clock for the key cache (1 h) and the unknown-kid refetch (10 s)."""
    from code0.auth import google_idtoken

    now = [time.monotonic()]
    monkeypatch.setattr(google_idtoken, "_clock", lambda: now[0])

    def advance(seconds: float) -> None:
        now[0] += seconds

    return advance


def make_settings(google, **overrides):
    from code0.config import get_settings

    base = {"env": "production", "internal_url": AUD, "google_certs_url": google.certs_url,
            "demos_sa_email": G.DEMOS_SA, "scheduler_sa_email": G.SCHEDULER_SA}
    return get_settings().model_copy(update={**base, **overrides})


def verify(token, role, settings):
    from code0.auth.google_idtoken import verify_internal_caller

    return verify_internal_caller(f"Bearer {token}" if token is not None else None, role, settings)


def assert_refused(token, role, settings):
    with pytest.raises(AppError) as err:
        verify(token, role, settings)
    assert (err.value.status, err.value.code, err.value.message) == (401, "unauthenticated",
                                                                     "Not allowed.")
    assert err.value.detail in (None, {})


# ---- verify_internal_caller: the Google branch ------------------------------------------------------

def test_a_valid_demos_token_is_accepted(google, caplog):
    s = make_settings(google)
    token = google.mint(G.DEMOS_SA, AUD)
    with caplog.at_level(logging.INFO, logger="code0.auth"):
        caller = verify(token, "demos", s)
    assert (caller.role, caller.email) == ("demos", G.DEMOS_SA)
    ok = [r for r in caplog.records if r.message == "internal_auth"]
    assert ok and ok[-1].decision == "ok" and ok[-1].email == G.DEMOS_SA
    assert token not in caplog.text


def test_a_valid_scheduler_token_is_accepted_for_the_scheduler_role(google):
    s = make_settings(google)
    caller = verify(google.mint(G.SCHEDULER_SA, AUD), "scheduler", s)
    assert (caller.role, caller.email) == ("scheduler", G.SCHEDULER_SA)


def test_both_google_issuer_spellings_are_accepted(google):
    s = make_settings(google)
    assert verify(google.mint(G.DEMOS_SA, AUD, iss="accounts.google.com"), "demos", s).email == G.DEMOS_SA


@pytest.mark.parametrize("case", [
    "wrong_aud", "aud_list", "aud_with_slash", "wrong_iss", "expired", "iat_future", "no_exp",
    "email_unverified", "email_verified_missing", "email_verified_string", "other_sa", "no_email",
])
def test_bad_claims_are_refused_without_saying_why(google, case, caplog):
    s = make_settings(google)
    now = int(time.time())
    claims = {
        "wrong_aud": {"aud": "https://other.example"},
        "aud_list": {"aud": [AUD, "https://other.example"]},
        "aud_with_slash": {"aud": AUD + "/"},
        "wrong_iss": {"iss": "https://evil.example"},
        "expired": {"iat": now - 7200, "exp": now - 120},
        "iat_future": {"iat": now + 600, "exp": now + 4200},
        "no_exp": {"exp": None},
        "email_unverified": {"email_verified": False},
        "email_verified_missing": {"email_verified": None},
        "email_verified_string": {"email_verified": "true"},
        "other_sa": {"email": "someone-else@ai-agent-boilerplate0.iam.gserviceaccount.com"},
        "no_email": {"email": None},
    }[case]
    email = claims.pop("email", G.DEMOS_SA)
    aud = claims.pop("aud", AUD)
    token = google.mint(email, aud, **claims)
    with caplog.at_level(logging.INFO, logger="code0.auth"):
        assert_refused(token, "demos", s)
    assert token not in caplog.text
    refused = [r for r in caplog.records if r.message == "internal_auth"]
    assert refused and refused[-1].decision == "refused"


def test_exp_within_the_60s_leeway_is_still_accepted(google):
    s = make_settings(google)
    now = int(time.time())
    assert verify(google.mint(G.DEMOS_SA, AUD, iat=now - 3600, exp=now - 30), "demos", s)


def test_a_bad_signature_is_refused(google):
    s = make_settings(google)
    google.sign_with_other_key = True
    assert_refused(google.mint(G.DEMOS_SA, AUD), "demos", s)


@pytest.mark.parametrize("token", ["", "not-a-jwt", "a.b.c", "x" * 50])
def test_garbage_tokens_are_refused_without_fetching_keys(google, token):
    s = make_settings(google)
    if token:
        assert_refused(token, "demos", s)
    from code0.auth.google_idtoken import verify_internal_caller

    for header in (None, "", "Bearer", "Basic abc", "Bearer   "):
        with pytest.raises(AppError):
            verify_internal_caller(header, "demos", s)
    assert google.certs_fetches == 0


def test_an_hs256_or_unsigned_token_is_refused(google):
    import jwt as pyjwt

    s = make_settings(google)
    now = int(time.time())
    claims = {"iss": G.GOOGLE_ISSUER, "aud": AUD, "email": G.DEMOS_SA, "email_verified": True,
              "iat": now, "exp": now + 600}
    hs = pyjwt.encode(claims, "k" * 32, algorithm="HS256", headers={"kid": google.kid})
    none = pyjwt.encode(claims, None, algorithm="none", headers={"kid": google.kid})
    assert_refused(hs, "demos", s)
    assert_refused(none, "demos", s)


def test_a_token_of_one_role_is_refused_for_the_other(google):
    s = make_settings(google)
    assert_refused(google.mint(G.SCHEDULER_SA, AUD), "demos", s)      # scheduler token on /internal/demos
    assert_refused(google.mint(G.DEMOS_SA, AUD), "scheduler", s)      # demos token on /internal/tick


def test_an_unset_role_email_refuses_every_google_token_without_fetching(google):
    s = make_settings(google, demos_sa_email=None, scheduler_sa_email=None)
    assert_refused(google.mint(G.DEMOS_SA, AUD), "demos", s)
    assert_refused(google.mint(G.SCHEDULER_SA, AUD), "scheduler", s)
    assert google.certs_fetches == 0


def test_aud_must_equal_the_internal_url_exactly(google):
    s = make_settings(google, internal_url="https://code0-870371939888.us-central1.run.app")
    assert_refused(google.mint(G.DEMOS_SA, AUD), "demos", s)
    good = google.mint(G.DEMOS_SA, "https://code0-870371939888.us-central1.run.app")
    assert verify(good, "demos", s).email == G.DEMOS_SA


def test_keys_are_cached_and_an_unknown_kid_refetches_once_per_10s(google, clock):
    s = make_settings(google)
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)
    assert google.certs_fetches == 1                                   # cached

    google.rotate_key()
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)           # unknown kid → one refetch
    assert google.certs_fetches == 2

    clock(3)
    assert_refused(google.mint(G.DEMOS_SA, AUD, kid="g_unknown1"), "demos", s)
    assert google.certs_fetches == 2                                   # second unknown kid < 10 s: no refetch
    assert_refused(google.mint(G.DEMOS_SA, AUD, kid="g_unknown2"), "demos", s)
    assert google.certs_fetches == 2

    clock(11)
    google.rotate_key()
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)           # ≥ 10 s later: refetch allowed
    assert google.certs_fetches == 3

    clock(3601)                                                        # the cache lives ≤ 1 h
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)
    assert google.certs_fetches == 4


def test_unreachable_certs_refuse_with_401_not_500(google):
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    s = make_settings(google, google_certs_url=f"http://127.0.0.1:{port}/certs")
    assert_refused(google.mint(G.DEMOS_SA, AUD), "demos", s)


def test_a_failed_certs_fetch_is_not_retried_for_10s(google, clock, monkeypatch):
    """The check is sync: during an outage, calls must not each block on the fetch timeout."""
    from code0.auth import google_idtoken

    s = make_settings(google)
    calls = []
    real = google_idtoken._KeyCache._fetch_now

    def failing(self, url):
        calls.append(url)
        raise google_idtoken.httpx.ConnectError("down")

    monkeypatch.setattr(google_idtoken._KeyCache, "_fetch_now", failing)
    assert_refused(google.mint(G.DEMOS_SA, AUD), "demos", s)
    assert_refused(google.mint(G.DEMOS_SA, AUD), "demos", s)
    assert len(calls) == 1                                             # no second fetch within 10 s
    monkeypatch.setattr(google_idtoken._KeyCache, "_fetch_now", real)
    clock(11)
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s).email == G.DEMOS_SA


def test_a_certs_answer_that_is_not_a_jwks_refuses_with_401(google, monkeypatch):
    import httpx as _httpx

    from code0.auth import google_idtoken

    s = make_settings(google)
    for body in ("[]", '{"keys": "nope"}', "not json"):
        google_idtoken.reset_key_cache()

        def fake_get(self, url, _body=body):
            return _httpx.Response(200, text=_body, request=_httpx.Request("GET", url))

        monkeypatch.setattr(_httpx.Client, "get", fake_get)
        assert_refused(google.mint(G.DEMOS_SA, AUD), "demos", s)


# ---- 5E: stale keys while the refetch fails; the throttle survives a failure -----------------------


@pytest.fixture
def certs_500(monkeypatch):
    """``certs_500(True)`` → Google's certs endpoint answers 500 (counted in ``.hits``)."""
    import httpx as _httpx

    real_get = _httpx.Client.get
    state = {"on": False, "hits": 0}

    def get(self, url, *a, **kw):
        if state["on"]:
            state["hits"] += 1
            return _httpx.Response(500, text="backend error", request=_httpx.Request("GET", url))
        return real_get(self, url, *a, **kw)

    monkeypatch.setattr(_httpx.Client, "get", get)

    class Switch:
        def __call__(self, on: bool) -> None:
            state["on"] = on

        @property
        def hits(self) -> int:
            return state["hits"]

    return Switch()


def test_keys_past_their_ttl_are_served_stale_while_the_certs_fail(google, clock, certs_500, caplog):
    from code0.auth import google_idtoken

    s = make_settings(google)
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)            # good keys cached
    certs_500(True)
    clock(google_idtoken.KEYS_TTL_S + 1)                               # TTL over, refetch fails
    with caplog.at_level(logging.WARNING, logger="code0.auth"):
        assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s).email == G.DEMOS_SA
    assert certs_500.hits == 1
    assert any(r.getMessage() == "google_certs_stale" for r in caplog.records)
    # within 10 s of the failure: no new fetch, still the stale keys
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)
    assert certs_500.hits == 1
    clock(23 * 3600)                                                   # still < TTL + 24 h
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)
    assert certs_500.hits == 2                                         # retried after 10 s, failed
    certs_500(False)                                                   # Google is back
    clock(11)
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)
    assert google.certs_fetches == 2                                   # fresh keys again


def test_keys_older_than_ttl_plus_24h_with_failing_certs_are_refused(google, clock, certs_500):
    from code0.auth import google_idtoken

    s = make_settings(google)
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)
    certs_500(True)
    clock(google_idtoken.KEYS_TTL_S + google_idtoken.KEYS_MAX_STALE_S + 1)
    assert_refused(google.mint(G.DEMOS_SA, AUD), "demos", s)
    assert certs_500.hits == 1


def test_stale_keys_still_refuse_an_unknown_kid_and_another_certs_url(google, clock, certs_500):
    from code0.auth import google_idtoken

    s = make_settings(google)
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)
    certs_500(True)
    clock(google_idtoken.KEYS_TTL_S + 1)
    assert_refused(google.mint(G.DEMOS_SA, AUD, kid="g_unknown"), "demos", s)
    other = make_settings(google, google_certs_url=google.url + "/other/certs")
    clock(11)
    assert_refused(google.mint(G.DEMOS_SA, AUD), "demos", other)      # no stale keys for that URL


def test_a_failed_unknown_kid_refetch_is_not_retried_within_10s(google, clock, certs_500):
    s = make_settings(google)
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)
    assert google.certs_fetches == 1
    certs_500(True)
    assert_refused(google.mint(G.DEMOS_SA, AUD, kid="g_new1"), "demos", s)
    assert certs_500.hits == 1                                         # one refetch, it failed
    clock(5)
    assert_refused(google.mint(G.DEMOS_SA, AUD, kid="g_new2"), "demos", s)
    assert_refused(google.mint(G.DEMOS_SA, AUD, kid="g_new3"), "demos", s)
    assert certs_500.hits == 1                                         # throttle kept after the failure
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s)            # the cached kid still works
    clock(6)
    assert_refused(google.mint(G.DEMOS_SA, AUD, kid="g_new4"), "demos", s)
    assert certs_500.hits == 2                                         # ≥ 10 s later: one more try


# ---- the local token ----------------------------------------------------------------------------

def test_the_local_token_is_refused_with_code0_env_production(google):
    from code0.auth.google_idtoken import local_token
    from code0.config import get_settings

    local = get_settings()
    assert local.env == "local"
    token = local_token(local)
    assert verify(token, "demos", local).email == "local-process"
    assert_refused(token, "demos", make_settings(google))
    assert_refused(token, "scheduler", make_settings(google))


def test_google_tokens_also_work_locally(google):
    s = make_settings(google, env="local")
    assert verify(google.mint(G.DEMOS_SA, AUD), "demos", s).email == G.DEMOS_SA


# ---- MetadataIdTokenProvider ------------------------------------------------------------------------

@pytest.fixture
def metadata(google, monkeypatch):
    monkeypatch.setenv("GCE_METADATA_HOST", google.metadata_host)
    return google


async def test_metadata_provider_fetches_a_verifiable_token_and_caches_it(metadata, caplog):
    from code0.demos.source import MetadataIdTokenProvider

    p = MetadataIdTokenProvider(audience=AUD)
    with caplog.at_level(logging.DEBUG):
        t1 = await p.token()
        t2 = await p.token()
    assert t1 == t2
    assert len(metadata.identity_requests) == 1                        # cached until 5 min before exp
    req = metadata.identity_requests[0]
    assert req["flavor"] == "Google"
    assert req["params"] == {"audience": AUD, "format": "full"}
    assert verify(t1, "demos", make_settings(metadata)).email == G.DEMOS_SA
    assert t1 not in caplog.text


async def test_metadata_provider_refetches_a_token_close_to_expiry(metadata):
    from code0.demos.source import MetadataIdTokenProvider

    metadata.token_ttl_s = 200                                         # < the 5-min margin
    p = MetadataIdTokenProvider(audience=AUD)
    await p.token()
    await p.token()
    assert len(metadata.identity_requests) == 2


async def test_metadata_provider_errors_become_demo_source_errors(metadata, monkeypatch):
    import socket

    from code0.demos.source import DemoSourceError, MetadataIdTokenProvider

    metadata.identity_status = 500
    with pytest.raises(DemoSourceError):
        await MetadataIdTokenProvider(audience=AUD).token()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setenv("GCE_METADATA_HOST", f"127.0.0.1:{port}")      # nothing listens
    with pytest.raises(DemoSourceError):
        await MetadataIdTokenProvider(audience=AUD).token()


async def test_metadata_provider_refuses_a_non_jwt_answer(metadata, monkeypatch):
    import httpx

    from code0.demos.source import DemoSourceError, MetadataIdTokenProvider

    def answer(request):
        return httpx.Response(200, text="<html>captive portal</html>")

    p = MetadataIdTokenProvider(audience=AUD, transport=httpx.MockTransport(answer))
    with pytest.raises(DemoSourceError):
        await p.token()


def test_metadata_provider_defaults_to_the_metadata_server(monkeypatch):
    from code0.demos.source import MetadataIdTokenProvider

    monkeypatch.delenv("GCE_METADATA_HOST", raising=False)
    assert MetadataIdTokenProvider(audience=AUD).url == (
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity")
    monkeypatch.setenv("GCE_METADATA_HOST", "127.0.0.1:9")
    assert MetadataIdTokenProvider(audience=AUD).url.startswith("http://127.0.0.1:9/computeMetadata/")
