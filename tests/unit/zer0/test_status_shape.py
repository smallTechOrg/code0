"""R4-C — the ``get_status`` result shapes (spec/api.md → "``get_status`` results"), field by field, straight from
``zer0/status.py`` over a real database."""

from __future__ import annotations

import pytest

from code0.config import get_settings
from code0.db.engine import session_scope
from code0.db.models import Build, QuestionCard, RepoChange, Role, utcnow
from code0.zer0 import identity as ident
from code0.zer0 import status

BASE = "http://localhost:8001"

PLAN = {
    "summary": "Make the home heading say Hello, code0",
    "approach": "Edit the template and the test that checks it. " + "x" * 2000,
    "files": [{"path": "app/templates/home.html", "change": "modify", "why": "the heading"},
              {"path": "tests/test_home.py", "change": "modify", "why": "the assertion"},
              {"path": "README.md", "change": "modify", "why": "mention it"}],
    "risks": ["The old heading is quoted in the docs."], "questions": [],
    "test_command": "pytest -q", "test_reason": "the repo's own tests", "ui_change": True,
    "pages": [{"path": "/", "label": "Home"}], "app_command": "python -m app",
    "mock_html": "<html>SECRET-MOCK</html>",
}
CHANGE_KEYS = {"id", "kind", "title", "repo", "base_branch", "status", "state", "next_step", "request", "plan",
               "plan_mock_url", "revisions_left", "can_approve", "approved_by", "approved_plan_version", "tests",
               "summary", "pr", "ci", "preview_url", "publish_error", "can_publish", "failure_reason", "url"}
PLAN_KEYS = {"version", "summary", "approach", "files", "risks", "questions", "test_command", "ui_change", "pages"}


def who(role: Role | None = Role.viewer) -> ident.Zer0Identity:
    return ident.Zer0Identity(sub="s", tenant="smalltech", email="a@smalltech.in", name="A", role=role,
                              linked=True, slack_user_id=None, jti="j")


@pytest.fixture
def change(make_build):
    def _make(status_="awaiting_approval", *, stage=None, next_session="plan", plan=PLAN, plan_version=1,
              build_fields=None, **row) -> Build:
        now = utcnow()
        fields = dict(kind="repo_change", status=status_, skip_intake=True, bundle_kind="base", queued_at=now,
                      title="acme/web: heading", idea="heading")
        if stage:
            fields["stage"] = stage
        fields.update(build_fields or {})
        b = make_build(**fields)
        values = dict(build_id=b.id, tenant="smalltech", repo_full_name="acme/web", repo_id=7,
                      repo_url="https://github.com/acme/web", base_branch="main", base_sha="a" * 40,
                      branch=f"code0/{b.id}", request="Change the heading", next_session=next_session,
                      shots_key="k" * 20, plan=dict(plan) if plan is not None else None, plan_version=plan_version)
        values.update(row)
        with session_scope() as s:
            s.add(RepoChange(**values))
        return b
    return _make


def describe(build, role: Role | None = Role.viewer) -> dict:
    with session_scope() as s:
        return status.change_status(s, get_settings(), who(role), s.get(Build, build.id))


def test_awaiting_approval_carries_the_plan_without_the_mock_and_clips_the_approach(change):
    b = change("awaiting_approval", plan_mock_key=None)
    d = describe(b, Role.editor)
    assert set(d) == CHANGE_KEYS
    assert (d["id"], d["kind"], d["repo"], d["base_branch"], d["status"], d["state"]) == (
        b.id, "repo_change", "acme/web", "main", "awaiting_approval", "awaiting_approval")
    assert d["next_step"] == "approve_plan" and d["can_approve"] is True and d["can_publish"] is False
    assert set(d["plan"]) == PLAN_KEYS and d["plan"]["version"] == 1
    assert len(d["plan"]["files"]) == 3 and len(d["plan"]["approach"]) == 1500
    assert d["plan"]["pages"] == [{"path": "/", "label": "Home"}]
    assert "mock_html" not in str(d) and "SECRET-MOCK" not in str(d)
    assert d["request"] == "Change the heading" and d["revisions_left"] == 3
    assert d["url"] == f"{BASE}/b/{b.id}" and d["pr"] is None and d["tests"] is None


def test_can_approve_is_false_for_a_viewer_and_a_role_less_identity(change):
    b = change("awaiting_approval")
    assert describe(b, Role.viewer)["can_approve"] is False
    assert describe(b, None)["can_approve"] is False
    assert describe(b, Role.viewer)["next_step"] == "approve_plan"


def test_the_plan_mock_link_is_absolute(change, monkeypatch):
    b = change("awaiting_approval", plan_mock_key=None)
    with session_scope() as s:
        rc = s.get(RepoChange, b.id)
        rc.plan_mock_key = f"builds/{b.id}/shots/plan-mock.png"
    d = describe(b)
    assert d["plan_mock_url"] == f"{BASE}/shots/{b.id}/{'k' * 20}/plan-mock.png"


@pytest.mark.parametrize("status_,kwargs,state,step", [
    ("queued", {}, "planning", "wait"),
    ("running", {}, "planning", "wait"),
    ("running", {"next_session": "change", "stage": "repo_change"}, "working", "wait"),
    ("running", {"next_session": "change", "stage": "repo_test"}, "testing", "wait"),
    ("failed", {"next_session": "change"}, "failed", "none"),
    ("cancelled", {"next_session": "change"}, "cancelled", "none"),
])
def test_states_and_next_step(change, status_, kwargs, state, step):
    d = describe(change(status_, **kwargs))
    assert (d["state"], d["next_step"]) == (state, step)
    assert d["can_approve"] is False


def test_failed_carries_the_failure_reason(change):
    b = change("failed", next_session="change", build_fields={"failure_reason": "The tests never passed."})
    assert describe(b)["failure_reason"] == "The tests never passed."
    assert describe(change("awaiting_approval"))["failure_reason"] is None


def test_publishing_with_a_publish_error_needs_someone(change):
    b = change("publishing", next_session="change", publish_error="GitHub access ran out.")
    d = describe(b, Role.editor)
    assert (d["state"], d["next_step"], d["can_publish"], d["publish_error"]) == (
        "publishing", "publish", True, "GitHub access ran out.")
    quiet = describe(change("publishing", next_session="change"), Role.editor)
    assert (quiet["next_step"], quiet["publish_error"]) == ("wait", None)
    assert describe(b, Role.viewer)["can_publish"] is False


def test_pr_open_has_the_pull_request_ci_preview_tests_and_no_tail(change):
    b = change("succeeded", next_session="change", pr_number=1, pr_draft=False,
               pr_url="https://github.com/acme/web/pull/1", approved_plan_version=1,
               ci={"total": 2, "success": 2, "pending": 0, "failed": 0},
               preview_url="https://preview.example/pr-1",
               result={"summary": "Changed the heading.", "risks": [],
                       "tests": {"status": "passed", "command": "pytest -q", "passed": 12, "failed": 0,
                                 "tail": "SECRET-TAIL", "exit_code": 0, "duration_s": 2.0}})
    d = describe(b)
    assert set(d) == CHANGE_KEYS
    assert (d["state"], d["next_step"]) == ("pr_open", "none")
    assert d["pr"] == {"number": 1, "url": "https://github.com/acme/web/pull/1", "draft": False}
    assert d["ci"] == {"total": 2, "success": 2, "pending": 0, "failed": 0}
    assert d["preview_url"] == "https://preview.example/pr-1"
    assert d["tests"] == {"status": "passed", "command": "pytest -q", "passed": 12, "failed": 0}
    assert d["summary"] == "Changed the heading." and d["approved_plan_version"] == 1
    assert "SECRET-TAIL" not in str(d)
    for link in (d["url"], d["pr"]["url"], d["preview_url"]):
        assert link.startswith("http")


def test_sentences(change):
    def sentence(b, role=Role.viewer):
        with session_scope() as s:
            return status.change_sentence(status.change_status(s, get_settings(), who(role), s.get(Build, b.id)))

    t = "acme/web: heading"
    assert sentence(change("queued")) == f"{t}: code0 is reading the repo and writing a plan."
    assert sentence(change("awaiting_approval")) == (
        f"{t}: plan version 1 is waiting for approval — Make the home heading say Hello, code0.")
    assert sentence(change("running", next_session="change")) == f"{t}: code0 is making the change."
    assert sentence(change("running", next_session="change", stage="repo_test")) == (
        f"{t}: code0 is running the repo's tests.")
    assert sentence(change("publishing", next_session="change")) == f"{t}: code0 is opening the pull request."
    assert sentence(change("publishing", next_session="change", publish_error="No access.")) == (
        f"{t}: code0 is opening the pull request. It needs someone: No access.")
    assert sentence(change("succeeded", next_session="change", pr_number=3, pr_draft=False,
                           pr_url="https://github.com/acme/web/pull/3")) == (
        f"{t}: pull request #3 is open (ready for review).")
    assert sentence(change("succeeded", next_session="change", pr_number=4, pr_draft=True,
                           pr_url="https://github.com/acme/web/pull/4")) == (
        f"{t}: pull request #4 is open (a draft — the tests didn't pass).")
    assert sentence(change("failed", next_session="change", build_fields={"failure_reason": "Boom."})) == (
        f"{t}: failed — Boom.")
    assert sentence(change("cancelled", next_session="change")) == f"{t}: was cancelled."


def test_an_mvp_build_has_r3s_fields_plus_kind_and_next_step(make_build):
    b = make_build(title="Grocery list", status="running")
    with session_scope() as s:
        d = status.build_status(s, get_settings(), who(), s.get(Build, b.id))
    assert set(d) == {"id", "title", "status", "stage", "needs_you", "queue_position", "timers", "failure_reason",
                      "url", "demo_url", "partial_demo_url", "kind", "next_step"}
    assert (d["kind"], d["next_step"], d["needs_you"]) == ("mvp", "wait", False)


def test_an_mvp_build_with_a_pending_card_says_answer_questions(make_build):
    b = make_build(status="waiting")
    with session_scope() as s:
        s.add(QuestionCard(build_id=b.id, source="build", round=1, questions=[],
                           deadline_at=utcnow(), status="pending"))
    with session_scope() as s:
        d = status.build_status(s, get_settings(), who(), s.get(Build, b.id))
    assert (d["needs_you"], d["next_step"]) == (True, "answer_questions")
    assert status.build_sentence(d).endswith("It needs someone to answer questions in code0.")
    done = make_build(status="succeeded")
    with session_scope() as s:
        assert status.build_status(s, get_settings(), who(), s.get(Build, done.id))["next_step"] == "none"
