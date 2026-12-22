"""5I / L1: the sign-in ID token's ``aud`` must be the plain client id and ``azp``, when sent, too."""

from __future__ import annotations

import pytest

from code0.auth.oidc import OidcClient, OidcError


@pytest.fixture
def client(fake_issuer):
    from code0.config import get_settings

    return OidcClient(get_settings())


async def test_aud_list_with_the_client_id_is_refused(fake_issuer, client):
    cid = fake_issuer.client_id
    with pytest.raises(OidcError) as exc:
        await client.verify_id_token(fake_issuer.mint(nonce="n", aud=[cid, "x"]), "n")
    assert exc.value.decision == "wrong_aud"


async def test_mismatching_azp_is_refused_even_with_a_good_aud(fake_issuer, client):
    cid = fake_issuer.client_id
    with pytest.raises(OidcError) as exc:
        await client.verify_id_token(fake_issuer.mint(nonce="n", aud=cid, azp="other-client"), "n")
    assert exc.value.decision == "wrong_azp"
    with pytest.raises(OidcError):
        await client.verify_id_token(fake_issuer.mint(nonce="n", aud=[cid, "x"], azp="other"), "n")


async def test_matching_azp_and_no_azp_and_no_typ_are_accepted(fake_issuer, client):
    cid = fake_issuer.client_id
    ok = await client.verify_id_token(fake_issuer.mint(nonce="n", azp=cid), "n")
    assert ok.sub == fake_issuer.subject
    assert (await client.verify_id_token(fake_issuer.mint(nonce="n"), "n")).sub == fake_issuer.subject
