"""R3-B — what a ``kind = 'repo_change'`` build changes for the existing surfaces (spec/api.md → "Round 2 R3"):
the worker claim payload, ``transition succeeded``, the 409 guards (retry / iterate / export / download),
BuildSummary ``kind`` / ``repo`` / ``needs_you`` / ``demo_url``, ``/internal/demos`` and the MCP read tools."""

from __future__ import annotations

import secrets

import pytest

from code0.builds import queue, worker_ops
from code0.db.engine import session_scope
from code0.db.models import Build, RepoChange, utcnow

SENTENCES = {
    "retry": "Hint & retry isn't available for repo changes yet — start a new change.",
    "iterate": "Repo changes can't be iterated — start a new change on the repo.",
    "export": "This is a change to an existing repo — its code is in the pull request.",
    "download": "Repo changes have no download — the code is on GitHub.",
}
PLAN = {"summary": "Make the header blue", "approach": "Change the theme token.", "files": [],
        "risks": [], "questions": [], "test_command": "make test", "test_reason": "Makefile",
        "ui_change": False, "pages": [], "app_command": None, "mock_html": None}


@pytest.fixture(autouse=True)
def _quiet_dispatch(app):
    class Runner:
        def start(self, build_id, env):
            return "local:999999"

        def is_alive(self, ref):
            return False

        def stop(self, ref):
            pass

    app.state.dispatcher = queue.Dispatcher(Runner())


@pytest.fixture
def make_change(make_build):
    def _make(status="queued", next_session="plan", tenant="smalltech", user=None, *, stage=None,
              demo_status=None, **change) -> Build:
        now = utcnow()
        fields = dict(kind="repo_change", status=status, skip_intake=True, bundle_kind="base",
                      queued_at=now, tenant=tenant, title="acme/web: make the header blue",
                      idea="make the header blue", user=user)
        if status in ("running", "waiting"):
            fields.update(started_at=now, heartbeat_at=now)
        if stage is not None:
            fields["stage"] = stage
        if demo_status is not None:
            fields["demo_status"] = demo_status
        b = make_build(**fields)
        row = dict(build_id=b.id, tenant=tenant, repo_full_name="acme/web", repo_id=7,
                   repo_url="https://github.com/acme/web", base_branch="main", base_sha="a" * 40,
                   branch=f"code0/{b.id}", request="make the header blue", next_session=next_session,
                   shots_key=secrets.token_urlsafe(32))
        row.update(change)
        with session_scope() as s:
            s.add(RepoChange(**row))
        return b
    return _make


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


async def claim(client, build_id, code):
    return await client.post(f"/internal/builds/{build_id}/claim", json={"execution": "local:4242"},
                             headers={"Authorization": f"Bearer {code}"})


def issue(build_id) -> str:
    with session_scope() as s:
        return worker_ops.issue_claim(s.get(Build, build_id))


# ---- claim ------------------------------------------------------------------------------------------------


async def test_a_plan_session_claim_carries_the_repo_change_without_a_plan(client, make_change):
    b = make_change(status="running", next_session="plan", feedback=[
        {"text": "also the footer", "by": "u", "by_name": "Ana", "at": "x", "plan_version": 1}],
        plan_version=1, plan=PLAN, detected_test={"command": "make test", "rule": "Makefile"})
    r = await claim(client, b.id, issue(b.id))
    assert r.status_code == 200, r.text
    body = r.json()
    wb = body["build"]
    assert wb["kind"] == "repo_change"
    assert wb["repo_change"] == {
        "session": "plan", "repo_full_name": "acme/web", "base_branch": "main", "base_sha": "a" * 40,
        "branch": f"code0/{b.id}", "request": "make the header blue", "feedback": ["also the footer"],
        "plan": None, "plan_version": 1, "test_command": None,
        # R3-E: a revised plan session is shown the plan it revises (spec gap: the prompt var needs it)
        "previous_plan_summary": "Make the header blue"}
    assert body["config"]["repo_plan_max_min"] == 30


async def test_a_change_session_claim_carries_the_approved_plan_and_the_test_command(client, make_change):
    b = make_change(status="running", next_session="change", plan=PLAN, plan_version=2,
                    detected_test={"command": "npm test", "rule": "package.json"})
    r = await claim(client, b.id, issue(b.id))
    rc = r.json()["build"]["repo_change"]
    assert rc["session"] == "change" and rc["plan"] == PLAN and rc["plan_version"] == 2
    assert rc["test_command"] == "make test"          # the plan's own command wins over the detected one
    assert set(rc) == {"session", "repo_full_name", "base_branch", "base_sha", "branch", "request",
                       "feedback", "plan", "plan_version", "test_command"}


async def test_the_detected_command_is_used_when_the_plan_names_none(client, make_change):
    b = make_change(status="running", next_session="change", plan={**PLAN, "test_command": None}, plan_version=1,
                    detected_test={"command": "npm test", "rule": "package.json"})
    assert (await claim(client, b.id, issue(b.id))).json()["build"]["repo_change"]["test_command"] == "npm test"


async def test_an_mvp_claim_is_unchanged_but_for_kind_and_repo_change(client, make_build):
    b = make_build(status="running", title="T", brief="B", phase1_path="p", started_at=utcnow(),
                   queued_at=utcnow(), heartbeat_at=utcnow())
    body = (await claim(client, b.id, issue(b.id))).json()
    assert body["build"]["kind"] == "mvp" and body["build"]["repo_change"] is None
    assert set(body["config"]) == {"answer_timeout_min", "build_model", "build_effort", "harness_mode",
                                   "build_max_hours", "internal_url"}
    assert set(body["build"]) == {
        "id", "tenant", "title", "brief", "idea", "phase1_path", "assumptions", "scope", "status",
        "claude_session_id", "resume_attempts", "paused_seconds", "retry", "revision", "parent_build_id",
        "change_request", "lineage_requests", "after_limit", "kind", "repo_change"}


async def test_the_worker_client_parses_the_new_claim_fields(client, make_change):
    from code0.worker.api import WorkerBuild

    b = make_change(status="running")
    body = (await claim(client, b.id, issue(b.id))).json()
    wb = WorkerBuild.from_dict(body["build"])
    assert wb.kind == "repo_change" and wb.repo_change["session"] == "plan"
    assert WorkerBuild.from_dict({"id": "b_x"}).kind == "mvp"


async def test_succeeded_from_a_repo_change_is_not_applied(client, make_change):
    b = make_change(status="running")
    token = (await claim(client, b.id, issue(b.id))).json()["token"]
    r = await client.post(f"/internal/builds/{b.id}/transition", headers={"Authorization": f"Bearer {token}"},
                          json={"to": "succeeded", "result_summary": "CODE0_DONE phase=1"})
    assert r.status_code == 200 and r.json() == {"applied": False, "status": "running"}
    row = load(b.id)
    assert (row.status, row.demo_status, row.result_summary) == ("running", "none", None)


# ---- the 409 guards ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["awaiting_approval", "failed", "succeeded", "queued"])
async def test_retry_iterate_export_and_download_answer_409_for_a_repo_change(client, sign_in, make_change, status):
    editor = sign_in("editor")
    b = make_change(status=status)
    calls = {
        "retry": ("POST", f"/api/builds/{b.id}/retry", {"hint": "try the other approach"}),
        "iterate": ("POST", f"/api/builds/{b.id}/iterate", {"request": "also add a footer please"}),
        "export": ("POST", f"/api/builds/{b.id}/export/github", {}),
        "download": ("GET", f"/api/builds/{b.id}/download.zip", None),
    }
    for name, (method, url, body) in calls.items():
        r = await client.request(method, url, json=body, cookies=editor.cookies, headers=editor.headers)
        assert r.status_code == 409, (name, r.text)
        err = r.json()["error"]
        assert err["code"] == "conflict" and err["message"] == SENTENCES[name], name
        assert err["detail"]["reason"] == "repo_change", name
    assert load(b.id).status == status                       # nothing changed


async def test_the_guards_are_still_tenant_scoped(client, sign_in, make_change):
    other = sign_in("editor", tenant="acme")
    b = make_change(status="failed")
    for method, url, body in (("POST", f"/api/builds/{b.id}/retry", {"hint": "try the other approach"}),
                              ("POST", f"/api/builds/{b.id}/export/github", {}),
                              ("GET", f"/api/builds/{b.id}/download.zip", None)):
        r = await client.request(method, url, json=body, cookies=other.cookies, headers=other.headers)
        assert r.status_code == 404, url


# ---- BuildSummary / BuildDetail -----------------------------------------------------------------------------


@pytest.mark.parametrize("status, next_session, state", [
    ("queued", "plan", "planning"), ("running", "plan", "planning"),
    ("awaiting_approval", "plan", "awaiting_approval"),
    ("queued", "change", "working"), ("running", "change", "working"), ("waiting", "change", "working"),
    ("publishing", "change", "publishing"), ("succeeded", "change", "pr_open"),
    ("failed", "change", "failed"), ("cancelled", "plan", "cancelled")])
async def test_summary_and_detail_carry_kind_repo_and_the_derived_state(client, sign_in, make_change, make_build,
                                                                       status, next_session, state):
    viewer = sign_in("viewer")
    b = make_change(status=status, next_session=next_session, demo_status="ready")
    mvp = make_build(status="succeeded", demo_status="ready")
    listing = (await client.get("/api/builds", cookies=viewer.cookies)).json()["builds"]
    row = next(x for x in listing if x["id"] == b.id)
    assert (row["kind"], row["repo"]) == ("repo_change", {"full_name": "acme/web", "state": state})
    assert row["needs_you"] is (status == "awaiting_approval")
    assert row["demo_url"] is None
    plain = next(x for x in listing if x["id"] == mvp.id)
    assert (plain["kind"], plain["repo"]) == ("mvp", None) and plain["demo_url"]
    detail = (await client.get(f"/api/builds/{b.id}", cookies=viewer.cookies)).json()
    assert detail["kind"] == "repo_change" and detail["repo"]["state"] == state
    assert detail["needs_you"] is (status == "awaiting_approval") and detail["demo_url"] is None
    assert detail["repo_change"]["state"] == state      # R3-E: repo.service.describe is real
    assert detail["repo_change"]["repo_full_name"] == "acme/web"
    assert (await client.get(f"/api/builds/{mvp.id}", cookies=viewer.cookies)).json()["repo_change"] is None


async def test_a_running_change_with_the_repo_test_stage_is_testing(client, sign_in, make_change):
    from code0.builds.routes import repo_state

    viewer = sign_in("viewer")
    b = make_change(status="running", next_session="change", stage="repo_test")
    detail = (await client.get(f"/api/builds/{b.id}", cookies=viewer.cookies)).json()
    assert detail["repo"]["state"] == "testing"
    with session_scope() as s:
        assert repo_state(s.get(Build, b.id), s.get(RepoChange, b.id)) == "testing"


async def test_a_failed_repo_change_serves_no_partial_demo(client, sign_in, make_change):
    from code0 import events

    viewer = sign_in("viewer")
    b = make_change(status="failed", next_session="change")
    with session_scope() as s:
        events.append(s, b.id, "gate_pass", "Tests: 5 passed", {})
        events.append(s, b.id, "commit", "Committed: x", {"sha": "abc1234"})
    detail = (await client.get(f"/api/builds/{b.id}", cookies=viewer.cookies)).json()
    assert detail["partial_demo"] is None and detail["partial_demo_url"] is None
    from code0.demos import partial

    with session_scope() as s:
        assert partial.demo_ref(s, s.get(Build, b.id)) is False


# ---- demos, MCP ---------------------------------------------------------------------------------------------------


async def test_internal_demos_answers_404_for_a_repo_change(client, make_change):
    from code0.auth.google_idtoken import local_token

    b = make_change(status="succeeded", demo_status="ready")
    r = await client.get(f"/internal/demos/{b.id}?bundle=1", headers={"Authorization": f"Bearer {local_token()}"})
    assert r.status_code == 404
    b2 = make_change(status="failed")
    r = await client.get(f"/internal/demos/{b2.id}", headers={"Authorization": f"Bearer {local_token()}"})
    assert r.status_code == 404


def test_mcp_read_tools_see_repo_changes_too(make_change, make_build):
    """R4-C replaces R3-B's "mvp builds only": ``list_builds`` lists the change and ``get_build`` returns a change
    result (``get_status``'s shape)."""
    from code0.config import get_settings
    from code0.zer0 import identity as ident
    from code0.zer0 import tools

    change = make_change(status="awaiting_approval")
    mvp = make_build(status="running")
    who = ident.Zer0Identity(sub="s", tenant="smalltech", email="a@smalltech.in", name="A", role=None,
                             linked=False, slack_user_id=None, jti="j")
    settings = get_settings()
    for status in ("all", "active"):
        rows, total = tools._list(settings, who, status, "all", False, 20)
        assert {b["id"] for b in rows} == {mvp.id, change.id} and total == 2
        assert {b["id"]: b["kind"] for b in rows} == {mvp.id: "mvp", change.id: "repo_change"}
    assert [b["id"] for b in tools._list(settings, who, "all", "apps", False, 20)[0]] == [mvp.id]
    assert [b["id"] for b in tools._list(settings, who, "all", "changes", False, 20)[0]] == [change.id]
    data, _sentence = tools._get(settings, who, change.id)
    assert (data["id"], data["kind"], data["state"]) == (change.id, "repo_change", "awaiting_approval")
    assert tools._get(settings, who, mvp.id)[0]["id"] == mvp.id


# ---- R3-H: what the new UI reads (the builds list links to the PR; the panel knows if the watcher is still looking) --


async def test_summary_repo_carries_the_pull_request_only_once_one_exists(client, sign_in, make_change):
    viewer = sign_in("viewer")
    waiting = make_change(status="queued", next_session="plan")
    opened = make_change(status="succeeded", next_session="change", pr_number=7, pr_draft=True,
                         pr_url="https://github.com/acme/web/pull/7")
    listing = {x["id"]: x for x in (await client.get("/api/builds", cookies=viewer.cookies)).json()["builds"]}
    assert listing[waiting.id]["repo"] == {"full_name": "acme/web", "state": "planning"}      # no pr key yet
    assert listing[opened.id]["repo"] == {"full_name": "acme/web", "state": "pr_open",
                                          "pr": {"number": 7, "url": "https://github.com/acme/web/pull/7",
                                                 "draft": True}}
    detail = (await client.get(f"/api/builds/{opened.id}", cookies=viewer.cookies)).json()
    assert detail["repo"]["pr"]["number"] == 7 and detail["repo_change"]["pr"]["draft"] is True


async def test_repo_change_watching_flag_follows_the_watcher_window(client, sign_in, make_change):
    from datetime import timedelta

    viewer = sign_in("viewer")
    now = utcnow()
    kw = dict(status="succeeded", next_session="change", pr_number=1, pr_url="https://github.com/acme/web/pull/1")
    live = make_change(**kw, watch_until=now + timedelta(minutes=20), next_watch_at=now + timedelta(minutes=1))
    settled = make_change(**kw, watch_until=now - timedelta(minutes=1), next_watch_at=None)
    nopr = make_change(status="running", next_session="change")
    flags = {}
    for name, b in (("live", live), ("settled", settled), ("nopr", nopr)):
        flags[name] = (await client.get(f"/api/builds/{b.id}", cookies=viewer.cookies)).json()["repo_change"]["watching"]
    assert flags == {"live": True, "settled": False, "nopr": False}
