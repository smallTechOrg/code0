"""main.py: the request body cap (3D re-audit B2d). JSON API / auth / bridge bodies above 1 MiB → 413
``payload_too_large`` in the standard error envelope, by ``Content-Length`` or (chunked) by counting;
the demo proxy under ``/apps/`` is not capped."""

from __future__ import annotations

import json

import pytest

from code0.main import MAX_BODY_BYTES, BodySizeLimitMiddleware


def _assert_413(r):
    assert r.status_code == 413, r.text
    err = r.json()["error"]
    assert err["code"] == "payload_too_large" and err["message"]
    assert err["detail"]["max_bytes"] == MAX_BODY_BYTES


async def test_content_length_over_the_cap_is_413(client, sign_in):
    e = sign_in("editor")
    body = json.dumps({"idea": "x" * (MAX_BODY_BYTES + 10)}).encode()
    r = await client.post("/api/builds", content=body,
                          headers=e.cookie_header | e.headers | {"content-type": "application/json"})
    _assert_413(r)
    assert r.json()["error"]["detail"]["content_length"] == len(body)


@pytest.mark.parametrize("path", ["/auth/dev", "/internal/builds/b1/finished",
                                  "/api/builds/b1/retry"])
async def test_cap_covers_auth_bridge_and_retry_routes_before_auth(client, path):
    r = await client.post(path, content=b"{" + b" " * MAX_BODY_BYTES + b"}",
                          headers={"content-type": "application/json"})
    _assert_413(r)


async def test_chunked_body_over_the_cap_is_413(client, sign_in):
    e = sign_in("editor")

    async def chunks():
        for _ in range(20):
            yield b" " * (64 * 1024)          # 1.25 MiB in total, no Content-Length

    r = await client.post("/api/builds", content=chunks(),
                          headers=e.cookie_header | e.headers | {"content-type": "application/json"})
    _assert_413(r)
    assert "content_length" not in r.json()["error"]["detail"]


async def test_chunked_body_under_the_cap_reaches_the_route(client, sign_in):
    e = sign_in("editor")

    async def chunks():
        yield b'{"idea": '
        yield b'"ab"}'                       # too short an idea: the route's own 422, so it got the body

    r = await client.post("/api/builds", content=chunks(),
                          headers=e.cookie_header | e.headers | {"content-type": "application/json"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation", r.text


async def test_body_at_the_cap_is_not_rejected_by_the_cap(client, sign_in):
    e = sign_in("editor")
    body = b'{"idea": "ab"}'
    body = body + b" " * (MAX_BODY_BYTES - len(body))
    assert len(body) == MAX_BODY_BYTES
    r = await client.post("/api/builds", content=body,
                          headers=e.cookie_header | e.headers | {"content-type": "application/json"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation", r.text


# ---- the middleware on raw ASGI ------------------------------------------------------------------


async def _run(path, messages, headers=()):
    seen = {}

    async def inner(scope, receive, send):
        body = b""
        while True:
            m = await receive()
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        seen["body"] = body
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    queue_in = messages                     # consumed in place: tests see what was never read
    sent = []

    async def receive():
        return queue_in.pop(0) if queue_in else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    mw = BodySizeLimitMiddleware(inner, max_bytes=10)
    await mw({"type": "http", "path": path, "method": "POST", "headers": list(headers)}, receive, send)
    return sent[0]["status"], seen.get("body")


async def test_middleware_buffers_and_replays_chunks_under_the_cap():
    msgs = [{"type": "http.request", "body": b"abc", "more_body": True},
            {"type": "http.request", "body": b"def", "more_body": False}]
    assert await _run("/api/x", msgs) == (200, b"abcdef")


async def test_middleware_stops_reading_once_chunks_pass_the_cap():
    msgs = [{"type": "http.request", "body": b"x" * 8, "more_body": True},
            {"type": "http.request", "body": b"x" * 8, "more_body": True},
            {"type": "http.request", "body": b"x" * 8, "more_body": False}]
    status, body = await _run("/api/x", msgs)
    assert (status, body) == (413, None)
    assert len(msgs) == 1                                   # the third chunk was never read


async def test_middleware_rejects_declared_length_without_reading():
    msgs = [{"type": "http.request", "body": b"x" * 11, "more_body": False}]
    status, _ = await _run("/internal/x", msgs, headers=[(b"content-length", b"11")])
    assert status == 413 and len(msgs) == 1


async def test_demo_proxy_and_pages_are_not_capped():
    msgs = [{"type": "http.request", "body": b"x" * 50, "more_body": False}]
    assert await _run("/apps/b1/upload", list(msgs), headers=[(b"content-length", b"50")]) \
        == (200, b"x" * 50)
    assert await _run("/apps/b1/upload", list(msgs)) == (200, b"x" * 50)
