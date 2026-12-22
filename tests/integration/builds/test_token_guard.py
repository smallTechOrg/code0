"""The "only this execution" guard — Phase 4 (slice 4B): enforced by the service when the worker redeems
its one-time claim (``builds/worker_ops.claim``), no longer by the worker minting its own token."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from code0.builds import queue, worker_ops
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow

EXEC = "projects/proj-x/locations/us-central1/jobs/code0-worker/executions/"
OLD_HASH = queue.hash_token("old-token")


def load_harness():
    import importlib.util
    from pathlib import Path

    name = "code0_tests_worker_harness"
    if name not in sys.modules:
        path = Path(__file__).resolve().parents[2] / "fixtures" / "worker_harness.py"
        spec = importlib.util.spec_from_file_location(name, path)
        sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[name])
    return sys.modules[name]


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


@pytest.fixture
def active(make_build):
    """``active(runner_ref)`` → (build, claim code) for a running build."""
    def _make(runner_ref):
        b = make_build(status="running", runner_ref=runner_ref, bridge_token_hash=OLD_HASH,
                       started_at=utcnow(), heartbeat_at=utcnow())
        with session_scope() as s:
            code = worker_ops.issue_claim(s.get(Build, b.id))
        return b, code
    return _make


def claim(build_id, code, execution):
    with session_scope() as s:
        return worker_ops.claim(s, build_id, code, execution)


def test_cloudrun_execution_must_match_runner_ref(active):
    b, code = active(f"cloudrun:{EXEC}code0-worker-00002")
    with pytest.raises(worker_ops.ClaimRefused):
        claim(b.id, code, "cloudrun:code0-worker-00001")                  # a stray old execution
    row = load(b.id)
    assert row.bridge_token_hash == OLD_HASH and row.claim_hash          # nothing hijacked, claim kept
    out = claim(b.id, code, "cloudrun:code0-worker-00002")               # the resume execution
    assert load(b.id).bridge_token_hash == queue.hash_token(out["token"])


def test_unset_runner_ref_allows_the_first_execution(active):
    b, code = active(None)                    # dispatcher hasn't recorded the execution yet
    assert claim(b.id, code, "cloudrun:code0-worker-00009")["token"]


def test_local_ref_is_matched_by_pid(active):
    mine, code = active(f"local:{os.getpid()}")
    other, code2 = active("local:1")
    assert claim(mine.id, code, f"local:{os.getpid()}")["token"]
    with pytest.raises(worker_ops.ClaimRefused):
        claim(other.id, code2, f"local:{os.getpid()}")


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
    assert worker_ops.ref_matches(ref, execution) is ok


def test_stray_execution_process_exits_without_touching_the_build(active, tmp_path, monkeypatch):
    """``python -m code0.worker run`` with a valid claim but as another execution: exit 1, untouched."""
    harness = load_harness()
    service = harness.start_live_service(monkeypatch)
    try:
        b, code = active(f"cloudrun:{EXEC}code0-worker-00002")
        env = harness.worker_env(service.url, code, {"CLOUD_RUN_EXECUTION": "code0-worker-00001"})
        r = subprocess.run([sys.executable, "-m", "code0.worker", "run", b.id], env=env,
                           capture_output=True, text=True, timeout=60)
    finally:
        service.stop()
    assert r.returncode == 1 and "claim refused" in r.stderr
    row = load(b.id)
    assert (row.status, row.bridge_token_hash, row.failure_kind) == ("running", OLD_HASH, None)
    assert code not in r.stdout + r.stderr                               # never logged
