"""Container entrypoint (``python -m code0 [worker run <id>]``) and the worker's finished nudge."""

from __future__ import annotations

import os
import subprocess
import sys

import httpx
import pytest

import code0.__main__ as entry
from code0.config import Settings
from code0.worker import token as wtoken


def test_code0_worker_args_dispatch_to_worker(monkeypatch):
    seen = []
    import code0.worker.__main__ as wmain

    monkeypatch.setattr(wmain, "main", lambda argv: seen.append(argv) or 0)
    with pytest.raises(SystemExit) as info:
        entry.main(["worker", "run", "b_abcdefghij"])
    assert info.value.code == 0 and seen == [["run", "b_abcdefghij"]]


@pytest.mark.parametrize("argv, expect", [(["worker"], "usage: python -m code0.worker run"),
                                          (["worker", "run"], "usage: python -m code0.worker run"),
                                          (["serve-me"], "usage: python -m code0 [worker run")])
def test_bad_args_print_usage_exit_2(argv, expect):
    env = {**os.environ, "CODE0_ENV_FILE": ""}
    r = subprocess.run([sys.executable, "-m", "code0", *argv], env=env, capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 2 and expect in r.stderr


# ---- notify_finished ---------------------------------------------------------------------------

S = Settings(_env_file=None, internal_url="https://code0.example.run.app/")


def test_notify_posts_bearer_to_finished_endpoint():
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        return httpx.Response(200, json={"started": ["b_next000000"]})

    ok = wtoken.notify_finished("b_abcdefghij", "tok", "succeeded", settings=S,
                                transport=httpx.MockTransport(handler), backoff_s=0)
    assert ok
    [req] = seen
    assert req.method == "POST"
    assert str(req.url) == "https://code0.example.run.app/internal/builds/b_abcdefghij/finished"
    assert req.headers["authorization"] == "Bearer tok"


def test_notify_retries_5xx_and_connection_errors():
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("cold start")
        if len(calls) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"started": []})

    assert wtoken.notify_finished("b_abcdefghij", "tok", "failed", settings=S,
                                  transport=httpx.MockTransport(handler), backoff_s=0)
    assert len(calls) == 3


def test_notify_failure_never_raises_and_4xx_is_not_retried():
    calls = []

    def unauthorized(req):
        calls.append(1)
        return httpx.Response(401, json={"error": {"code": "unauthenticated"}})

    assert not wtoken.notify_finished("b_abcdefghij", "tok", "cancelled", settings=S,
                                      transport=httpx.MockTransport(unauthorized), backoff_s=0)
    assert len(calls) == 1

    def down(req):
        raise httpx.ConnectError("refused")

    assert not wtoken.notify_finished("b_abcdefghij", "tok", "succeeded", settings=S,
                                      transport=httpx.MockTransport(down), backoff_s=0)


@pytest.mark.parametrize("token, status", [("", "succeeded"), ("tok", "terminated"),
                                           ("tok", "missing"), ("tok", "running")])
def test_notify_skipped_without_token_or_terminal_status(token, status):
    def handler(req):  # pragma: no cover - must not be called
        raise AssertionError("no call expected")

    assert not wtoken.notify_finished("b_abcdefghij", token, status, settings=S,
                                      transport=httpx.MockTransport(handler), backoff_s=0)


@pytest.mark.parametrize("env, expect_token, minted", [
    ({"CODE0_BUILD_TOKEN": "from-env"}, "from-env", False),                     # LocalRunner
    ({"CODE0_BUILD_TOKEN_SOURCE": "mint"}, "minted-tok", True),                 # CloudRunJobRunner
    ({}, "", False),                                                            # neither → no token
])
def test_worker_main_token_source_and_finished_nudge(monkeypatch, env, expect_token, minted):
    import signal

    import code0.worker.__main__ as wmain
    import code0.worker.session as wsession

    for k in ("CODE0_BUILD_TOKEN", "CODE0_BUILD_TOKEN_SOURCE"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("CODE0_ENV_FILE", "")
    seen = {}

    class FakeWorker:
        def __init__(self, build_id, token):
            seen["worker"] = (build_id, token)

        def run(self):
            return "succeeded"

    monkeypatch.setattr(wsession, "BuildWorker", FakeWorker)
    monkeypatch.setattr(wtoken, "mint_build_token", lambda bid: seen.setdefault("mint", bid)
                        and "minted-tok")
    monkeypatch.setattr(wtoken, "notify_finished",
                        lambda bid, tok, status: seen.setdefault("notify", (bid, tok, status)))
    old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    try:
        assert wmain.main(["run", "b_abcdefghij"]) == 0
    finally:
        signal.signal(signal.SIGTERM, old[0])
        signal.signal(signal.SIGINT, old[1])
    assert seen["worker"] == ("b_abcdefghij", expect_token)
    assert ("mint" in seen) is minted
    assert seen["notify"] == ("b_abcdefghij", expect_token, "succeeded")
    assert "CODE0_BUILD_TOKEN" not in os.environ and "CODE0_BUILD_TOKEN_SOURCE" not in os.environ
