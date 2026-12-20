"""R1-D — the OIDC redirect_uri is always ``CODE0_PUBLIC_URL`` + /auth/zer0/callback (the custom domain in
production), in both the authorize URL and the token exchange (spec/architecture.md → "Custom domain")."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from code0.auth.oidc import LoginState, OidcClient

EXPECTED = "https://code0.smalltech.in/auth/zer0/callback"


@pytest.fixture
def prod_oidc(fake_issuer, monkeypatch):
    from code0.config import get_settings, reset_settings

    monkeypatch.setenv("CODE0_ENV", "production")
    monkeypatch.setenv("CODE0_PUBLIC_URL", "https://code0.smalltech.in")
    monkeypatch.setenv("CODE0_INTERNAL_URL", "https://code0-870371939888.us-central1.run.app")
    monkeypatch.setenv("CODE0_DEMOS_URL", "https://code0-demos-870371939888.us-central1.run.app")
    reset_settings()
    yield OidcClient(get_settings())
    reset_settings()


async def test_authorize_url_redirect_uri_is_the_custom_domain(prod_oidc):
    q = parse_qs(urlsplit(await prod_oidc.authorize_url(LoginState.new("/"))).query)
    assert q["redirect_uri"] == [EXPECTED]


async def test_token_exchange_redirect_uri_is_the_custom_domain(fake_issuer, prod_oidc):
    from code0.auth.oidc import OidcError

    with pytest.raises(OidcError):          # the fake refuses an unknown code; the request form is the test
        await prod_oidc.exchange_code("c", "v")
    assert [r["form"]["redirect_uri"] for r in fake_issuer.token_requests] == [EXPECTED]
