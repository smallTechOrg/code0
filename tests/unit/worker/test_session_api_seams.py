"""``BuildWorker`` over a fake internal API, in process (slice 4B): the iterate seam (§4.8 stubs from 4A
monkeypatched), the Claude env from the claim, buffered/idempotent events on an outage, and stopping
when the service says the build ended. The real API is covered by the integration suites."""

from __future__ import annotations

import logging
import shutil

import pytest

from code0.storage.local import LocalBucket
from code0.worker import api as wapi
from code0.worker import session as wsession
from code0.worker.highlights import Highlight

STREAMS = __import__("pathlib").Path(__file__).resolve().parents[2] / "fixtures" / "streams"


class FakeApi:
    """In-memory stand-in for ``WorkerApi`` (no HTTP)."""

    def __init__(self, *, fail_events: int = 0, gone_on_heartbeat: bool = False,
                 final_status: str = "succeeded"):
        self.retry_budget_s = 30.0
        self.events: list[dict] = []
        self.posts: list[list[str]] = []
        self.transitions: list[dict] = []
        self.sessions: list[str] = []
        self.status = "running"
        self.fail_events = fail_events
        self.gone_on_heartbeat = gone_on_heartbeat
        self.final_status = final_status

    def heartbeat(self, *, budget_s=None):
        if self.gone_on_heartbeat:
            self.status = self.final_status
            raise wapi.ApiGone("POST heartbeat: HTTP 409")
        return {"status": self.status, "cancel_requested": False}

    def post_events(self, events, stage=None, *, budget_s=None):
        self.posts.append([e["idem"] for e in events])
        if self.fail_events:
            self.fail_events -= 1
            raise wapi.ApiUnavailable("POST events: HTTP 503")
        seen = {e["idem"] for e in self.events}
        self.events += [e for e in events if e["idem"] not in seen]
        return len(self.events)

    def events_since(self, since=0):
        return [{"seq": i + 1, **e} for i, e in enumerate(self.events)]

    def state(self):
        return {"status": self.status, "last_seq": len(self.events), "stage": None,
                "resume_attempts": 0, "claude_session_id": None}

    def set_session(self, sid, *, budget_s=None):
        self.sessions.append(sid)

    def claude_status(self, payload, *, budget_s=None):
        pass

    def checkpoint(self, head, *, budget_s=None):
        self.checkpoints = getattr(self, "checkpoints", []) + [head]

    def transition(self, payload):
        self.transitions.append(payload)
        if payload["to"] in ("succeeded", "failed", "cancelled"):
            self.status = payload["to"]
        return {"applied": True, "status": self.status}

    def grants(self, ops):  # pragma: no cover - storage is a LocalBucket here
        raise AssertionError("no grants expected")

    def close(self):
        pass


def make_claim(**build) -> wapi.Claim:
    fields = dict(id="b_seamtest01", tenant="smalltech", title="Todo", brief="A todo list.",
                  phase1_path="add a todo", assumptions=["one user"])
    fields.update(build)
    return wapi.Claim(token="bridge-token-xyz", build=wapi.WorkerBuild(**fields),
                      claude_env={"CLAUDE_CODE_OAUTH_TOKEN": "tenant-oauth"},
                      config=wapi.ClaimConfig(answer_timeout_min=7))


def ok_verify(build_id, storage):
    from code0.demos.launcher import VerifyResult

    return VerifyResult(True, None, "")


@pytest.fixture
def bucket(settings):
    return LocalBucket(settings.data_path / "bucket")


def test_iterate_revision_without_a_checkpoint_uses_the_iterate_seam(fake_claude, bucket, settings,
                                                                    monkeypatch, caplog):
    from code0.worker import workspace

    calls = {}

    def prepare_workspace(build, token, s, storage):
        calls["prepare"] = (build.id, build.parent_build_id, token, storage is bucket,
                            s.answer_timeout_min)
        return workspace.prepare(build, token, s)

    def render_prompt(build, s):
        calls["prompt"] = build.change_request
        return f"ITERATE: {build.change_request}"

    monkeypatch.setattr(wsession.worker_iterate, "prepare_workspace", prepare_workspace)
    monkeypatch.setattr(wsession.worker_iterate, "render_prompt", render_prompt)
    envs = []
    real_child_env = wsession.cli.child_env
    monkeypatch.setattr(wsession.cli, "child_env",
                        lambda *a, **kw: envs.append(kw.get("credential_env")) or real_child_env(*a, **kw))
    fake_claude.use(STREAMS / "build_resume_ok.jsonl")
    caplog.set_level(logging.INFO)
    api = FakeApi()
    claim = make_claim(parent_build_id="b_parent0001", revision=2, change_request="add a footer")

    status = wsession.BuildWorker(claim, api, storage=bucket, verify=ok_verify).run()

    assert status == "succeeded"
    assert calls["prepare"] == ("b_seamtest01", "b_parent0001", "bridge-token-xyz", True, 7.0)
    assert calls["prompt"] == "add a footer"
    (call,) = fake_claude.calls()
    assert call["stdin"] == "ITERATE: add a footer" and "--resume" not in call["argv"]
    kinds = [r.kind for r in caplog.records if r.getMessage() == "claude_call"]
    assert kinds == ["iterate"]
    assert envs and all(e == {"CLAUDE_CODE_OAUTH_TOKEN": "tenant-oauth"} for e in envs)
    assert [t["to"] for t in api.transitions] == ["succeeded"]


def test_iterate_revision_with_its_own_checkpoint_restores_it_instead(fake_claude, bucket, settings,
                                                                     monkeypatch):
    from code0.worker import claude_session, workspace
    from code0.worker.checkpoint import Checkpointer

    def no_base_bundle(*a, **kw):
        raise AssertionError("the revision's own checkpoint wins over base.bundle")

    monkeypatch.setattr(wsession.worker_iterate, "prepare_workspace", no_base_bundle)
    monkeypatch.setattr(wsession.worker_iterate, "render_prompt", lambda b, s: "ITERATE PROMPT")
    claim = make_claim(parent_build_id="b_parent0001", revision=2, change_request="x",
                       resume_attempts=1)
    ws = workspace.prepare(claim.build, "tok", settings)
    (ws / "README.md").write_text("hi\n")
    workspace.git(ws, "add", "-A")
    workspace.git(ws, "commit", "-q", "-m", "revision 2: first commit")
    assert Checkpointer(ws, claim.build.id, bucket, lambda: {"claude_session_id": None}).snapshot(force=True)
    shutil.rmtree(ws)
    shutil.rmtree(claude_session.config_dir() / "projects", ignore_errors=True)
    fake_claude.use(STREAMS / "build_resume_ok.jsonl")
    api = FakeApi()

    assert wsession.BuildWorker(claim, api, storage=bucket, verify=ok_verify).run() == "succeeded"
    (call,) = fake_claude.calls()
    assert call["stdin"].startswith("ITERATE PROMPT\n\n")              # restart carries the resume context
    assert "You were interrupted" in call["stdin"]
    assert workspace.git(ws, "log", "--format=%s").stdout.splitlines()[-1] == "revision 2: first commit"
    assert [e["title"] for e in api.events if e["kind"] == "resumed"] == ["Resumed from checkpoint"]


def test_events_survive_an_outage_and_are_resent_with_the_same_idem_keys(fake_claude, bucket,
                                                                        settings):
    fake_claude.use(STREAMS / "build_resume_ok.jsonl")
    api = FakeApi(fail_events=2)
    status = wsession.BuildWorker(make_claim(), api, storage=bucket, verify=ok_verify).run()
    assert status == "succeeded"
    first, second, third = api.posts[:3]
    assert second[:len(first)] == first and third[:len(second)] == second   # re-sent, same keys
    idems = [e["idem"] for e in api.events]
    assert len(idems) == len(set(idems)) and len(idems) >= 3          # delivered once each
    assert [int(i.rsplit(":", 1)[1]) for i in idems] == sorted(int(i.rsplit(":", 1)[1]) for i in idems)


def test_service_saying_the_build_ended_stops_the_worker_without_a_transition(fake_claude, bucket,
                                                                              settings):
    fake_claude.use(STREAMS / "build_slow.jsonl")
    api = FakeApi(gone_on_heartbeat=True, final_status="cancelled")
    status = wsession.BuildWorker(make_claim(), api, storage=bucket, verify=ok_verify).run()
    assert status == "cancelled"
    assert api.transitions == []


def test_pending_events_are_bounded_dropping_progress_and_notes_first():
    """5G: the bounded buffer moved into the sender thread (``worker/sender.py``), same rule."""
    from code0.worker.sender import bound_pending

    pending = ([{"idem": f"e:{i}", "kind": "stage"} for i in range(3)]
               + [{"idem": f"p:{i}", "kind": "progress"} for i in range(998)]
               + [{"idem": "n:0", "kind": "note"}, {"idem": "c:0", "kind": "commit"}])
    assert bound_pending(pending) == 3
    kinds = [e["kind"] for e in pending]
    assert len(pending) == wsession.PENDING_EVENTS_MAX
    assert kinds.count("stage") == 3 and kinds.count("commit") == 1   # milestones kept
    assert pending[3]["idem"] == "p:3"                                 # p:0–p:2 (oldest) dropped


def test_worker_settings_apply_the_claim_config(settings):
    claim = make_claim()
    claim.config = wapi.ClaimConfig(answer_timeout_min=60, build_model="opus", build_effort="high",
                                    harness_mode="skillfile", build_max_hours=2, internal_url="http://svc:1")
    s = wsession.worker_settings(settings, claim)
    assert (s.answer_timeout_min, s.build_model, s.build_effort, s.harness_mode, s.build_max_hours,
            s.effective_internal_url) == (60, "opus", "high", "skillfile", 2, "http://svc:1")
    assert settings.build_model == "claude-sonnet-5-5" and settings.build_effort == "low"
    assert settings.internal_url != "http://svc:1"


def test_highlight_kinds_sent_are_worker_kinds_only():
    from code0.builds.worker_ops import WORKER_EVENT_KINDS

    assert {"stage", "progress", "subagent", "gate_pass", "gate_fail", "commit", "note",
            "resumed"} == {k.value for k in WORKER_EVENT_KINDS}
    assert Highlight("note", "x", {}).kind in WORKER_EVENT_KINDS


def test_idem_keys_differ_across_executions_even_with_a_reused_pid(bucket, settings, monkeypatch):
    """4B audit hardening: ``local:<pid>:<n>`` repeated when the OS reused a pid for a later execution
    of the same build, so its first events were silently dropped as duplicates. Each worker run adds
    its own uuid4 to the key."""
    monkeypatch.setattr(wsession, "current_execution", lambda: "local:4242")   # the same pid twice
    keys = []
    for _ in range(2):
        api = FakeApi()
        w = wsession.BuildWorker(make_claim(), api, storage=bucket, verify=ok_verify)
        w._post([Highlight("note", "a", {}), Highlight("note", "b", {})])
        assert w.sender.flush(budget_s=5)                  # 5G: the sender thread delivers them
        w.sender.close()
        keys.append([e["idem"] for e in api.events])
    first, second = keys
    assert len(first) == len(second) == 2
    assert not set(first) & set(second)
    for run in keys:
        execution, run_id, n = run[0].rsplit(":", 2)[0], run[0].split(":")[2], run[0].rsplit(":", 1)[1]
        assert execution == "local:4242" and len(run_id) == 32 and n == "1"
        assert run[1].rsplit(":", 1)[0] == run[0].rsplit(":", 1)[0]          # one prefix per run
        assert all(len(k) <= 200 for k in run)                               # the server's idem limit


# ---- 5G audit: the wip ref only on the after-limit start (L2); the exit-path drains (L3) ----------------


def _checkpoint_with_wip(claim, bucket, settings):
    """A committed workspace with uncommitted work saved as ``refs/code0/wip``, checkpointed (the
    park's bundle) — then the local workspace is gone (a new machine)."""
    from code0.worker import claude_session, wip, workspace
    from code0.worker.checkpoint import Checkpointer

    ws = workspace.prepare(claim.build, "tok", settings)
    (ws / "README.md").write_text("hi\n")
    workspace.git(ws, "add", "-A")
    workspace.git(ws, "commit", "-q", "-m", "phase-1: first commit")
    (ws / "draft.py").write_text("DRAFT = 1\n")
    assert wip.save(ws)
    assert Checkpointer(ws, claim.build.id, bucket,
                        lambda: {"claude_session_id": None}).snapshot(force=True)
    shutil.rmtree(ws)
    shutil.rmtree(claude_session.config_dir() / "projects", ignore_errors=True)
    return ws


def test_crash_resume_restores_without_the_wip_ref(bucket, settings):
    from code0.worker import wip, workspace

    claim = make_claim(resume_attempts=1)
    ws = _checkpoint_with_wip(claim, bucket, settings)
    w = wsession.BuildWorker(claim, FakeApi(), storage=bucket, verify=ok_verify)
    try:
        assert w._restore() is not None
    finally:
        w.sender.close()
    assert workspace.git(ws, "rev-parse", "--verify", "-q", wip.WIP_REF, check=False).returncode != 0
    assert not (ws / "draft.py").exists()
    assert workspace.git(ws, "log", "--format=%s").stdout.strip() == "phase-1: first commit"


def test_after_limit_start_restores_and_applies_the_wip(bucket, settings):
    from code0.worker import wip, workspace

    claim = make_claim(after_limit=True)
    ws = _checkpoint_with_wip(claim, bucket, settings)
    w = wsession.BuildWorker(claim, FakeApi(), storage=bucket, verify=ok_verify)
    try:
        w._after_limit_start()
    finally:
        w.sender.close()
    assert (ws / "draft.py").read_text() == "DRAFT = 1\n"          # applied …
    assert workspace.git(ws, "rev-parse", "--verify", "-q", wip.WIP_REF, check=False).returncode != 0


class _StuckJob:
    """An uploader job that runs until released (a slow / hanging upload)."""

    def __init__(self):
        import threading

        self.started, self.release = threading.Event(), threading.Event()

    def __call__(self):
        self.started.set()
        assert self.release.wait(30)
        return True


def _worker_with_checkpointer(bucket, settings, api=None):
    from code0.worker import workspace

    claim = make_claim()
    w = wsession.BuildWorker(claim, api or FakeApi(), storage=bucket, verify=ok_verify)
    w.ws = workspace.prepare(claim.build, "tok", settings)
    w.checkpointer = wsession.Checkpointer(w.ws, claim.build.id, bucket,
                                           lambda: {"claude_session_id": None})
    return w


def test_cancel_drains_the_uploader_for_a_short_budget_only(bucket, settings, monkeypatch):
    import time as _time

    drains: list[float] = []
    w = _worker_with_checkpointer(bucket, settings)
    real_drain = w.uploader.drain
    monkeypatch.setattr(w.uploader, "drain", lambda t: drains.append(t) or real_drain(0.2))
    snaps: list[dict] = []
    monkeypatch.setattr(w.checkpointer, "snapshot", lambda **kw: snaps.append(kw) or True)
    stuck = _StuckJob()
    w.uploader.submit("checkpoint", stuck)
    assert stuck.started.wait(5)
    try:
        t0 = _time.monotonic()
        assert w._stopped() == "cancelled"
        assert _time.monotonic() - t0 < 5
    finally:
        stuck.release.set()
        w.uploader.close()
        w.sender.close()
    assert drains == [wsession.CANCEL_DRAIN_S] and wsession.CANCEL_DRAIN_S <= 30
    assert snaps == []                         # the stuck upload is left alone, no waiting on its lock
    assert w.api.transitions[-1]["to"] == "cancelled"


def test_fail_keeps_the_long_drain(bucket, settings, monkeypatch):
    drains: list[float] = []
    w = _worker_with_checkpointer(bucket, settings)
    monkeypatch.setattr(w.uploader, "drain", lambda t: drains.append(t) or True)
    try:
        assert w._fail(wsession.FailureKind.internal) == "failed"
    finally:
        w.sender.close()
    assert drains == [wsession.DRAIN_S]


def test_a_failed_uploader_does_not_skip_the_final_snapshot(bucket, settings):
    """L3: a background checkpoint that already failed 3× is not re-raised in place of the final
    snapshot — the snapshot is its own attempt and lands."""
    from code0.storage import StorageError, state_key

    w = _worker_with_checkpointer(bucket, settings)

    def broken():
        raise StorageError("upload failed 3x")

    w.uploader.submit("checkpoint", broken)
    assert w.uploader.drain(5) and w.uploader.failed
    try:
        assert w._final_checkpoint(force=True, final=True) is True
        assert bucket.exists(state_key(w.build_id))
        calls: list[dict] = []
        real = w.checkpointer.snapshot
        w.checkpointer.snapshot = lambda **kw: calls.append(kw) or real(**kw)
        assert w._fail(wsession.FailureKind.storage_error) == "failed"   # the exit path too
        assert calls == [{"force": False, "final": True}]
    finally:
        w.uploader.close()
        w.sender.close()
