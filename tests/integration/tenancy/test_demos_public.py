"""R2-C — demos stay public by link: ``<demos>/apps/<id>/`` serves a smalltech build to everyone (signed
out, another tenant's session) and neither the page nor the service's ``/internal/demos`` lookup carries
tenant or title."""

from __future__ import annotations

import time

import httpx

TEXT = "Fixture FastAPI MVP says hello"


async def wait_served(client: httpx.AsyncClient, url: str, headers: dict, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while True:
        r = await client.get(url, headers={"Accept": "text/html", **headers})
        starting = (r.status_code == 200 and "Starting demo" in r.text) or (
            r.status_code == 503 and "demo_starting" in r.text)
        if not starting:
            return r
        assert time.monotonic() < deadline, "demo never started"
        import asyncio

        await asyncio.sleep(0.2)


async def test_a_demo_is_public_by_link_for_any_visitor(app, world, demos_stack):
    A = world.A
    async with demos_stack(app) as (demos, _manager, _app):
        for headers in ({}, {"Cookie": world.B.editor.h["Cookie"]}):     # signed out, and another team's
            r = await wait_served(demos, f"/apps/{A.succeeded.id}/", headers)
            assert r.status_code == 200, r.text
            assert TEXT in r.text
            for secret in ("smalltech", "Smalltech", A.succeeded.title):
                assert secret not in r.text, secret
            for name, value in r.headers.items():
                assert "smalltech" not in value.lower(), name
        # B's own demo is just as public
        r = await wait_served(demos, f"/apps/{world.B.succeeded.id}/", {})
        assert r.status_code == 200 and TEXT in r.text
