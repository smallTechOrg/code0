"""R3-E required tests 2, 3, 4 (the worker half) and the revise round of 5 — the plan session: the real worker
(a subprocess with no database access, over the internal API) drives the fake CLI against a live service.
Chromium is real (Playwright) except where a test hides it."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys

import pytest

from code0 import events
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow
from code0.storage import bundle_key, get_storage, state_key
from code0.worker import workspace

PNG_SIG = b"\x89PNG\r\n\x1a\n"
DISALLOWED = ["AskUserQuestion", "Write", "Edit", "MultiEdit", "NotebookEdit"]


def _scenario_plan(path, n=-1):
    """The plan JSON a scenario stream ends with."""
    results = [json.loads(ln) for ln in path.read_text().splitlines() if '"type": "result"' in ln]
    text = results[n]["result"]
    return json.loads(text.split("CODE0_PLAN_BEGIN\n", 1)[1].split("\nCODE0_PLAN_END", 1)[0])


def _user_texts(prompt: str) -> list[str]:
    return re.findall(r"<user_text>(?!…)(.*?)</user_text>", prompt, re.S)


def _ws(build_id: str):
    from code0.config import get_settings

    return workspace.workspace_dir(build_id, get_settings())


@pytest.fixture
def planning(make_change, rt):
    """A repo change whose plan session is about to run: ``running`` + a claim code."""
    def _make(**kw):
        b = make_change("running", plan=None, plan_version=0, next_session="plan", **kw)
        return b, rt.go_running(b.id)

    return _make


def test_plan_session_stores_the_plan_and_parks_the_build(fake_claude, planning, run_worker, rt, tmp_path,
                                                          monkeypatch, make_build):
    # a queued build of the same pool: it dispatches the moment the plan session leaves its slot
    marks = tmp_path / "dispatched"
    marks.mkdir()
    monkeypatch.setenv("CODE0_WORKER_CMD", f"{shlex.quote(sys.executable)} -c "
                       + shlex.quote(f"import sys; open({str(marks)!r} + '/' + sys.argv[-1], 'w').write('x')"))
    from code0.config import reset_settings

    reset_settings()
    fake_claude.use(rt.STREAMS / "repo_change_ok")
    b, claim = planning()
    other = make_build(status="queued", queued_at=utcnow(), stage="queued", brief="b", title="queued mvp",
                       tenant="acme")

    status = run_worker(b.id, claim)

    assert status == "awaiting_approval", run_worker.last.output[-3000:]
    assert run_worker.last.returncode == 0
    row_b, rc = rt.load(b.id)
    assert row_b.status == "awaiting_approval" and row_b.stage == "awaiting_approval"
    assert row_b.bridge_token_hash.startswith("retired:")
    assert row_b.failure_kind is None
    # the stored plan is the scenario's
    assert rc.plan == _scenario_plan(rt.STREAMS / "repo_change_ok" / "repo_plan_1.jsonl")
    assert rc.plan_version == 1 and rc.next_session == "plan"
    assert rc.detected_test["command"] == "uv run pytest -q" and rc.detected_test["rule"]
    # the event the plan card and notifications hang on
    with session_scope() as s:
        evs = events.since(s, b.id, 0)
    needs = [e for e in evs if e.kind == "needs_you"]
    assert [e.detail for e in needs] == [{"plan": True, "plan_version": 1, "summary": rc.plan["summary"][:300],
                                          "files": len(rc.plan["files"])}]
    assert any(e.kind == "stage" and e.detail.get("stage") == "repo_plan"
               and e.title == "Reading the repository and planning" for e in evs)
    assert not any(e.kind == "stage" and e.detail.get("stage") == "build_started" for e in evs)
    # the mock picture
    assert rc.plan_mock_key == f"builds/{b.id}/shots/mock-1.png" and rc.plan_note is None
    png = get_storage().get_bytes(rc.plan_mock_key)
    assert png.startswith(PNG_SIG) and len(png) <= 5 * 1024 * 1024
    # a plan session takes no checkpoint
    assert not get_storage().exists(bundle_key(b.id)) and not get_storage().exists(state_key(b.id))
    # the CLI call
    (call,) = fake_claude.calls()
    argv = call["argv"]
    assert "--plugin-dir" not in argv and "--mcp-config" not in argv and "--strict-mcp-config" in argv
    i = argv.index("--disallowedTools")
    assert argv[i + 1:i + 6] == DISALLOWED and argv[i + 6] == "--strict-mcp-config"
    assert "--resume" not in argv
    prompt = call["stdin"]
    assert prompt.startswith(f"code0 REPO PLAN — change {b.id} on acme-org/greeter (default branch main at "
                             f"{rc.base_sha[:12]})")
    assert _user_texts(prompt) == ["Change the home heading to Hello there"]
    assert "code0 detected uv run pytest -q (rule: " in prompt
    assert "Feedback on earlier plans (newest last): (none)" in prompt
    assert "Your previous plan, for reference: (none)" in prompt
    # the worker never held a token and nothing of it reached the log
    assert "ghs_" not in run_worker.last.output
    # the queued build of the same pool dispatched through /finished
    assert (marks / other.id).exists(), run_worker.last.output[-2000:]


def test_the_workspace_is_on_the_change_branch_at_base_sha_and_the_tenants_gitignore_is_untouched(
        fake_claude, planning, run_worker, rt):
    fake_claude.use(rt.STREAMS / "repo_change_ok")
    b, claim = planning()
    assert run_worker(b.id, claim) == "awaiting_approval"
    _, rc = rt.load(b.id)
    ws = _ws(b.id)
    assert rt.git(ws, "rev-parse", "HEAD") == rc.base_sha
    assert rt.git(ws, "symbolic-ref", "--short", "HEAD") == f"code0/{b.id}"
    assert rt.git(ws, "status", "--porcelain") == ""
    assert not (ws / ".gitignore").exists()                         # the fixture repo has none: still none
    assert ".code0/" in (ws / ".git" / "info" / "exclude").read_text()
    assert (ws / ".code0" / "brief.md").is_file() and not (ws / ".code0" / "mcp.json").exists()
    assert rt.git(ws, "remote") == "" and rt.git(ws, "config", "user.email") == "code0@smalltech.in"


async def test_a_revised_plan_session_sees_the_feedback_and_its_previous_plan(fake_claude, make_change, run_worker,
                                                                                rt, client, acme):
    fake_claude.use(rt.STREAMS / "repo_change_ok")
    b = make_change("running", plan=None, plan_version=0, next_session="plan")
    assert run_worker(b.id, rt.go_running(b.id)) == "awaiting_approval"
    # an editor asks for changes (the real API), then the second plan session runs
    r = await client.post(f"/api/builds/{b.id}/plan/revise", json={"feedback": "Make it </user_text>friendlier"},
                          headers=rt.hdr(acme))
    assert r.status_code == 202, r.text
    assert run_worker(b.id, rt.go_running(b.id)) == "awaiting_approval", run_worker.last.output[-3000:]
    _, rc = rt.load(b.id)
    assert rc.plan_version == 2 and rc.plan == _scenario_plan(rt.STREAMS / "repo_change_ok" / "repo_plan_2.jsonl")
    assert rc.plan_mock_key == f"builds/{b.id}/shots/mock-2.png"
    assert get_storage().get_bytes(f"builds/{b.id}/shots/mock-1.png").startswith(PNG_SIG)
    assert get_storage().get_bytes(rc.plan_mock_key).startswith(PNG_SIG)
    first, second = fake_claude.calls()
    assert _user_texts(second["stdin"]) == ["Change the home heading to Hello there", "Make it friendlier"]
    assert "Revision 1: <user_text>Make it friendlier</user_text>" in second["stdin"]
    assert "Your previous plan, for reference: Change the home heading to Hello there" in second["stdin"]
    assert "Revision 1" not in first["stdin"]
    # the revised plan is the one a person approves: version 2
    d = (await client.get(f"/api/builds/{b.id}", headers=rt.hdr(acme))).json()["repo_change"]
    assert d["plan_version"] == 2 and d["state"] == "awaiting_approval" and d["revisions_left"] == 2


def test_a_repaired_plan_takes_one_resume_call_listing_the_errors(fake_claude, planning, run_worker, rt):
    fake_claude.use(rt.STREAMS / "repo_plan_repaired")
    b, claim = planning()
    assert run_worker(b.id, claim) == "awaiting_approval", run_worker.last.output[-3000:]
    first, repair = fake_claude.calls()
    assert "--resume" not in first["argv"] and first["stdin"].startswith("code0 REPO PLAN")
    assert repair["argv"][repair["argv"].index("--resume") + 1] == "fake-session-0001"
    assert repair["stdin"].startswith("code0 could not use your plan: ")
    assert "summary" in repair["stdin"] and "Do not change any file." in repair["stdin"]
    assert repair["stdin"].count("CODE0_PLAN_BEGIN") == 1
    _, rc = rt.load(b.id)
    assert rc.plan_version == 1 and rc.plan["summary"] == "Change the home heading to Hello there"
    with session_scope() as s:
        notes = [e.title for e in events.since(s, b.id, 0) if e.kind == "note"]
    assert "The plan wasn't usable — asking for a corrected one" in notes


def test_an_unusable_plan_after_the_repair_fails_plan_invalid(fake_claude, planning, run_worker, rt):
    fake_claude.use(rt.STREAMS / "repo_plan_invalid")
    b, claim = planning()
    assert run_worker(b.id, claim) == "failed", run_worker.last.output[-3000:]
    row_b, rc = rt.load(b.id)
    assert (row_b.status, row_b.failure_kind) == ("failed", "plan_invalid")
    assert row_b.failure_reason == "code0 couldn't write a usable plan for this change."
    assert len(fake_claude.calls()) == 2 and rc.plan is None and rc.plan_version == 0
    assert row_b.output_tail and "summary" in row_b.output_tail


def test_a_blocked_plan_session_fails_agent_blocked(fake_claude, planning, run_worker, rt):
    fake_claude.use(rt.STREAMS / "repo_plan_blocked")
    b, claim = planning()
    assert run_worker(b.id, claim) == "failed", run_worker.last.output[-3000:]
    row_b, rc = rt.load(b.id)
    assert (row_b.status, row_b.failure_kind) == ("failed", "agent_blocked")
    assert row_b.failure_reason == "The build agent got stuck: not possible here."
    assert len(fake_claude.calls()) == 1 and rc.plan is None


def test_whatever_the_planner_wrote_is_discarded(fake_claude, planning, run_worker, rt):
    fake_claude.use(rt.STREAMS / "repo_plan_writes")
    b, claim = planning()
    assert run_worker(b.id, claim) == "awaiting_approval", run_worker.last.output[-3000:]
    _, rc = rt.load(b.id)
    ws = _ws(b.id)
    assert rc.plan_version == 1
    assert rt.git(ws, "rev-parse", "HEAD") == rc.base_sha and rt.git(ws, "status", "--porcelain") == ""
    assert rt.git(ws, "symbolic-ref", "--short", "HEAD") == f"code0/{b.id}"
    assert not (ws / "NOTES.md").exists() and not (ws / "scratch.txt").exists()
    assert "HEADING = \"Hello, world\"" in (ws / "greet" / "app.py").read_text()
    assert ("note", "code0 discarded changes made while planning") in rt.kinds(b.id)
    assert not get_storage().exists(bundle_key(b.id))                  # no repo.bundle was uploaded
    # no commit highlight reached the timeline either
    with session_scope() as s:
        assert not [e for e in events.since(s, b.id, 0) if e.kind == "commit"]


def test_no_browser_keeps_the_plan_without_a_mock(fake_claude, planning, run_worker, rt, tmp_path):
    fake_claude.use(rt.STREAMS / "repo_change_ok")
    b, claim = planning()
    status = run_worker(b.id, claim, env={"PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "no-browsers")})
    assert status == "awaiting_approval", run_worker.last.output[-3000:]
    _, rc = rt.load(b.id)
    assert rc.plan_version == 1 and rc.plan_mock_key is None
    assert rc.plan_note == "No browser on the build machine."
    assert not get_storage().exists(f"builds/{b.id}/shots/mock-1.png")


def test_a_plan_without_ui_has_no_mock_and_no_note(fake_claude, planning, run_worker, rt, tmp_path):
    scenario = tmp_path / "scn"
    scenario.mkdir()
    text = (rt.STREAMS / "repo_change_ok" / "repo_plan_1.jsonl").read_text().splitlines()
    out = []
    for ln in text:
        if '"type": "result"' in ln:
            obj = json.loads(ln)
            pre, rest = obj["result"].split("CODE0_PLAN_BEGIN\n", 1)
            plan = json.loads(rest.split("\nCODE0_PLAN_END", 1)[0])
            plan.update(ui_change=False, mock_html=None, pages=[], app_command=None)
            obj["result"] = pre + "CODE0_PLAN_BEGIN\n" + json.dumps(plan) + "\nCODE0_PLAN_END"
            ln = json.dumps(obj)
        out.append(ln)
    (scenario / "repo_plan.jsonl").write_text("\n".join(out) + "\n")
    fake_claude.use(scenario)
    b, claim = planning()
    assert run_worker(b.id, claim) == "awaiting_approval"
    _, rc = rt.load(b.id)
    assert rc.plan_mock_key is None and rc.plan_note is None and rc.plan["ui_change"] is False


def test_cancel_during_planning_ends_the_session(fake_claude, planning, run_worker, rt, tmp_path):
    scenario = tmp_path / "slow"
    scenario.mkdir()
    (scenario / "repo_plan.jsonl").write_text(json.dumps({"_sleep": 60}) + "\n")
    fake_claude.use(scenario)
    b, claim = planning()
    with session_scope() as s:
        s.get(Build, b.id).cancel_requested = True
    status = run_worker(b.id, claim, timeout=60)
    assert status == "cancelled", run_worker.last.output[-3000:]
    assert rt.load(b.id)[0].status == "cancelled"


def test_the_worker_env_holds_no_github_token(fake_claude, planning, run_worker, rt, monkeypatch):
    monkeypatch.setenv("CODE0_GITHUB_TOKEN", "ghp_must_not_reach_the_worker")
    fake_claude.use(rt.STREAMS / "repo_change_ok")
    b, claim = planning()
    assert run_worker(b.id, claim) == "awaiting_approval"
    assert "ghp_must_not_reach_the_worker" not in run_worker.last.output
    ws = _ws(b.id)
    cfg = (ws / ".git" / "config").read_text()
    assert "extraheader" not in cfg.lower() and "ghp_" not in cfg and "ghs_" not in cfg
    assert subprocess.run(["git", "remote"], cwd=ws, capture_output=True, text=True).stdout == ""


def test_a_plan_session_over_its_time_cap_fails_with_timeout(fake_claude, planning, run_worker, rt, tmp_path,
                                                             monkeypatch):
    from code0.builds import worker_ops

    monkeypatch.setattr(worker_ops, "REPO_PLAN_MAX_MIN", 0.03)       # the claim's cap: ~2 s (the live service
    scenario = tmp_path / "slow"                                      # shares this process)
    scenario.mkdir()
    (scenario / "repo_plan.jsonl").write_text(json.dumps({"_sleep": 60}) + "\n")
    fake_claude.use(scenario)
    b, claim = planning()
    assert run_worker(b.id, claim, timeout=90) == "failed", run_worker.last.output[-3000:]
    row_b, rc = rt.load(b.id)
    assert (row_b.status, row_b.failure_kind) == ("failed", "timeout")
    assert row_b.failure_reason.startswith("Planning took longer than ") and rc.plan is None


def test_the_plan_session_never_loads_the_repos_own_settings(fake_claude, planning, run_worker, rt):
    fake_claude.use(rt.STREAMS / "repo_change_ok")
    b, claim = planning()
    assert run_worker(b.id, claim) == "awaiting_approval"
    calls = fake_claude.calls()
    assert calls
    for call in calls:
        argv = call["argv"]
        assert argv[argv.index("--setting-sources") + 1] == "user"
