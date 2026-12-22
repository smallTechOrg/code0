"""R3-G required tests 3 (refusals before any push), 4 (errors stay publishing), 5 (cancel while publishing),
6 (an existing pull request is reused) and the R3-F audit carry-overs: the pushed sha is the bundle's tip AND the
recorded head; ``run_once`` is single-flight and idempotent (never two pushes, never two PRs); a cancel
(requested or racing) never pushes or opens a PR; shot paths are checked against the plan's pages; the token is
never in argv, a URL or a log."""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from code0.builds import lifecycle
from code0.db.engine import session_scope
from code0.db.models import Build, RepoChange, utcnow
from code0.repo import publish

ZEROS = "0" * 40
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
NO_DELEGATION = "Sign out and sign in again so code0 can use GitHub for you."


def _support():
    name = "code0_tests_publish_support"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "publish_support.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


S = _support()


@pytest.fixture
def pub(make_build, gh, tmp_path, acme):
    def _make(**kw):
        kw.setdefault("user_id", acme.user_id)
        return S.make_publishing(make_build, gh, tmp_path, tenant="acme", repo="acme-org/greeter", **kw)

    return _make


def _rows(build_id):
    with session_scope() as s:
        b, rc = s.get(Build, build_id), s.get(RepoChange, build_id)
        s.expunge(b)
        s.expunge(rc)
        return b, rc


def _pulls(gh):
    return gh.pulls.get("acme-org/greeter", [])


def test_a_passing_change_opens_a_ready_pull_request(pub, gh, rt):
    b, head, base = pub()
    out = publish.run_once(b.id)
    assert out.status == "opened"
    build, rc = _rows(b.id)
    assert build.status == "succeeded" and build.finished_at is not None
    (pr,) = _pulls(gh)
    assert (pr["head"], pr["base"], pr["draft"], pr["maintainer_can_modify"]) == (f"code0/{b.id}", "main", False, False)
    assert pr["title"] == "code0: Change the home heading to Hello there" and pr["head_sha"] == head
    assert gh.ref("acme-org/greeter", "refs/heads/main") == base
    assert gh.pushes == [("acme-org/greeter", f"refs/heads/code0/{b.id}", ZEROS, head, "acme-org")]
    assert (rc.pushed_sha, rc.pr_number, rc.pr_draft) == (head, 1, False) and rc.pr_url.endswith("/pull/1")
    assert rc.publish_error is None and rc.next_publish_at is None
    assert timedelta(minutes=29) < rc.watch_until - utcnow() <= timedelta(minutes=30) and rc.next_watch_at is not None
    kinds = rt.kinds(b.id)
    assert ("pr_opened", "Pull request #1 opened") in kinds and kinds[-1][0] == "pr_opened"
    assert f"<!-- code0:change:{b.id} -->" in pr["body"] and "## Screenshots" in pr["body"]
    # a repeat (``/finished`` posted again) does nothing at all
    assert publish.run_once(b.id).status == "opened" and len(_pulls(gh)) == 1 and len(gh.pushes) == 1


def test_failing_tests_open_a_draft(pub, gh, rt):
    b, _, _ = pub(tests_status="failed")
    assert publish.run_once(b.id).status == "opened"
    (pr,) = _pulls(gh)
    assert pr["draft"] is True and "## Tests\n\n**Failed**" in pr["body"]
    assert ("pr_opened", "Draft pull request #1 opened — tests didn't pass") in rt.kinds(b.id)
    assert _rows(b.id)[1].pr_draft is True


@pytest.mark.parametrize("craft,sentence", [
    (S.craft_workflow, "code0 changed the repo's CI workflow files, which it never pushes."),
    (S.craft_unrelated, publish.NOT_BASED),
    (S.craft_big_file, publish.TOO_BIG),
    (S.craft_code0_path, publish.NO_CODE0_PATHS),
    (S.craft_symlink, publish.NO_SYMLINKS),
])
def test_refusals_happen_before_any_push(pub, gh, craft, sentence):
    b, _, _ = pub(craft=craft)
    out = publish.run_once(b.id)
    assert (out.status, out.message) == ("refused", sentence)
    build, rc = _rows(b.id)
    assert (build.status, build.failure_kind, build.failure_reason) == ("failed", "publish_refused", sentence)
    assert gh.pushes == [] and _pulls(gh) == [] and rc.next_publish_at is None
    assert gh.ref("acme-org/greeter", f"refs/heads/code0/{b.id}") is None


def test_the_push_argv_is_one_exact_refspec_and_no_token_leaks(pub, gh, monkeypatch, caplog):
    calls = []
    real = publish.run_git

    def spy(argv, **kw):
        calls.append((list(argv), dict(kw["env"])))
        return real(argv, **kw)

    monkeypatch.setattr(publish, "run_git", spy)
    b, head, _ = pub()
    with caplog.at_level(logging.DEBUG):
        assert publish.run_once(b.id).status == "opened"
    pushes = [c for c in calls if c[0][:2] == ["git", "push"]]
    assert [p[0] for p in pushes] == [["git", "push", "--porcelain", "--no-verify", f"{gh.url}/acme-org/greeter.git",
                                       f"{head}:refs/heads/code0/{b.id}"]]
    token = next(r["token"] for r in [{"token": v} for v in gh.tokens if v.startswith("ghs_")])
    assert not any(token in " ".join(argv) for argv, _ in calls)
    assert any(token not in v and "Authorization" in v for _, env in pushes for v in env.values())  # header is in env
    assert token not in caplog.text and "Basic " not in caplog.text


def test_a_base_branch_equal_to_the_push_target_is_refused_before_pushing(pub, gh):
    b, _, _ = pub()
    with session_scope() as s:
        s.execute(text("UPDATE repo_changes SET base_branch = :b WHERE build_id = :i"),
                  {"b": f"code0/{b.id}", "i": b.id})
    assert publish.run_once(b.id).status == "refused"
    assert gh.pushes == [] and _pulls(gh) == []


def test_the_bundle_tip_must_equal_the_recorded_head(pub, gh, tmp_path):
    b, _, _ = pub(record_head="b" * 40)
    assert publish.run_once(b.id).message == publish.MISMATCH and gh.pushes == []
    # a bundle replaced after the result was recorded (a late upload by a stale worker)
    b2, head, _ = pub()
    work = tmp_path / f"work-{b2.id}"
    (work / "extra.txt").write_text("late\n")
    S.git(work, "add", "-A")
    S.git(work, "commit", "-qm", "late commit")
    bundle = tmp_path / "late.bundle"
    S.git(work, "bundle", "create", str(bundle), "--all")
    from code0.storage import bundle_key, get_storage

    get_storage().put_file(bundle_key(b2.id), bundle)
    assert publish.run_once(b2.id).message == publish.MISMATCH
    assert gh.pushes == [] and _pulls(gh) == [] and _rows(b2.id)[0].status == "failed"


def test_shot_paths_outside_the_plans_pages_are_dropped(pub, gh):
    from code0.storage import get_storage

    b, _, _ = pub()
    with session_scope() as s:
        rc = s.get(RepoChange, b.id)
        result = json.loads(json.dumps(rc.result))
        for n in (2, 3):
            for side in ("before", "after"):
                get_storage().put_bytes(f"builds/{b.id}/shots/{side}-{n}.png", S.PNG)
        result["shots"] += [
            {"label": "x", "path": "//evil.example/x", "before_key": f"builds/{b.id}/shots/before-2.png",
             "after_key": f"builds/{b.id}/shots/after-2.png"},
            {"label": "y", "path": "/not-planned", "before_key": f"builds/{b.id}/shots/before-3.png",
             "after_key": f"builds/{b.id}/shots/after-3.png"}]
        rc.result = result
    assert publish.run_once(b.id).status == "opened"
    _, rc = _rows(b.id)
    assert [p["path"] for p in rc.result["shots"]] == ["/"] and rc.result["shots_note"]
    (pr,) = _pulls(gh)
    assert "evil.example" not in pr["body"] and "not-planned" not in pr["body"]
    assert pr["body"].count("![before]") == 1


def test_a_user_without_a_delegation_leaves_the_build_publishing(make_build, gh, tmp_path):
    from code0.auth.sessions import upsert_user

    with session_scope() as s:
        u = upsert_user(s, tenant="acme", sub="zer0|plain-sub", email="plain@acme.example", name="Plain")
        uid = u.id
    b, _, _ = S.make_publishing(make_build, gh, tmp_path, tenant="acme", user_id=uid, repo="acme-org/greeter")
    out = publish.run_once(b.id)
    assert (out.status, out.message) == ("error", NO_DELEGATION)
    build, rc = _rows(b.id)
    assert build.status == "publishing" and rc.publish_error == NO_DELEGATION and rc.publish_attempts == 1
    assert rc.next_publish_at is not None and gh.pushes == [] and _pulls(gh) == []


def test_an_existing_branch_with_other_history_is_never_overwritten(pub, gh, tmp_path):
    b, _, _ = pub()
    other = tmp_path / "other"
    S.git(tmp_path, "clone", "-q", str(gh.bare_path("acme-org/greeter")), str(other))
    (other / "o.txt").write_text("other\n")
    S.git(other, "add", "-A")
    S.git(other, "commit", "-qm", "other work")
    S.git(other, "push", "-q", str(gh.bare_path("acme-org/greeter")), f"HEAD:refs/heads/code0/{b.id}")
    theirs = gh.ref("acme-org/greeter", f"refs/heads/code0/{b.id}")
    out = publish.run_once(b.id)
    assert out.status == "error" and out.message == f"A branch code0/{b.id} already exists on GitHub with other work."
    assert gh.ref("acme-org/greeter", f"refs/heads/code0/{b.id}") == theirs and _pulls(gh) == []
    assert _rows(b.id)[0].status == "publishing"


def test_github_503_retries_on_the_sweep_and_stops_after_24_hours(pub, gh, monkeypatch):
    b, _, _ = pub()
    gh.fail_next(1, 503)
    out = publish.run_once(b.id)
    assert (out.status, out.message) == ("error", "GitHub is unavailable, try again.")
    _, rc = _rows(b.id)
    assert rc.publish_attempts == 1 and timedelta(seconds=30) < rc.next_publish_at - utcnow() <= timedelta(minutes=1)
    assert publish.sweep(budget_s=30) == 0                          # not due yet
    later = utcnow() + timedelta(minutes=2)
    monkeypatch.setattr(publish, "utcnow", lambda: later)
    assert publish.sweep(budget_s=30) == 1
    assert _rows(b.id)[0].status == "succeeded" and len(_pulls(gh)) == 1
    # after 24 h of failures there is no automatic retry
    b2, _, _ = pub()
    monkeypatch.setattr(publish, "utcnow", lambda: utcnow() + timedelta(hours=25))
    gh.fail_next(1, 503)
    assert publish.run_once(b2.id).status == "error"
    assert _rows(b2.id)[1].next_publish_at is None and _rows(b2.id)[0].status == "publishing"


def test_two_overlapping_runs_push_once_and_open_one_pr(pub, gh, monkeypatch):
    started, real = threading.Event(), publish.run_git

    def slow(argv, **kw):
        if argv[:2] == ["git", "push"]:
            started.set()
            time.sleep(1.0)
        return real(argv, **kw)

    monkeypatch.setattr(publish, "run_git", slow)
    b, _, _ = pub()
    first = []
    t = threading.Thread(target=lambda: first.append(publish.run_once(b.id)))
    t.start()
    assert started.wait(30)
    assert publish.run_once(b.id).status == "busy"
    t.join(60)
    assert first[0].status == "opened" and len(gh.pushes) == 1 and len(_pulls(gh)) == 1


def test_cancel_while_the_push_is_running_opens_no_pr_and_keeps_the_branch(pub, gh, monkeypatch, caplog):
    started, real = threading.Event(), publish.run_git

    def slow(argv, **kw):
        if argv[:2] == ["git", "push"]:
            started.set()
            time.sleep(1.0)
        return real(argv, **kw)

    monkeypatch.setattr(publish, "run_git", slow)
    b, head, _ = pub()
    out = []
    with caplog.at_level(logging.INFO, logger="code0.repo.publish"):
        t = threading.Thread(target=lambda: out.append(publish.run_once(b.id)))
        t.start()
        assert started.wait(30)
        with session_scope() as s:
            lifecycle.request_cancel(s, lifecycle.lock_build(s, b.id), "Ana")
        t.join(60)
    assert out[0].status == "cancelled" and _pulls(gh) == []
    assert _rows(b.id)[0].status == "cancelled" and gh.ref("acme-org/greeter", f"refs/heads/code0/{b.id}") == head
    assert any(r.getMessage() == "publish_cancelled" for r in caplog.records)


def test_a_cancel_requested_build_never_pushes(pub, gh):
    b, _, _ = pub(status="publishing")
    with session_scope() as s:
        s.get(Build, b.id).cancel_requested = True
    assert publish.run_once(b.id).status == "cancelled"
    assert gh.pushes == [] and _pulls(gh) == [] and _rows(b.id)[0].status == "cancelled"


def test_a_cancel_that_races_the_checks_never_pushes(pub, gh, monkeypatch):
    real = publish._check_repo

    def racing(*a, **kw):
        info = real(*a, **kw)
        with session_scope() as s:                       # the cancel lands after the checks, before the push
            s.get(Build, a[1].build_id).cancel_requested = True
        return info

    monkeypatch.setattr(publish, "_check_repo", racing)
    b, _, _ = pub()
    assert publish.run_once(b.id).status == "cancelled"
    assert gh.pushes == [] and _pulls(gh) == [] and _rows(b.id)[0].status == "cancelled"


def test_an_existing_pull_request_is_reused_and_its_body_updated(pub, gh):
    b, head, _ = pub(tests_status="failed")
    # the branch and a PR for it already exist (a previous attempt died before recording)
    S.git(S.Path(gh.root), "--version")
    work = gh.root.parent / f"work-{b.id}"
    S.git(work, "push", "-q", str(gh.bare_path("acme-org/greeter")), f"{head}:refs/heads/code0/{b.id}")
    gh.pulls["acme-org/greeter"] = [{"number": 1, "title": "old", "body": "old body", "draft": False, "state": "open",
                                     "merged": False, "head": f"code0/{b.id}", "head_sha": head, "base": "main"}]
    assert publish.run_once(b.id).status == "opened"
    (pr,) = _pulls(gh)
    assert pr["title"] == "old" and f"code0:change:{b.id}" in pr["body"] and pr["draft"] is False
    assert gh.patches == [("acme-org/greeter", 1, ["body"])]
    assert _rows(b.id)[1].pr_number == 1 and _rows(b.id)[1].pr_draft is False


async def test_publish_route_roles_and_state(client, pub, gh, acme, sign_in, rt):
    b, _, _ = pub(status="queued")
    r = await client.post(f"/api/builds/{b.id}/publish", json={}, headers=rt.hdr(acme))
    assert r.status_code == 409 and r.json()["error"]["message"] == "Nothing to publish."
    with session_scope() as s:
        s.get(Build, b.id).status = "publishing"
    viewer = sign_in("viewer", tenant="acme")
    assert (await client.post(f"/api/builds/{b.id}/publish", json={}, headers=rt.hdr(viewer))).status_code == 403
    # the approver can't be borrowed for (no delegation); another editor's click opens the PR as them
    from code0.auth.sessions import upsert_user

    with session_scope() as s:
        plain = upsert_user(s, tenant="acme", sub="zer0|plain", email="plain@acme.example", name="Plain").id
        s.get(RepoChange, b.id).acting_user_id = plain
    other = sign_in("editor", tenant="acme")
    r = await client.post(f"/api/builds/{b.id}/publish", json={}, headers=rt.hdr(other))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "succeeded" and r.json()["repo_change"]["pr"]["number"] == 1
    assert _rows(b.id)[1].acting_user_id == other.user_id and len(gh.pushes) == 1


async def test_a_second_click_while_publishing_returns_the_current_state(client, pub, gh, acme, rt):
    b, _, _ = pub()
    lock = publish._try_lock(b.id)
    try:
        r = await client.post(f"/api/builds/{b.id}/publish", json={}, headers=rt.hdr(acme))
    finally:
        publish._unlock(lock, b.id)
    assert r.status_code == 200 and r.json()["status"] == "publishing" and gh.pushes == []


def test_a_cancel_after_the_pr_opened_still_records_the_pr(pub, gh, monkeypatch, rt):
    real = publish._open_pull_request

    def then_cancel(*a, **kw):
        pr = real(*a, **kw)
        with session_scope() as s:
            lifecycle.request_cancel(s, lifecycle.lock_build(s, a[1].build_id), "Ana")
        return pr

    monkeypatch.setattr(publish, "_open_pull_request", then_cancel)
    b, head, _ = pub()
    assert publish.run_once(b.id).status == "cancelled"
    build, rc = _rows(b.id)
    assert build.status == "cancelled" and (rc.pr_number, rc.pushed_sha, rc.pr_draft) == (1, head, False)
    assert rc.pr_url.endswith("/pull/1")
    assert ("note", "Pull request #1 was opened before the cancel landed — close it on GitHub if unwanted.") \
        in rt.kinds(b.id)
