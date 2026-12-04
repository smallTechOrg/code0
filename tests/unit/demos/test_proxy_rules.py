"""Pure proxy rules: credential stripping, Location + Set-Cookie rewriting, header filtering."""

from __future__ import annotations

import httpx
import pytest

from code0.demos.proxy import (
    forward_headers,
    response_headers,
    rewrite_location,
    rewrite_set_cookie,
    strip_code0_cookies,
)

BID = "b_abcdefghij"
BASE = f"/apps/{BID}"


def test_strip_code0_cookies():
    assert strip_code0_cookies("code0_session=x; a=1; code0_login=y;b=2") == "a=1; b=2"
    assert strip_code0_cookies("code0_session=x") == ""
    assert strip_code0_cookies("") == ""


def test_forward_headers_drop_credentials_and_hop_by_hop():
    out = dict(forward_headers([
        ("Host", "code0.example"), ("Cookie", "code0_session=s; mvp=1"), ("Authorization", "Bearer t"),
        ("X-CSRF-Token", "c"), ("Connection", "keep-alive"), ("X-Forwarded-Prefix", "/evil"),
        ("Forwarded", "for=1.2.3.4"), ("Content-Type", "application/json"),
    ], build_id=BID, client_ip="10.0.0.9", scheme="https"))
    assert out["cookie"] == "mvp=1"
    assert "authorization" not in out and "x-csrf-token" not in out and "connection" not in out
    assert "forwarded" not in out
    assert out["host"] == "code0.example" and out["x-forwarded-host"] == "code0.example"
    assert out["x-forwarded-prefix"] == BASE and out["x-forwarded-proto"] == "https"
    assert out["x-forwarded-for"] == "10.0.0.9" and out["content-type"] == "application/json"


def test_forward_headers_drop_cookie_header_when_only_code0():
    names = [k for k, _ in forward_headers([("Cookie", "code0_session=s")], build_id=BID,
                                           client_ip=None, scheme="http")]
    assert "cookie" not in names


@pytest.mark.parametrize("value,expected", [
    ("http://127.0.0.1:5555/apps/b_abcdefghij/x?a=1", f"{BASE}/x?a=1"),
    ("http://localhost:5555/done", f"{BASE}/done"),
    ("/done#top", f"{BASE}/done#top"),
    (f"{BASE}/ok", f"{BASE}/ok"),
    ("next", "next"),
    ("https://example.com/out", "https://example.com/out"),
    ("//evil.com/x", "//evil.com/x"),
    ("http://127.0.0.1:9999/other-port", "http://127.0.0.1:9999/other-port"),
])
def test_rewrite_location(value, expected):
    assert rewrite_location(value, build_id=BID, port=5555) == expected


@pytest.mark.parametrize("value,expected", [
    ("a=1", f"a=1; Path={BASE}/"),
    ("a=1; Path=/; HttpOnly", f"a=1; HttpOnly; Path={BASE}/"),
    ("a=1; path=/api; Domain=example.com; Secure", f"a=1; Secure; Path={BASE}/api"),
    (f"a=1; Path={BASE}/x", f"a=1; Path={BASE}/x"),
    ("a=1; Path=/apps/b_otherbuild/", f"a=1; Path={BASE}/apps/b_otherbuild/"),
    ("code0_session=hijack; Path=/", None),
    ("CODE0_LOGIN=x", None),
    ("=novalue", None),
])
def test_rewrite_set_cookie(value, expected):
    assert rewrite_set_cookie(value, build_id=BID) == expected


def test_response_headers_keep_multiple_cookies_and_drop_dangerous():
    headers = httpx.Headers([
        ("content-type", "text/html"), ("set-cookie", "a=1; Path=/"), ("set-cookie", "b=2"),
        ("set-cookie", "code0_session=x"), ("clear-site-data", '"cookies"'),
        ("service-worker-allowed", "/"), ("transfer-encoding", "chunked"),
        ("location", "/x"), ("content-length", "5"),
    ])
    out = [(k.decode(), v.decode()) for k, v in response_headers(headers, build_id=BID, port=1)]
    assert [v for k, v in out if k == "set-cookie"] == [f"a=1; Path={BASE}/", f"b=2; Path={BASE}/"]
    names = {k for k, _ in out}
    assert not names & {"clear-site-data", "service-worker-allowed", "transfer-encoding"}
    assert ("location", f"{BASE}/x") in out and ("content-length", "5") in out


def test_response_headers_drop_upstream_date_and_server():
    """uvicorn adds its own date/server headers; passing the MVP's would duplicate them."""
    out = response_headers(httpx.Headers([("Date", "Mon, 01 Jan 2024 00:00:00 GMT"),
                                          ("Server", "uvicorn"), ("Content-Type", "text/html")]),
                           build_id=BID, port=5000)
    assert out == [(b"content-type", b"text/html")]


@pytest.mark.parametrize("raw,path,expected", [
    (f"{BASE}/".encode(), "", "/"),
    (f"{BASE}/static/a%20b.css".encode(), "static/a b.css", "/static/a%20b.css"),
    (f"{BASE}/x%2Fy".encode(), "x/y", "/x%2Fy"),          # raw kept as the browser sent it
    # encoded prefix: the old decoded-length cut would land mid-path ("/static/app.js" → "tatic/…")
    (b"/apps/b%5Fabcdefghij/static/app.js", "static/app.js", "/static/app.js"),
    (b"/%61pps/" + BID.encode() + b"/a%20b", "a b", "/a%20b"),
    (None, "q/r", "/q/r"),
])
def test_upstream_rel(raw, path, expected):
    from code0.demos.routes import upstream_rel

    assert upstream_rel(raw, BID, path) == expected
