"""Usage-limit pause + auto-resume (each §7 shape), transient retries, failure taxonomy, demo repair —
the worker as a DB-less subprocess over the internal API (slice 4B); waits / demo checks call back
into the test process."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta

import pytest

from code0 import prompts

RESUME_PROMPT = prompts.render("resume_after_limit")


def _statuses(h, build_id):
    return [e["detail"]["status"] for e in h.build_events(build_id) if e["kind"] == "status"]


def _claude_status(tenant="smalltech"):
    from code0.db.engine import session_scope
    from code0.db.models import ClaudeStatus

    with session_scope() as s:
        row = s.get(ClaudeStatus, tenant)
        return (row.state, row.resets_at, row.message) if row else None


@pytest.mark.parametrize("stream, shape", [
    ("build_limit_event.jsonl", 1),
    ("build_limit_legacy.jsonl", 2),
    ("build_limit_text.jsonl", 3),
    ("build_limit_notime.jsonl", 4),
])
def test_usage_limit_pauses_checkpoints_and_parks(fake_claude, running_build, h, stream, shape):
    """Phase 5 (H3, spec/agent.md §4.10): the worker no longer sleeps through the pause — it pauses,
    checkpoints, parks the build and exits 0; a new worker resumes it after the reset
    (tests/integration/worker/test_pause_exit_worker.py)."""
    from code0.db.models import utcnow

    fake_claude.use(h.STREAMS / stream, resume=h.STREAMS / "build_resume_ok.jsonl")
    b, token = running_build()
    wait = h.WaitRecorder()
    before = utcnow()
    status = h.run_worker(b.id, token, verify=h.VerifyStub([(True, None, "")]), wait=wait)

    assert status == "parked" and h.last.returncode == 0
    (paused,) = [e for e in h.build_events(b.id) if e["kind"] == "paused"]
    assert paused["title"].startswith("Paused: Claude usage limit, resumes ~")
    assert paused["detail"]["shape"] == shape
    resets_at = datetime.fromisoformat(paused["detail"]["resets_at"])
    paused_until = datetime.fromisoformat(paused["detail"]["paused_until"])
    legacy = datetime.fromtimestamp(1796336400, UTC)
    if shape == 2 and legacy < before:
        # The fixture's absolute reset time has passed: the service clamps a past reset / pause-until
        # to "now" (4B audit hardening), so both read as ~now.
        assert before - timedelta(seconds=2) <= resets_at <= utcnow() + timedelta(seconds=5)
        assert timedelta(0) <= paused_until - resets_at <= timedelta(seconds=60)
    else:
        assert paused_until - resets_at == timedelta(seconds=60)
    if shape == 2:
        if legacy >= before:
            assert resets_at == legacy
    elif shape == 1:
        assert before - timedelta(seconds=2) <= resets_at <= utcnow() + timedelta(seconds=5)
    elif shape == 3:
        assert resets_at.astimezone(__import__("zoneinfo").ZoneInfo("Europe/London")).hour == 15
        assert timedelta(0) < resets_at - before <= timedelta(days=1)
    else:
        assert timedelta(minutes=29) < resets_at - before <= timedelta(minutes=31)
    # parked: still paused (slot held), no worker, no token; tenant Claude status limited
    row = h.build_row(b.id)
    assert row.status == "paused" and row.parked_at is not None and row.paused_until == paused_until
    assert (row.runner_ref, row.heartbeat_at, row.bridge_token_hash) == (None, None, None)
    assert row.resume_attempts == 0 and row.claude_session_id == "fake-session-0001"
    cs = _claude_status()
    assert cs[0] == "limited" and cs[1] == resets_at
    # no in-process wait, no second CLI call, no resume yet
    assert wait.calls == []
    assert len(fake_claude.calls()) == 1
    assert _statuses(h, b.id) == ["paused"]
    assert "resumed" not in [e["kind"] for e in h.build_events(b.id)]


def test_limit_paused_past_a_day_fails_usage_limit_stuck(fake_claude, running_build, h):
    fake_claude.use(h.STREAMS / "build_limit_text.jsonl")
    b, token = running_build(paused_seconds=24 * 3600 - 10)
    status = h.run_worker(b.id, token, wait=h.WaitRecorder())
    assert status == "failed"
    row = h.build_row(b.id)
    assert row.failure_kind == "usage_limit_stuck"
    assert row.failure_reason == "Claude's usage limit kept this build paused for more than a day."
    assert len(fake_claude.calls()) == 1


def test_transient_errors_retry_three_times_then_fail(fake_claude, running_build, h):
    fake_claude.use(h.STREAMS / "build_transient.jsonl", resume=h.STREAMS / "build_transient.jsonl")
    b, token = running_build()
    wait = h.WaitRecorder()
    assert h.run_worker(b.id, token, wait=wait) == "failed"
    assert wait.calls == [120.0, 240.0, 480.0]
    assert len(fake_claude.calls()) == 4
    row = h.build_row(b.id)
    assert row.failure_kind == "transient_exhausted"
    assert "API Error: 529" in row.output_tail


def test_transient_then_success(fake_claude, running_build, h):
    fake_claude.use(h.STREAMS / "build_transient.jsonl", resume=h.STREAMS / "build_resume_ok.jsonl")
    b, token = running_build()
    assert h.run_worker(b.id, token, wait=h.WaitRecorder(),
                        verify=h.VerifyStub([(True, None, "")])) == "succeeded"
    notes = [e["title"] for e in h.build_events(b.id) if e["kind"] == "note"]
    assert "Claude's service is busy — retrying in 2 min" in notes


@pytest.mark.parametrize("stream, kind, reason, tail_has", [
    ("build_max_turns.jsonl", "max_turns", "The build ran out of steps before finishing.",
     ["Still working on the tests.", "1 failed, 4 passed", "PRIVATE-NARRATION-LAST: one more try."]),
    ("build_crash.jsonl", "crashed", "The Claude session stopped unexpectedly (exit code 1).",
     ["Starting the build.", "fatal: the CLI crashed (simulated)"]),
    ("build_auth.jsonl", "auth", "Claude isn't signed in (the owner's Pro login expired or was "
     "revoked). Ask a code0 admin to refresh it.", ["Invalid API key"]),
    ("build_blocked.jsonl", "agent_blocked",
     "The build agent got stuck: the brief requires a paid SMS gateway.", ["The brief needs a paid SMS API."]),
])
def test_failures_get_kind_sentence_and_readable_tail(fake_claude, running_build, h, stream, kind,
                                                      reason, tail_has):
    fake_claude.use(h.STREAMS / stream)
    b, token = running_build()
    assert h.run_worker(b.id, token) == "failed"
    row = h.build_row(b.id)
    assert row.failure_kind == kind and row.failure_reason == reason
    tail = row.output_tail or ""
    for text in tail_has:
        assert text in tail
    assert "SECRET-THINKING" not in tail and len(tail.splitlines()) <= 40
    assert row.finished_at is not None and row.demo_status == "none"
    evs = h.build_events(b.id)
    failed = [e for e in evs if e["kind"] == "failed"]
    assert len(failed) == 1 and failed[0]["title"] == f"Failed: {reason}"
    assert "stage:verify" not in [f"stage:{e['detail'].get('stage')}" for e in evs if e["kind"] == "stage"]


def test_cli_missing(fake_claude, running_build, h, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_CLAUDE_BIN", "/nonexistent/claude-cli")
    reset_settings()
    b, token = running_build()
    assert h.run_worker(b.id, token) == "failed"
    row = h.build_row(b.id)
    assert row.failure_kind == "cli_missing"
    assert row.failure_reason == "code0 couldn't find the Claude CLI on the build machine."


def test_missing_manifest_is_repaired_by_resuming(fake_claude, running_build, h):
    fake_claude.use(h.STREAMS / "build_no_manifest.jsonl", resume=h.STREAMS / "build_resume_ok.jsonl")
    b, token = running_build()
    verify = h.VerifyStub([(True, None, "")])
    assert h.run_worker(b.id, token, verify=verify) == "succeeded"
    calls = fake_claude.calls()
    assert len(calls) == 2 and "--resume" in calls[1]["argv"]
    assert calls[1]["stdin"].startswith("code0 tried to start your app as a demo and it failed: "
                                        "code0.json is missing")
    assert f"/apps/{b.id}/" in calls[1]["stdin"]
    assert verify.calls == [b.id]
    titles = [e["title"] for e in h.build_events(b.id)]
    assert "Demo check failed — asking the agent to fix it (1 of 2)" in titles
    assert "Resumed to fix the demo" in titles


def test_manifest_never_written_fails_no_manifest_after_two_repairs(fake_claude, running_build, h):
    fake_claude.use(h.STREAMS / "build_no_manifest.jsonl", resume=h.STREAMS / "build_no_manifest.jsonl")
    b, token = running_build()
    assert h.run_worker(b.id, token) == "failed"
    assert len(fake_claude.calls()) == 3
    row = h.build_row(b.id)
    assert row.failure_kind == "no_manifest"
    assert row.failure_reason == ("The app was built but code0 doesn't know how to start it "
                                  "(no valid code0.json).")
    assert "code0.json is missing" in row.output_tail


def test_demo_that_never_boots_fails_after_two_repairs(fake_claude, running_build, h):
    fake_claude.use(h.STREAMS / "build_resume_ok.jsonl", resume=h.STREAMS / "build_resume_ok.jsonl")
    b, token = running_build()
    bad = (False, f"the app did not answer HTTP 200 at /apps/{b.id}/healthz", "ImportError: boom")
    verify = h.VerifyStub([bad, bad, bad])
    assert h.run_worker(b.id, token, verify=verify) == "failed"
    calls = fake_claude.calls()
    assert len(calls) == 3 and len(verify.calls) == 3
    assert "ImportError: boom" in calls[1]["stdin"] and "did not answer HTTP 200" in calls[1]["stdin"]
    row = h.build_row(b.id)
    assert row.failure_kind == "demo_boot_failed"
    assert row.failure_reason == "The app was built but wouldn't start as a demo."
    assert "ImportError: boom" in row.output_tail


def test_bundle_upload_failing_three_times_is_storage_error(fake_claude, running_build, h):
    fake_claude.use(h.STREAMS / "build_happy.jsonl")
    b, token = running_build()
    assert h.run_worker(b.id, token, faults={"put_file": "oserror"}) == "failed"
    row = h.build_row(b.id)
    assert row.failure_kind == "storage_error" and row.failure_reason == "code0 couldn't save the work."
    # 5G (H5) + audit L3: the commit's checkpoint runs on the background uploader (3 tries). If its
    # failure surfaces on a line / at the turn end, that is all (3); otherwise the success path's
    # synchronous checkpoint after the drain is its own attempt (3 more) and raises storage_error.
    assert set(h.last.fault_calls) == {f"builds/{b.id}/repo.bundle"}
    assert len(h.last.fault_calls) in (3, 6), h.last.fault_calls


def test_worker_resumes_an_existing_session(fake_claude, running_build, h):
    """A build that already has a session id is driven with --resume + the resume prompt."""
    fake_claude.use(h.STREAMS / "build_resume_ok.jsonl")
    b, token = running_build(claude_session_id="fake-session-0001")
    # the session's transcript exists for the workspace (the fake CLI, like the real one, needs it)
    from code0.worker import claude_session
    from code0.worker.workspace import workspace_dir

    transcript = claude_session.project_dir(workspace_dir(b.id)) / "fake-session-0001.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n")
    assert h.run_worker(b.id, token, verify=h.VerifyStub([(True, None, "")])) == "succeeded"
    (call,) = fake_claude.calls()
    assert "--resume" in call["argv"] and call["stdin"] == RESUME_PROMPT
    kinds = [e["kind"] for e in h.build_events(b.id)]
    assert "resumed" in kinds and "stage" not in kinds[:1]


def test_inactive_build_is_left_alone(fake_claude, make_build, h):
    """A claim for a build that doesn't hold its slot is refused: the worker exits 1, nothing changes."""
    b = make_build(status="cancelled")
    claim = h.issue_claim(b.id)
    assert h.run_worker(b.id, claim) == "exit:1"
    assert "claim refused" in h.last.output
    assert fake_claude.calls() == []
    row = h.build_row(b.id)
    assert (row.status, row.bridge_token_hash, row.last_seq) == ("cancelled", None, 0)


def test_missing_or_wrong_claim_exits_without_touching_the_build(fake_claude, running_build, h):
    b, claim = running_build()
    assert h.run_worker(b.id, "") == "exit:1"
    assert "no claim code" in h.last.output
    assert h.run_worker(b.id, "not-the-claim-" + "x" * 30) == "exit:1"
    assert fake_claude.calls() == []
    row = h.build_row(b.id)
    assert (row.status, row.bridge_token_hash, row.failure_kind) == ("running", None, None)
    assert row.claim_hash is not None                  # the real claim is still unused


def test_near_limit_warning_sets_claude_status_without_pausing(fake_claude, running_build, h, tmp_path):
    import json as _json

    lines = (h.STREAMS / "build_resume_ok.jsonl").read_text().splitlines()
    warning = {"type": "rate_limit_event", "session_id": "{{session_id}}",
               "rate_limit_info": {"status": "allowed_warning", "resetsAt": 4102444800,
                                   "rateLimitType": "five_hour"}}
    stream = tmp_path / "near.jsonl"
    stream.write_text("\n".join([lines[0], _json.dumps(warning), *lines[1:]]) + "\n")
    fake_claude.use(stream)
    b, token = running_build()
    assert h.run_worker(b.id, token, verify=h.VerifyStub([(True, None, "")])) == "succeeded"
    state, resets_at, message = _claude_status()
    # the reported reset (year 2100) is clamped to at most now + 8 days (4B audit hardening)
    assert state == "near_limit"
    assert timedelta(days=8) - timedelta(minutes=5) <= resets_at - datetime.now(UTC) <= timedelta(days=8)
    assert message == "Close to the Claude usage limit"
    assert "paused" not in _statuses(h, b.id)


def test_heartbeat_is_written(fake_claude, running_build, h):
    from code0.db.models import utcnow

    fake_claude.use(h.STREAMS / "build_resume_ok.jsonl")
    b, token = running_build(heartbeat_at=utcnow() - timedelta(minutes=2))
    before = utcnow()
    h.run_worker(b.id, token, verify=h.VerifyStub([(True, None, "")]))
    assert h.build_row(b.id).heartbeat_at >= before
