"""R3-C required test 3: the Zer0 delegation is exchanged in the sign-in callback; a failed exchange never
blocks sign-in."""

from __future__ import annotations

import logging
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
import pytest
from sqlalchemy import select

from code0.db.engine import session_scope
from code0.db.models import User, Zer0Delegation, utcnow
from code0.github import delegations


@pytest.fixture(autouse=True)
def _issuer_tenant(fake_exchange, caplog):
    fake_exchange.issuer.tenant = "acme"
    caplog.set_level(logging.DEBUG)
    yield
    blob = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
    assert "z0d_" not in blob and "ghs_" not in blob


async def _sign_in(client) -> httpx.Response:
    start = await client.get("/auth/zer0/start", params={"next": "/"})
    assert start.status_code == 302
    async with httpx.AsyncClient() as http:
        auth = await http.get(start.headers["location"])
    target = urlsplit(auth.headers["location"])
    return await client.get(f"{target.path}?{target.query}", headers={"accept": "text/html"})


def _user_and_row(sub):
    with session_scope() as s:
        user = s.execute(select(User).where(User.tenant == "acme", User.sub == sub)).scalar_one()
        row = s.get(Zer0Delegation, user.id)
        s.expunge(user)
        return user, (None if row is None else (bytes(row.ciphertext), row.expires_at, row.tenant))


def _decisions(caplog):
    return [r for r in caplog.records if r.getMessage() == "zer0_exchange"]


async def test_sign_in_stores_an_encrypted_twelve_hour_delegation(fake_exchange, client, caplog):
    resp = await _sign_in(client)
    assert resp.status_code == 302
    user, row = _user_and_row(fake_exchange.issuer.subject)
    assert row is not None
    cipher, expires_at, tenant = row
    assert tenant == "acme" and b"z0d_" not in cipher
    with session_scope() as s:
        loaded = delegations.load(s, user)
    (issued,) = list(fake_exchange._delegations)
    assert loaded.token == issued
    assert abs((expires_at - (utcnow() + timedelta(hours=12))).total_seconds()) < 60
    (req,) = fake_exchange.requests
    assert req["kind"] == "delegation" and req["tenant"] == "acme" and req["decision"] == "ok"
    (rec,) = _decisions(caplog)
    assert (rec.kind, rec.decision, rec.tenant) == ("delegation", "ok", "acme")
    assert (await client.get("/api/me")).status_code == 200


@pytest.mark.parametrize("how", ["http500", "invalid_client"])
async def test_a_failed_exchange_never_blocks_sign_in(fake_exchange, client, caplog, how):
    if how == "http500":
        fake_exchange.fail_next(1, "server_error", 500)
    else:
        fake_exchange.client_secret = "not-the-secret-code0-holds"
    resp = await _sign_in(client)
    assert resp.status_code == 302 and resp.headers["location"] == "/"
    me = await client.get("/api/me")
    assert me.status_code == 200 and me.json()["tenant"] == "acme"
    _, row = _user_and_row(fake_exchange.issuer.subject)
    assert row is None
    errors = [r for r in _decisions(caplog) if r.decision == "error"]
    assert len(errors) == 1 and errors[0].kind == "delegation"
    if how == "invalid_client":
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [
            "zer0_exchange_unauthorized"]


async def test_a_second_sign_in_replaces_the_row(fake_exchange, client):
    await _sign_in(client)
    user, first = _user_and_row(fake_exchange.issuer.subject)
    await _sign_in(client)
    _, second = _user_and_row(fake_exchange.issuer.subject)
    with session_scope() as s:
        assert len(s.execute(select(Zer0Delegation)).scalars().all()) == 1
        token = delegations.load(s, user).token
    assert second[0] != first[0] and len(fake_exchange._delegations) == 2
    assert token == list(fake_exchange._delegations)[-1]


async def test_an_exchange_that_hangs_is_cut_off_and_sign_in_still_works(fake_exchange, client, monkeypatch):
    from code0.github import exchange as exchange_mod

    monkeypatch.setattr(exchange_mod, "TIMEOUT", 0.5)
    fake_exchange.delay_s = 1.5
    resp = await _sign_in(client)
    assert resp.status_code == 302
    assert (await client.get("/api/me")).status_code == 200
    assert _user_and_row(fake_exchange.issuer.subject)[1] is None
