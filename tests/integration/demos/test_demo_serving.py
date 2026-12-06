"""Slice 1E: real fixture MVPs (FastAPI/uvicorn + Flask/gunicorn) served through /apps/<id>/."""

from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

FASTAPI_TEXT = "Fixture FastAPI MVP says hello"
FLASK_TEXT = "Fixture Flask MVP says hello"


@pytest.mark.parametrize("fixture,text,css", [
    ("mvp_fastapi", FASTAPI_TEXT, "fixture-fastapi-css"),
    ("mvp_flask", FLASK_TEXT, "fixture-flask-css"),
])
async def test_page_asset_and_api_round_trip(h, live, ready_build, make_snapshot, fixture, text, css):
    client, manager = live
    b = ready_build()
    make_snapshot(fixture, b.id)
    base = f"/apps/{b.id}"

    first = await client.get(f"{base}/", headers={"Accept": "text/html"})
    assert first.status_code == 200
    assert "Starting demo" in first.text and first.headers["refresh"] == "2"
    api_first = await client.get(f"{base}/api/items", headers={"Accept": "application/json"})
    assert api_first.status_code == 503
    assert api_first.json()["error"]["code"] == "demo_starting"
    assert api_first.headers["retry-after"] == "2"

    page = await h.wait_served(client, f"{base}/", timeout=30)
    assert page.status_code == 200, page.text
    assert text in page.text
    assert f'href="{base}/static/app.css"' in page.text  # MVP saw its base path

    asset = await client.get(f"{base}/static/app.css")
    assert asset.status_code == 200 and css in asset.text
    assert asset.headers["content-type"].startswith("text/css")

    posted = await client.post(f"{base}/api/items", json={"text": "buy oat milk"})
    assert posted.status_code == 201, posted.text
    assert posted.json()["text"] == "buy oat milk"
    listed = await client.get(f"{base}/api/items")
    assert [i["text"] for i in listed.json()] == ["buy oat milk"]

    redirect = await client.get(f"{base}/go")
    assert redirect.status_code in (302, 307)
    assert redirect.headers["location"].endswith(f"{base}/")
    assert "127.0.0.1" not in redirect.headers["location"]
    assert manager.start_count[b.id] == 1


async def test_code0_credentials_never_reach_the_mvp(h, live, ready_build, make_snapshot, monkeypatch):
    monkeypatch.setenv("CODE0_PROBE_SECRET", "must-not-leak")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-must-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-must-not-leak")
    client, _ = live
    b = ready_build()
    make_snapshot("mvp_fastapi", b.id)
    base = f"/apps/{b.id}"
    await h.wait_served(client, f"{base}/")

    r = await client.get(f"{base}/echo", headers={
        "Cookie": "code0_session=SESSION; mvp_pref=dark; code0_login=LOGIN",
        "Authorization": "Bearer code0-token", "X-CSRF-Token": "csrf", "X-Forwarded-Prefix": "/evil"})
    body = r.json()
    headers = body["headers"]
    assert headers.get("cookie") == "mvp_pref=dark"
    assert "authorization" not in headers and "x-csrf-token" not in headers
    assert headers["x-forwarded-prefix"] == base
    assert headers["host"] == "testserver" and headers["x-forwarded-host"] == "testserver"
    assert body["root_path"] == base and body["path"] == f"{base}/echo"
    env = body["env"]
    assert not [k for k in env if k.startswith("CODE0_")]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env
    assert "must-not-leak" not in json.dumps(env)
    assert env["ROOT_PATH"] == env["BASE_PATH"] == base
    assert env["DATA_DIR"].endswith(f"{b.id}/data")

    cookies = await client.get(f"{base}/setcookie")
    set_cookies = cookies.headers.get_list("set-cookie")
    assert len(set_cookies) == 2  # code0_session dropped
    assert not any(c.startswith("code0_session") for c in set_cookies)
    pref = next(c for c in set_cookies if c.startswith("mvp_pref="))
    assert f"Path={base}/" in pref
    scoped = next(c for c in set_cookies if c.startswith("mvp_scoped="))
    assert f"Path={base}/api" in scoped and "domain" not in scoped.lower()


async def test_ten_concurrent_first_hits_start_one_process(h, live, ready_build, make_snapshot,
                                                           monkeypatch):
    from code0.demos import launcher

    spawned = []
    real_start = launcher.start

    def counting_start(*args, **kwargs):
        proc = real_start(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(launcher, "start", counting_start)
    client, manager = live
    b = ready_build()
    make_snapshot("mvp_fastapi", b.id)
    base = f"/apps/{b.id}"
    results = await asyncio.gather(*[client.get(f"{base}/", headers={"Accept": "text/html"})
                                     for _ in range(10)])
    assert all(r.status_code == 200 and "Starting demo" in r.text for r in results)
    page = await h.wait_served(client, f"{base}/")
    assert FASTAPI_TEXT in page.text
    more = await asyncio.gather(*[client.get(f"{base}/static/app.css") for _ in range(10)])
    assert all(r.status_code == 200 for r in more)
    assert len(spawned) == 1 and manager.start_count[b.id] == 1


async def test_idle_reaper_stops_and_next_hit_restarts(h, monkeypatch, ready_build, make_snapshot):
    monkeypatch.setenv("CODE0_DEMO_IDLE_MIN", "0.02")  # 1.2 s
    from code0.config import reset_settings
    from code0.main import create_app

    reset_settings()
    app = create_app()
    import httpx

    from code0.demos.routes import get_manager

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver") as client:
            manager = get_manager(app)
            b = ready_build()
            make_snapshot("mvp_fastapi", b.id)
            base = f"/apps/{b.id}"
            await h.wait_served(client, f"{base}/")
            await client.post(f"{base}/api/items", json={"text": "ephemeral"})
            pid = manager.states[b.id].proc.popen.pid
            demo_dir = manager.demos_dir / b.id
            assert demo_dir.is_dir()

            deadline = time.monotonic() + 10
            while b.id in manager.states and time.monotonic() < deadline:  # the reaper loop's tick
                await asyncio.sleep(0.2)
            assert b.id not in manager.states
            assert not h.group_alive(pid)
            assert not demo_dir.exists()  # demo data is ephemeral

            again = await client.get(f"{base}/", headers={"Accept": "text/html"})
            assert "Starting demo" in again.text
            await h.wait_served(client, f"{base}/")
            assert manager.start_count[b.id] == 2
            assert (await client.get(f"{base}/api/items")).json() == []


async def test_lru_eviction_respects_max_running(h, monkeypatch, ready_build, make_snapshot):
    monkeypatch.setenv("CODE0_DEMO_MAX_RUNNING", "1")
    from code0.config import reset_settings
    from code0.main import create_app

    reset_settings()
    app = create_app()
    import httpx

    from code0.demos.routes import get_manager

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver") as client:
            manager = get_manager(app)
            a, b = ready_build(), ready_build()
            make_snapshot("mvp_fastapi", a.id)
            make_snapshot("mvp_flask", b.id)
            await h.wait_served(client, f"/apps/{a.id}/")
            pid_a = manager.states[a.id].proc.popen.pid
            page_b = await h.wait_served(client, f"/apps/{b.id}/")
            assert FLASK_TEXT in page_b.text
            assert a.id not in manager.states and not h.group_alive(pid_a)
            assert [s.build_id for s in manager.states.values()] == [b.id]


async def test_app_shutdown_stops_every_demo(h, app, ready_build, make_snapshot):
    import httpx

    from code0.demos.routes import get_manager

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver") as client:
            b = ready_build()
            make_snapshot("mvp_flask", b.id)
            await h.wait_served(client, f"/apps/{b.id}/")
            pid = get_manager(app).states[b.id].proc.popen.pid
            assert h.group_alive(pid)
    assert not h.group_alive(pid)


async def test_crashed_demo_shows_error_then_restarts(h, live, ready_build, make_snapshot):
    import signal

    client, manager = live
    b = ready_build()
    make_snapshot("mvp_fastapi", b.id)
    base = f"/apps/{b.id}"
    await h.wait_served(client, f"{base}/")
    proc = manager.states[b.id].proc
    os.killpg(proc.popen.pid, signal.SIGKILL)
    proc.popen.wait(timeout=5)

    crashed = await client.get(f"{base}/", headers={"Accept": "text/html"})
    assert crashed.status_code == 502
    assert "This demo isn&#x27;t available" in crashed.text or "This demo isn't available" in crashed.text
    assert "stopped unexpectedly" in crashed.text
    page = await h.wait_served(client, f"{base}/")
    assert FASTAPI_TEXT in page.text and manager.start_count[b.id] == 2


async def test_not_ready_and_invalid_ids_get_the_plain_404(h, live, make_build, make_snapshot):
    client, manager = live
    b = make_build(status="running")  # demo_status none
    make_snapshot("mvp_fastapi", b.id)
    r = await client.get(f"/apps/{b.id}/", headers={"Accept": "text/html"})
    assert r.status_code == 404 and "No demo for this build" in r.text
    assert r.headers["content-type"].startswith("text/html")
    assert b.id not in manager.states

    unknown = await client.get("/apps/b_aaaaaaaaaa/")
    assert unknown.status_code == 404 and "No demo for this build" in unknown.text
    for bad in ("/apps/..%2F..%2Fetc/", "/apps/B_AAAAAAAAAA/", "/apps/b_short/x", "/apps/b_aaaaaaaaaa1/"):
        r = await client.get(bad)
        assert r.status_code == 404, bad
    redirect = await client.get(f"/apps/{b.id}?q=1")
    assert redirect.status_code == 307 and redirect.headers["location"] == f"/apps/{b.id}/?q=1"


async def test_ready_build_without_snapshot_is_404(h, live, ready_build):
    client, _ = live
    b = ready_build()
    await client.get(f"/apps/{b.id}/", headers={"Accept": "text/html"})
    r = await h.wait_served(client, f"/apps/{b.id}/")
    assert r.status_code == 404 and "No demo for this build" in r.text


async def test_missing_module_returns_502_with_log_tail(h, live, ready_build, make_snapshot):
    client, manager = live
    b = ready_build()

    def broken(repo):
        (repo / "code0.json").write_text(json.dumps(
            {"version": 1, "kind": "asgi", "app": "nope_missing:app", "health_path": "/healthz"}))

    make_snapshot("mvp_fastapi", b.id, mutate=broken)
    r = await h.wait_served(client, f"/apps/{b.id}/")
    assert r.status_code == 502
    assert "The demo failed to start" in r.text
    assert "nope_missing" in r.text  # uvicorn's import error, from the log tail
    assert manager.states[b.id].status == "broken"
    again = await client.get(f"/apps/{b.id}/")  # broken for 5 min: no restart storm
    assert again.status_code == 502 and manager.start_count[b.id] == 1


async def test_bad_lockfile_returns_503_install_tail(h, live, ready_build, make_snapshot):
    client, _ = live
    b = ready_build()

    def bad_lock(repo):
        (repo / "uv.lock").write_text("this is not a lockfile\n")

    make_snapshot("mvp_flask", b.id, mutate=bad_lock)
    r = await h.wait_served(client, f"/apps/{b.id}/")
    assert r.status_code == 503
    assert "installing the demo" in r.text and "uv.lock" in r.text
