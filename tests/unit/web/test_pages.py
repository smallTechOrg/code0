"""UI polish round 1 (spec/ui.md → Design system, States & errors): versioned static links + their
Cache-Control, the favicon, and the styled HTML 404/error pages (``/api`` keeps JSON)."""

from __future__ import annotations

import re

import pytest

from code0.web import pages

VERSIONED = re.compile(r'(?:src|href)="/static/[^"?]+\?v=([0-9a-f]{10})"')


def test_asset_version_is_a_stable_short_hash():
    v = pages.asset_version()
    assert re.fullmatch(r"[0-9a-f]{10}", v)
    assert pages.asset_version() == v


def test_asset_version_changes_when_a_static_file_changes(tmp_path, monkeypatch):
    (tmp_path / "a.css").write_text("body{}")
    monkeypatch.setattr(pages, "STATIC_DIR", tmp_path)
    monkeypatch.setitem(pages._cache, "key", None)
    first = pages.asset_version()
    (tmp_path / "a.css").write_text("body{color:red}")
    assert pages.asset_version() != first


@pytest.mark.parametrize("name", ["index.html", "build.html", "settings.html", "landing.html", "forbidden.html",
                                  "notfound.html"])
def test_every_page_links_versioned_assets_and_has_the_head_basics(name):
    html = pages.render(name)
    links = re.findall(r'(?:src|href)="(/static/[^"]+)"', html)
    assert links, name
    assert all("?v=" + pages.asset_version() in link for link in links), links
    assert '<meta name="theme-color" content="#1c1b18">' in html
    assert '<meta name="color-scheme" content="dark">' in html
    assert 'rel="icon"' in html


def test_version_links_leaves_other_urls_alone():
    out = pages.version_links('<a href="/b/x">x</a><img src="https://e.x/static/y.png">'
                              '<link href="/static/app.css">', "abc")
    assert out == '<a href="/b/x">x</a><img src="https://e.x/static/y.png"><link href="/static/app.css?v=abc">'


def test_error_page_escapes_the_message():
    r = pages.error_page(403, '<img src=x onerror="alert(1)">')
    body = r.body.decode()
    assert r.status_code == 403 and "<img src=x" not in body and "&lt;img src=x" in body
    assert 'data-testid="error-page"' in body
    assert 'name="color-scheme" content="dark"' in body and 'content="#1c1b18"' in body


async def test_static_cache_control_versioned_vs_plain(client):
    v = pages.asset_version()
    r = await client.get(f"/static/app.css?v={v}")
    assert r.status_code == 200 and r.headers["cache-control"] == "public, max-age=31536000, immutable"
    r = await client.get("/static/app.js")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
    r = await client.get("/static/app.js?v=")
    assert r.headers["cache-control"] == "no-cache"


async def test_static_immutable_only_for_the_current_version(client):
    """Round 2 (1): during a rolling deploy a new page's ``?v=new`` can reach an old instance — that
    instance must not cache its old file for a year under the new version, so only ``v`` equal to this
    instance's own ``asset_version()`` is immutable; any other ``v`` revalidates."""
    v = pages.asset_version()
    other = "deadbeef00" if v != "deadbeef00" else "0123456789"
    for query in (f"v={other}", f"x=1&v={other}", f"v={v}x", f"v={v.upper()}", f"v={v[:-1]}"):
        r = await client.get(f"/static/app.css?{query}")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache", query
    r = await client.get(f"/static/app.css?x=1&v={v}")
    assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
    r = await client.get(f"/static/app.css?v={other}&v={v}")      # ambiguous → never immutable
    assert r.headers["cache-control"] == "no-cache"


async def test_favicon(client):
    r = await client.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert r.content.startswith(b"<svg")


async def test_login_page_is_served_with_versioned_assets(client):
    r = await client.get("/login")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert VERSIONED.search(r.text)
    assert 'data-testid="skip-link"' in r.text and 'data-testid="landing"' in r.text


async def test_unknown_html_page_is_the_styled_404(client):
    r = await client.get("/no/such/page", headers={"Accept": "text/html,application/xhtml+xml"})
    assert r.status_code == 404 and r.headers["content-type"].startswith("text/html")
    assert 'data-testid="not-found-page"' in r.text and "This page doesn't exist" in r.text
    assert "Back to all builds" in r.text
    r = await client.get("/static/nope.js", headers={"Accept": "text/html"})
    assert r.status_code == 404 and 'data-testid="not-found-page"' in r.text


async def test_api_and_non_html_404s_stay_json(client):
    for path, accept in (("/api/nothing", "text/html"), ("/no/such/page", "application/json"),
                         ("/no/such/page", "*/*"), ("/internal/nothing", "text/html")):
        r = await client.get(path, headers={"Accept": accept})
        assert r.status_code == 404, path
        assert r.json()["error"]["code"] == "not_found", (path, accept)
