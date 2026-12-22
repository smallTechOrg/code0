"""R3-G required test 8 — the CI / preview watcher: it reads checks, statuses and deployments for the pushed sha
with the one scope that allows it (``github:code.write``), writes only the pull request's body, and stops at
``watch_until`` or when GitHub access runs out."""

from __future__ import annotations

import importlib.util
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from code0.db.engine import session_scope
from code0.db.models import RepoChange, utcnow
from code0.repo import publish, watch

REPO = "acme-org/greeter"


def _support():
    name = "code0_tests_publish_support"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().parents[2] / "fixtures" / "publish_support.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


@pytest.fixture
def opened(make_build, gh, tmp_path, acme):
    """A published change (PR #1, ``next_watch_at`` due) → ``(build, head)``."""
    b, head, _ = _support().make_publishing(make_build, gh, tmp_path, tenant="acme", user_id=acme.user_id, repo=REPO)
    assert publish.run_once(b.id).status == "opened"
    gh.patches.clear()
    return b, head


def _rc(build_id):
    with session_scope() as s:
        rc = s.get(RepoChange, build_id)
        s.expunge(rc)
        return rc


def _due(build_id, **cols):
    sets = ", ".join(f"{k} = :{k}" for k in ("next_watch_at", *cols))
    with session_scope() as s:
        s.execute(text(f"UPDATE repo_changes SET {sets} WHERE build_id = :i"),
                  {"next_watch_at": utcnow() - timedelta(seconds=1), "i": build_id, **cols})


def test_ci_and_preview_land_in_the_pr_body_with_a_body_only_patch(opened, gh):
    b, head = opened
    gh.add_check(REPO, head, "unit", "completed", "success")
    gh.add_check(REPO, head, "lint", "in_progress", None)
    gh.add_deployment(REPO, head, "preview", "https://pr-1.example.dev", "success")
    gh.add_deployment(REPO, head, "production", "https://prod.example.dev", "success", production=True)
    assert watch.sweep(budget_s=20) == 1
    rc = _rc(b.id)
    assert (rc.ci["total"], rc.ci["success"], rc.ci["pending"]) == (2, 1, 1)
    assert rc.preview_url == "https://pr-1.example.dev" and rc.next_watch_at > utcnow()
    (pr,) = gh.pulls[REPO]
    assert "2 checks: 1 passed, 1 pending" in pr["body"] and "<https://pr-1.example.dev>" in pr["body"]
    assert gh.patches == [(REPO, 1, ["body"])] and pr["draft"] is False and pr["title"].startswith("code0:")
    # nothing changed → no second PATCH
    _due(b.id)
    watch.sweep(budget_s=20)
    assert len(gh.patches) == 1


def test_a_production_deployment_and_an_http_url_are_ignored(opened, gh):
    b, head = opened
    gh.add_deployment(REPO, head, "production", "https://prod.example.dev", "success", production=True)
    gh.add_deployment(REPO, head, "Prod-eu", "https://prod2.example.dev", "success")
    gh.add_deployment(REPO, head, "preview", "http://insecure.example.dev", "success")
    watch.sweep(budget_s=20)
    assert _rc(b.id).preview_url is None and gh.patches == []


def test_a_preview_commit_status_is_the_fallback(opened, gh):
    b, head = opened
    gh.add_status(REPO, head, "vercel", "success", "https://vercel.example.app/pr-1")
    watch.sweep(budget_s=20)
    assert _rc(b.id).preview_url == "https://vercel.example.app/pr-1" and len(gh.patches) == 1


def test_the_watcher_borrows_the_scope_that_carries_deployments_read(opened, gh):
    from code0.github import access

    b, _ = opened
    access.reset_caches()
    gh.exchange.requests.clear()
    watch.sweep(budget_s=20)
    assert [q["scope"] for q in gh.exchange.requests if q["kind"] == "github"] == ["github:code.write"]
    # and it only ever read checks / statuses / deployments, then wrote the PR body
    paths = [r[1] for r in gh.requests if "/repos/" in r[1]]
    assert not any("merge" in p or p.endswith("/git/refs") for p in paths)


def test_lost_access_stops_the_watch_with_a_note(opened, gh):
    from code0.github import access

    b, _ = opened
    with session_scope() as s:                       # the approver can no longer be borrowed for
        s.execute(text("UPDATE users SET sub = 'zer0|gone' WHERE id = (SELECT acting_user_id FROM repo_changes "
                       "WHERE build_id = :i)"), {"i": b.id})
    access.reset_caches()
    assert watch.sweep(budget_s=20) == 1
    rc = _rc(b.id)
    assert rc.watch_note == watch.STOPPED_ACCESS and rc.next_watch_at is None and rc.watch_until <= utcnow()
    gh.requests.clear()
    _due(b.id)
    assert watch.sweep(budget_s=20) == 0 and gh.requests == []


def test_the_last_run_settles_the_body_and_after_watch_until_nothing_is_called(opened, gh):
    b, head = opened
    soon = utcnow() + timedelta(seconds=30)
    _due(b.id, watch_until=soon)
    assert watch.sweep(budget_s=20) == 1
    rc = _rc(b.id)
    assert rc.next_watch_at is None
    assert "This repo's CI didn't report a preview deploy." in gh.pulls[REPO][0]["body"]
    assert gh.pulls[REPO][0]["draft"] is False
    gh.requests.clear()
    gh.patches.clear()
    with session_scope() as s:
        s.execute(text("UPDATE repo_changes SET watch_until = now() - interval '1 minute', "
                       "next_watch_at = now() - interval '2 minute' WHERE build_id = :i"), {"i": b.id})
    assert watch.sweep(budget_s=20) == 0 and gh.requests == [] and gh.patches == []


def test_a_github_failure_retries_later(opened, gh):
    b, _ = opened
    gh.fail_next(1, 503)
    assert watch.sweep(budget_s=20) == 1
    rc = _rc(b.id)
    assert rc.next_watch_at > utcnow() and rc.watch_note is None
