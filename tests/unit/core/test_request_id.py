"""5I / L6: request ids on every log line of a request, echoed header, trace field, worker calls."""

from __future__ import annotations

import contextvars
import io
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import FastAPI

from code0.logging import JsonFormatter, RequestLoggingMiddleware, clean_request_id, trace_field
from code0.worker.api import WorkerApi


@pytest.fixture
def lines():
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        yield lambda: [json.loads(x) for x in buf.getvalue().splitlines() if x.strip()]
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)


@pytest.fixture
def web():
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)
    log = logging.getLogger("code0.test")

    @app.get("/x")
    def x():
        log.info("first")
        log.info("second")
        # work handed to another thread copies the context
        ctx = contextvars.copy_context()
        with ThreadPoolExecutor(1) as ex:
            ex.submit(ctx.run, log.info, "from_thread").result()
        return {"ok": True}

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_every_line_of_a_request_shares_its_request_id(web, lines):
    r = await web.get("/x", headers={"X-Request-Id": "abc-123"})
    assert r.headers["x-request-id"] == "abc-123"
    mine = [ln for ln in lines() if ln["event"] in ("first", "second", "from_thread", "request")]
    assert {ln["event"] for ln in mine} == {"first", "second", "from_thread", "request"}
    assert {ln["request_id"] for ln in mine} == {"abc-123"}


async def test_a_malformed_id_is_replaced_and_a_missing_one_generated(web, lines):
    for bad in ("x" * 65, "has space", "semi;colon", ""):
        r = await web.get("/x", headers={"X-Request-Id": bad})
        got = r.headers["x-request-id"]
        assert got != bad and re.fullmatch(r"[0-9a-f]{16}", got)
    r = await web.get("/x")
    assert re.fullmatch(r"[0-9a-f]{16}", r.headers["x-request-id"])
    r2 = await web.get("/x")
    assert r.headers["x-request-id"] != r2.headers["x-request-id"]


async def test_lines_outside_a_request_have_no_request_id(web, lines):
    logging.getLogger("code0.test").info("outside")
    assert "request_id" not in [ln for ln in lines() if ln["event"] == "outside"][0]


async def test_cloud_trace_context_becomes_the_trace_field(web, lines, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_GCP_PROJECT", "proj-1")
    reset_settings()
    await web.get("/x", headers={"X-Cloud-Trace-Context": "105445aa7843bc8bf206b12000100000/1;o=1"})
    got = {ln.get("logging.googleapis.com/trace") for ln in lines() if ln["event"] in ("first", "request")}
    assert got == {"projects/proj-1/traces/105445aa7843bc8bf206b12000100000"}


def test_helpers():
    assert clean_request_id("ok.id:1_2-3") == "ok.id:1_2-3"
    assert clean_request_id("bad id") != "bad id"
    assert trace_field("abc/1;o=1", "p") == "projects/p/traces/abc"
    assert trace_field("not hex!/1", "p") is None and trace_field("abc/1", None) is None


def test_worker_calls_carry_a_request_id_build_run_call():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["x-request-id"])
        return httpx.Response(200, json={"ok": True})

    api = WorkerApi("http://svc", "b_abc", "tok", transport=httpx.MockTransport(handler))
    api.heartbeat()
    api.heartbeat()
    api.state()
    assert len(seen) == 3
    parts = [s.split(".") for s in seen]
    assert all(p[0] == "b_abc" and re.fullmatch(r"[0-9a-f]{8}", p[1]) for p in parts)
    assert len({p[1] for p in parts}) == 1 and [p[2] for p in parts] == ["1", "2", "3"]
