"""Round 2 R1-L: signed-out ``/`` is the public landing page (200, no redirect), ``/login`` renders the same
page, the signed-in ``/`` is still the app, deep links still redirect, and the page's server flags follow
the settings (spec/ui.md → Screen 1, spec/api.md → Pages)."""

from __future__ import annotations

import pytest

from code0.config import reset_settings


def _flags(monkeypatch, zer0: bool, dev: bool) -> None:
    if zer0:
        monkeypatch.setenv("CODE0_ZER0_ISSUER", "https://zer0.example.test")
        monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", "s3cret-for-tests")
    else:
        monkeypatch.delenv("CODE0_ZER0_ISSUER", raising=False)
        monkeypatch.delenv("CODE0_ZER0_CLIENT_SECRET", raising=False)
    if dev:
        monkeypatch.setenv("CODE0_DEV_LOGIN", "1")
    else:
        monkeypatch.delenv("CODE0_DEV_LOGIN", raising=False)
    reset_settings()


async def test_signed_out_home_is_the_landing_not_a_redirect(client):
    r = await client.get("/", follow_redirects=False)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert 'data-testid="landing"' in r.text and 'data-testid="idea-form"' not in r.text
    assert "Describe an idea. Get a working app." in r.text
    assert 'name="color-scheme" content="dark"' in r.text


async def test_signed_in_home_is_the_app(client, sign_in):
    me = sign_in("editor")
    r = await client.get("/", headers=me.cookie_header, follow_redirects=False)
    assert r.status_code == 200
    assert 'data-testid="idea-form"' in r.text and 'data-testid="landing"' not in r.text


async def test_login_renders_the_same_page(client):
    home = await client.get("/")
    login = await client.get("/login?next=/b/b_x&error=signin_failed")
    assert login.status_code == 200 and login.headers["cache-control"] == "no-store"
    assert login.text == home.text      # ?next= and ?error= are handled by login.js, not the server


async def test_deep_links_still_redirect_to_login(client):
    for path in ("/b/b_x", "/settings"):
        r = await client.get(path, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == f"/login?next={path}", path


@pytest.mark.parametrize("zer0,dev", [(True, True), (True, False), (False, True), (False, False)])
async def test_flags_follow_the_settings(client, monkeypatch, zer0, dev):
    _flags(monkeypatch, zer0, dev)
    for path in ("/", "/login"):
        r = await client.get(path)
        assert f'data-zer0="{int(zer0)}"' in r.text and f'data-dev="{int(dev)}"' in r.text, path


async def test_landing_has_the_spec_copy_and_test_ids(client):
    text = (await client.get("/")).text
    for needle in ('data-testid="landing-hero"', 'data-testid="landing-lead"', 'data-testid="signin"',
                   'data-testid="signin-zer0"', 'data-testid="header-signin"', 'data-testid="how-it-works"',
                   'data-testid="landing-example"', 'data-testid="coming-next"', 'data-testid="landing-footer"',
                   'data-testid="skip-link"', 'data-testid="login-error"', "Sign in with Zer0",
                   "You'll sign in with your Zer0 account.", "Change an app you already have",
                   "One of the agents of the Zer0 line"):
        assert needle in text, needle
    assert "Sign in with Google" not in text
    assert text.count('data-testid="how-step"') == 4 and text.count("<h1") == 1
    assert "https://" not in text.replace("https://smalltech.in", "")     # no third-party request, no web font
