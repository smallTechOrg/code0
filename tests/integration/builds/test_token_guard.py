"""Slice 2C hardening R1 — the worker mints its bridge token only for its own execution."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow
from code0.worker import token as wtoken

EXEC = "projects/proj-x/locations/us-central1/jobs/code0-worker/executions/"
OLD_HASH = queue.hash_token("old-token")


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


@pytest.fixture
def active(make_build):
    def _make(runner_ref):
        return make_build(status="running", runner_ref=runner_ref, bridge_token_hash=OLD_HASH,
                          started_at=utcnow(), heartbeat_at=utcnow())
    return _make


def test_cloudrun_execution_must_match_runner_ref(active, monkeypatch):
    b = active(f"cloudrun:{EXEC}code0-worker-00002")
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "code0-worker-00001")      # a stray old execution
    assert wtoken.mint_build_token(b.id) == ""
    assert load(b.id).bridge_token_hash == OLD_HASH                      # nothing hijacked
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "code0-worker-00002")      # the resume execution
    tok = wtoken.mint_build_token(b.id)
    assert tok and load(b.id).bridge_token_hash == queue.hash_token(tok)


def test_unset_runner_ref_allows_the_first_execution(active, monkeypatch):
    b = active(None)                         # dispatcher hasn't recorded the execution yet
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "code0-worker-00009")
    assert wtoken.mint_build_token(b.id)


def test_local_ref_is_matched_by_pid(active, monkeypatch):
    monkeypatch.delenv("CLOUD_RUN_EXECUTION", raising=False)
    assert wtoken.current_execution() == f"local:{os.getpid()}"
    mine, other = active(f"local:{os.getpid()}"), active("local:1")
    assert wtoken.mint_build_token(mine.id)
    assert wtoken.mint_build_token(other.id) == ""


@pytest.mark.parametrize("ref, execution, ok", [
    (None, "cloudrun:e-1", True),
    (f"cloudrun:{EXEC}e-1", "cloudrun:e-1", True),
    (f"cloudrun:{EXEC}e-12", "cloudrun:e-1", False),            # suffix match is whole-segment
    (f"cloudrun:{EXEC}e-1", "cloudrun:", False),
    ("local:42", "cloudrun:e-1", False),
    (f"cloudrun:{EXEC}e-1", "local:42", False),
    ("local:42", "local:42", True),
])
def test_ref_matches(ref, execution, ok):
    assert wtoken.ref_matches(ref, execution) is ok


def test_stray_execution_process_exits_without_touching_the_build(active):
    """``python -m code0.worker run`` under mint mode for a build held by another execution."""
    b = active(f"cloudrun:{EXEC}code0-worker-00002")
    env = {k: v for k, v in os.environ.items() if k != "CODE0_BUILD_TOKEN"}
    env.update(CODE0_BUILD_TOKEN_SOURCE="mint", CLOUD_RUN_EXECUTION="code0-worker-00001",
               CODE0_INTERNAL_URL="http://127.0.0.1:9")
    r = subprocess.run([sys.executable, "-m", "code0.worker", "run", b.id], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 1 and "held by another execution" in r.stderr
    row = load(b.id)
    assert (row.status, row.bridge_token_hash, row.failure_kind) == ("running", OLD_HASH, None)
