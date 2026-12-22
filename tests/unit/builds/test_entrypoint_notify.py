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


@pytest.mark.parametrize("env, claimed", [
    ({"CODE0_BUILD_CLAIM": "one-time-claim"}, True),                             # 4B: the only way
    ({"CODE0_BUILD_TOKEN": "from-env"}, False),                                 # legacy: ignored
    ({"CODE0_BUILD_TOKEN_SOURCE": "mint"}, False),                              # legacy: ignored
    ({}, False),                                                                # no claim → exit 1
])
def test_worker_main_redeems_the_claim_and_nudges_finished(monkeypatch, env, claimed):
    import signal

    import code0.worker.__main__ as wmain
    import code0.worker.api as wapi
    import code0.worker.session as wsession
    from code0 import storage as storage_mod

    for k in ("CODE0_BUILD_CLAIM", "CODE0_BUILD_TOKEN", "CODE0_BUILD_TOKEN_SOURCE"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("CODE0_ENV_FILE", "")
    seen = {}

    def fake_claim(self, code, execution=None):
        seen["claim"] = code
        self._token = "bridge-tok"
        return wapi.Claim(token="bridge-tok", build=wapi.WorkerBuild(id=self.build_id, tenant="t"))

    class FakeWorker:
        def __init__(self, claim, api, storage=None):
            seen["worker"] = (claim.build.id, claim.token, type(storage).__name__)

        def run(self):
            return "succeeded"

    monkeypatch.setattr(wapi.WorkerApi, "claim", fake_claim)
    monkeypatch.setattr(wsession, "BuildWorker", FakeWorker)
    monkeypatch.setattr(wtoken, "notify_finished",
                        lambda bid, tok, status: seen.setdefault("notify", (bid, tok, status)))
    old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    try:
        rc = wmain.main(["run", "b_abcdefghij"])
    finally:
        signal.signal(signal.SIGTERM, old[0])
        signal.signal(signal.SIGINT, old[1])
        storage_mod.set_storage(None)
    for k in ("CODE0_BUILD_CLAIM", "CODE0_BUILD_TOKEN", "CODE0_BUILD_TOKEN_SOURCE"):
        assert k not in os.environ                         # popped: nothing the session can read
    if claimed:
        assert rc == 0 and seen["claim"] == "one-time-claim"
        assert seen["worker"] == ("b_abcdefghij", "bridge-tok", "ServiceBucket")
        assert seen["notify"] == ("b_abcdefghij", "bridge-tok", "succeeded")
    else:
        assert rc == 1 and seen == {}


def test_worker_main_exits_1_when_the_claim_is_refused(monkeypatch, capsys):
    import code0.worker.__main__ as wmain
    import code0.worker.api as wapi

    monkeypatch.setenv("CODE0_BUILD_CLAIM", "used-claim")
    monkeypatch.setenv("CODE0_ENV_FILE", "")

    def refused(self, code, execution=None):
        raise wapi.ApiRefused("POST claim: HTTP 403")

    monkeypatch.setattr(wapi.WorkerApi, "claim", refused)
    import signal

    old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    try:
        assert wmain.main(["run", "b_abcdefghij"]) == 1
    finally:
        signal.signal(signal.SIGTERM, old[0])
        signal.signal(signal.SIGINT, old[1])
    err = capsys.readouterr().err
    assert "claim refused" in err and "used-claim" not in err
