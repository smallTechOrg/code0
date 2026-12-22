"""R3-G required tests 1 and 2 — the whole fake-CLI journey: create → plan (real worker, fake CLI) → approve →
change (real worker; the repo's tests, screenshots) → the worker's ``/finished`` publishes → a pull request on
the fake GitHub, opened with a token the fake Zer0 issued for the approver, and the Slack notifications."""

from __future__ import annotations

import pytest

from code0.db.engine import session_scope
from code0.db.models import Build
from code0.repo import publish

REPO = "acme-org/greeter"


def _load(name, filename):
    import importlib.util
    import sys
    from pathlib import Path

    key = f"code0_tests_{name}"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, Path(__file__).resolve().parents[2] / "fixtures" / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


@pytest.fixture
def slack(monkeypatch, fake_exchange):
    """The fake Zer0 notify endpoint as the notifier (``CODE0_NOTIFIER=zer0``)."""
    from code0.config import reset_settings
    from code0.notify.base import reset_notifier

    # the notifier and the Zer0 exchange are the same OIDC client: the fake endpoint takes the exchange's credentials
    fake = _load("fake_zer0_notify", "fake_zer0_notify.py").FakeZer0Notify(
        client_id=fake_exchange.client_id, client_secret=fake_exchange.client_secret).start()
    monkeypatch.setenv("CODE0_NOTIFIER", "zer0")
    monkeypatch.setenv("CODE0_ZER0_NOTIFY_URL", fake.url)
    monkeypatch.setenv("CODE0_PUBLIC_URL", "https://code0.example.test")
    reset_settings()
    reset_notifier()
    try:
        yield fake
    finally:
        reset_notifier()
        fake.stop()


async def _journey(client, gh, acme, run_worker, fake_claude, rt, scenario):
    fake_claude.use(rt.STREAMS / "repo_change_ok")          # the plan session
    r = await client.post("/api/changes", json={"repo": REPO, "request": "Change the home heading to Hello there",
                                                "notify": True}, headers=rt.hdr(acme))
    assert r.status_code == 201, r.text
    build_id = r.json()["id"]
    assert run_worker(build_id, rt.go_running(build_id)) == "awaiting_approval", run_worker.last.output[-3000:]
    r = await client.post(f"/api/builds/{build_id}/plan/approve", json={"plan_version": 1}, headers=rt.hdr(acme))
    assert r.status_code == 202, r.text
    fake_claude.use(rt.STREAMS / scenario)                  # the change session
    status = run_worker(build_id, rt.go_running(build_id))
    return build_id, status


async def test_the_whole_journey_opens_a_ready_pull_request(client, gh, acme, run_worker, fake_claude, rt, slack):
    from code0.notify import outbox

    main_before = gh.ref(REPO, "refs/heads/main")
    build_id, status = await _journey(client, gh, acme, run_worker, fake_claude, rt, "repo_change_ok")
    assert status == "publishing", run_worker.last.output[-3000:]   # the worker ends there; /finished publishes
    b, rc = rt.load(build_id)
    assert b.status == "succeeded", rc.publish_error
    kinds = rt.kinds(build_id)
    assert ("pr_opened", "Pull request #1 opened") in kinds
    with session_scope() as s:
        from code0 import events

        (opened,) = [e for e in events.since(s, build_id, 0) if e.kind == "pr_opened"]
        assert opened.detail["number"] == 1 and opened.detail["draft"] is False
    (pr,) = gh.pulls[REPO]
    assert (pr["head"], pr["base"], pr["draft"], pr["maintainer_can_modify"]) == (f"code0/{build_id}", "main", False, False)
    assert pr["title"].startswith("code0: ") and rc.plan["summary"][:40] in pr["title"]
    assert gh.ref(REPO, "refs/heads/main") == main_before
    (push,) = gh.pushes
    assert push[:2] == (REPO, f"refs/heads/code0/{build_id}") and push[4] == "acme-org"
    assert rc.pushed_sha == rc.result["head_sha"] == push[3] == pr["head_sha"]
    assert rc.acting_user_id == acme.user_id and rc.pr_number == 1
    from datetime import timedelta

    from code0.db.models import utcnow

    assert timedelta(minutes=29) < rc.watch_until - utcnow() <= timedelta(minutes=30)
    # tokens: one for the approval check, then code.write borrows for the push — all acme's, none leaked
    assert {q["tenant"] for q in gh.exchange.requests if q["kind"] == "github"} == {"acme"}
    assert "ghs_" not in run_worker.last.output
    # Slack: one for the plan, one for the pull request (sent from the worker's /finished calls)
    outbox.sweep()
    titles = [n["title"] for n in slack.delivered()]
    assert any(t.startswith("code0 needs your approval") for t in titles)
    (pr_note,) = [n for n in slack.delivered() if n["title"].startswith("Pull request opened")]
    assert pr_note["text"] == f"code0 opened {rc.pr_url} (ready for review). It never merges." and pr_note["demo_url"] is None
    assert len(titles) == 2


async def test_a_failing_test_suite_opens_a_draft(client, gh, acme, run_worker, fake_claude, rt):
    build_id, status = await _journey(client, gh, acme, run_worker, fake_claude, rt, "repo_change_tests_fail")
    assert status == "publishing", run_worker.last.output[-3000:]   # the worker ends there; /finished publishes
    (pr,) = gh.pulls[REPO]
    assert pr["draft"] is True and "## Tests\n\n**Failed**" in pr["body"]
    assert ("pr_opened", "Draft pull request #1 opened — tests didn't pass") in rt.kinds(build_id)
    assert rt.load(build_id)[1].pr_draft is True


async def test_a_workflow_edit_is_refused_and_nothing_is_pushed(client, gh, acme, run_worker, fake_claude, rt):
    build_id, status = await _journey(client, gh, acme, run_worker, fake_claude, rt, "repo_change_workflow")
    b, _ = rt.load(build_id)
    assert b.status == "failed" and b.failure_kind == "publish_refused"
    assert b.failure_reason == publish.NO_WORKFLOWS and gh.pushes == [] and gh.pulls.get(REPO, []) == []
