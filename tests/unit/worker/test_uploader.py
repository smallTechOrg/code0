"""Phase 5 slice 5G (H5): ``worker/uploader.py`` — the latest-wins background uploader — and the checkpoint
job form (``Checkpointer.job``: ``state.json`` values captured at submit), spec/agent.md §4.9
"Non-blocking I/O". The last test drives ``BuildWorker`` in process: a bundle upload failing 3× runs on
the uploader thread and surfaces as ``failed storage_error`` on the main loop."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from code0.storage import LocalBucket, StorageError, bundle_key, state_key
from code0.worker import checkpoint, workspace
from code0.worker.uploader import LatestWinsUploader


class Gate:
    """A job that records its run and blocks until released."""

    def __init__(self, name: str, log: list[str], gate: threading.Event | None = None):
        self.name, self.log, self.gate = name, log, gate
        self.started = threading.Event()

    def __call__(self):
        self.started.set()
        self.log.append(self.name)
        if self.gate is not None:
            assert self.gate.wait(10)


def test_three_submits_while_the_first_runs_run_twice_first_and_last():
    up = LatestWinsUploader("t")
    ran: list[str] = []
    release = threading.Event()
    first = Gate("first", ran, release)
    up.submit("checkpoint", first)
    assert first.started.wait(5)
    t0 = time.monotonic()
    for name in ("second", "third", "fourth"):
        up.submit("checkpoint", Gate(name, ran))     # replaces the pending one, returns at once
    assert time.monotonic() - t0 < 0.1
    assert up.busy
    release.set()
    assert up.drain(5) is True
    assert ran == ["first", "fourth"]
    assert up.runs == 2 and up.replaced == 2
    up.close()


def test_kinds_have_their_own_slot():
    up = LatestWinsUploader("t")
    ran: list[str] = []
    release = threading.Event()
    first = Gate("a1", ran, release)
    up.submit("a", first)
    assert first.started.wait(5)
    up.submit("a", Gate("a2", ran))
    up.submit("b", Gate("b1", ran))
    up.submit("a", Gate("a3", ran))
    release.set()
    assert up.drain(5)
    assert ran[0] == "a1" and sorted(ran[1:]) == ["a3", "b1"]
    up.close()


def test_drain_times_out_while_a_job_is_stuck_then_succeeds_once_it_finishes():
    up = LatestWinsUploader("t")
    release = threading.Event()
    job = Gate("stuck", [], release)
    up.submit("checkpoint", job)
    assert job.started.wait(5)
    t0 = time.monotonic()
    assert up.drain(0.3) is False
    assert 0.25 <= time.monotonic() - t0 < 2
    release.set()
    assert up.drain(5) is True and not up.busy
    up.close()


def test_drain_when_idle_returns_at_once():
    up = LatestWinsUploader("t")
    t0 = time.monotonic()
    assert up.drain(5) is True
    assert time.monotonic() - t0 < 0.1


def test_a_failing_job_is_raised_on_the_caller_thread_and_later_jobs_are_dropped():
    up = LatestWinsUploader("t")
    threads: list[str] = []

    def broken():
        threads.append(threading.current_thread().name)
        raise StorageError("bundle upload failed 3x")

    up.submit("checkpoint", broken)
    assert up.drain(5)
    assert up.failed and threads == ["code0-t"]           # it ran on the uploader thread
    with pytest.raises(StorageError, match="3x"):
        up.raise_if_failed()                              # …and is raised here, on the caller's
    ran: list[str] = []
    up.submit("checkpoint", Gate("after", ran))
    assert up.drain(5) and ran == []                      # the failure is final
    with pytest.raises(StorageError):
        up.raise_if_failed()                              # stays raised
    up.close()


def test_close_drops_pending_jobs():
    up = LatestWinsUploader("t")
    ran: list[str] = []
    release = threading.Event()
    first = Gate("first", ran, release)
    up.submit("checkpoint", first)
    assert first.started.wait(5)
    up.submit("checkpoint", Gate("pending", ran))
    release.set()
    up.close()
    time.sleep(0.1)
    assert ran == ["first"]
    up.submit("checkpoint", Gate("late", ran))            # after close: ignored
    assert ran == ["first"]


# ---- the checkpoint job form (state captured at submit) ------------------------------------------------


def _ws(settings):
    b = SimpleNamespace(id="b_uploadtest", title="T", brief="B", idea="i", phase1_path="p",
                        assumptions=[], scope="phase1")
    ws = workspace.prepare(b, "tok", settings)
    (ws / "a.txt").write_text("a")
    workspace.git(ws, "add", "-A")
    workspace.git(ws, "commit", "-q", "-m", "phase-1: a")
    return ws


def test_checkpoint_job_writes_the_state_captured_at_submit_and_registers_the_head(settings, tmp_path):
    ws = _ws(settings)
    bucket = LocalBucket(tmp_path / "bucket")
    asked: list[int] = []
    registered: list[str] = []
    cp = checkpoint.Checkpointer(ws, "b_uploadtest", bucket,
                                 lambda: asked.append(1) or {"claude_session_id": "late"},
                                 on_bundle=registered.append)
    live = {"claude_session_id": "s-1", "last_seq": 7, "stage": "phase", "phase": 1, "repairs": 0}
    job = cp.job(live)
    live.update(last_seq=99, phase=2)                    # the worker moves on before the job runs
    assert cp.due() is False                             # submitting restarted the periodic timer
    assert job() is True
    state = json.loads(bucket.get_bytes(state_key("b_uploadtest")))
    assert (state["claude_session_id"], state["last_seq"], state["phase"]) == ("s-1", 7, 1)
    assert asked == []                                   # the state callable is not asked
    head = workspace.git(ws, "rev-parse", "HEAD").stdout.strip()
    assert state["head"] == head and registered == [head]
    assert bucket.exists(bundle_key("b_uploadtest"))
    # refs unchanged → no bundle, no registration
    assert cp.job({"claude_session_id": "s-1"})() is False
    assert registered == [head]
    # the synchronous form still asks the callable
    assert cp.snapshot(force=True) is True and asked == [1]
    assert registered == [head, head]


def test_a_job_failing_three_times_raises_storage_error_in_the_job(settings, tmp_path):
    ws = _ws(settings)

    class Broken(LocalBucket):
        def put_file(self, key, src):
            raise OSError("disk full")

    registered: list[str] = []
    cp = checkpoint.Checkpointer(ws, "b_uploadtest", Broken(tmp_path / "b"), sleep=lambda s: None,
                                 on_bundle=registered.append)
    up = LatestWinsUploader("t")
    up.submit("checkpoint", cp.job({"claude_session_id": None}))
    assert up.drain(5)
    with pytest.raises(StorageError):
        up.raise_if_failed()
    assert registered == []
    up.close()


# ---- the worker: storage failure 3× → failed storage_error on the main loop ------------------------------


def test_storage_failure_three_times_surfaces_as_storage_error_on_the_main_loop(fake_claude, settings,
                                                                                tmp_path):
    from code0.worker import api as wapi
    from code0.worker import session as wsession

    puts: list[tuple[str, str]] = []

    class Broken(LocalBucket):
        def put_file(self, key, src):
            puts.append((key, threading.current_thread().name))
            raise OSError("disk full")

    class Api:
        retry_budget_s = 30.0

        def __init__(self):
            self.events, self.transitions = [], []

        def heartbeat(self, *, budget_s=None):
            return {"status": "running", "cancel_requested": False}

        def post_events(self, events, stage=None, *, budget_s=None):
            self.events += [e for e in events if e not in self.events]
            return len(self.events)

        def events_since(self, since=0):
            return []

        def state(self):
            return {"status": "running", "last_seq": len(self.events), "stage": None,
                    "resume_attempts": 0, "claude_session_id": None}

        def set_session(self, sid, *, budget_s=None):
            pass

        def claude_status(self, payload, *, budget_s=None):
            pass

        def checkpoint(self, head, *, budget_s=None):
            raise AssertionError("no bundle was stored: nothing to register")

        def transition(self, payload):
            self.transitions.append(dict(payload, _thread=threading.current_thread().name))
            return {"applied": True, "status": payload["to"]}

    def ok_verify(build_id, storage):
        raise AssertionError("the demo check never runs after a storage failure")

    streams = __import__("pathlib").Path(__file__).resolve().parents[2] / "fixtures" / "streams"
    claim = wapi.Claim(token="bridge-token", build=wapi.WorkerBuild(
        id="b_uploadfail", tenant="smalltech", title="Todo", brief="A todo list.",
        phase1_path="add a todo"))
    checkpoint.RETRY_S, saved = 0.01, checkpoint.RETRY_S
    try:
        fake_claude.use(streams / "build_happy.jsonl")
        api = Api()
        bucket = Broken(settings.data_path / "bucket")
        status = wsession.BuildWorker(claim, api, storage=bucket, verify=ok_verify).run()
    finally:
        checkpoint.RETRY_S = saved
    assert status == "failed"
    (t,) = api.transitions
    assert (t["to"], t["failure_kind"], t["_thread"]) == ("failed", "storage_error", "MainThread")
    assert {k for k, _ in puts} == {bundle_key("b_uploadfail")}
    assert all(name.startswith("code0-uploader") for _, name in puts[:3])   # never on the reader thread
    # 5G audit L3: unless the failure was already raised after the turn, the final snapshot after the
    # CLI exited is still attempted (its own 3 tries, main thread) instead of re-raising the stored error
    assert len(puts) in (3, 6) and all(name == "MainThread" for _, name in puts[3:])
