"""R2-A: tenant slugs, pool names, the owner tenant setting (spec/architecture.md → "Tenants")."""

from __future__ import annotations

import pytest

from code0.config import ConfigError, Settings
from code0.tenancy import OWNER_POOL, owner_tenant, tenant_pool, valid_slug


@pytest.mark.parametrize("slug", ["smalltech", "acme", "a1", "a-b", "0x", "a" + "b" * 30])
def test_valid_slugs(slug):
    assert valid_slug(slug)


@pytest.mark.parametrize("slug", ["a", "a" + "b" * 31, "Acme", "-acme", "acme_x", "acme.x", "acme x",
                                  "", None, 5, b"acme", "acme\n"])
def test_invalid_slugs(slug):
    assert not valid_slug(slug)


def test_a_31_char_slug_is_the_longest():
    assert len("a" + "b" * 30) == 31 and valid_slug("a" + "b" * 30)
    assert not valid_slug("a" * 32)


def test_pool_names():
    assert tenant_pool("acme") == "tenant:acme"
    assert OWNER_POOL == "owner"


def test_bad_owner_tenant_is_a_config_error():
    with pytest.raises((ConfigError, ValueError), match="CODE0_ZER0_TENANT must be a Zer0 tenant id"):
        Settings(zer0_tenant="Small Tech")
    with pytest.raises((ConfigError, ValueError)):
        Settings(zer0_tenant="")


def test_owner_tenant_default_and_override(settings):
    assert settings.owner_tenant == "smalltech" and owner_tenant() == "smalltech"
    assert Settings(zer0_tenant="acme").owner_tenant == "acme"
    assert owner_tenant(Settings(zer0_tenant="acme")) == "acme"


async def test_sign_in_in_a_second_tenant_is_that_tenants_session(client, sign_in):
    me = sign_in("admin", tenant="acme")
    other = sign_in("viewer")
    r = await client.get("/api/me", headers=me.cookie_header)
    assert r.status_code == 200 and r.json()["tenant"] == "acme" and r.json()["role"] == "admin"
    assert (await client.get("/api/me", headers=other.cookie_header)).json()["tenant"] == "smalltech"


def test_fake_issuer_tenant_switches_the_next_token():
    import jwt

    from tests.fixtures.fake_issuer import FakeIssuer

    issuer = FakeIssuer()
    assert jwt.decode(issuer.mint(), options={"verify_signature": False})["tenant"] == "smalltech"
    issuer.tenant = "acme"
    assert jwt.decode(issuer.mint(), options={"verify_signature": False})["tenant"] == "acme"
    assert issuer.claims == {}
