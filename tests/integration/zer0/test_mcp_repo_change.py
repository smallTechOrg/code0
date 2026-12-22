"""R4-B — repo changes over MCP: ``start_repo_change``, ``approve_repo_change`` (a Zer0 Confirm, run as the
presser), ``publish_repo_change``. A REAL ``mcp`` SDK client through ``Zer0.session`` against the app, identities
minted by the fake signer (``linked: true``), the fake GitHub behind the fake Zer0 exchange (``github_world``)."""

from __future__ import annotations

import importlib.util
import logging
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from code0.db.engine import session_scope
from code0.db.models import Build, BuildStatus, Event, RepoChange, User, Zer0Delegation, utcnow
from code0.storage import base_bundle_key, get_storage

from .conftest import ACME_REPO, BASE, OTHER_REPO, auth_lines, text_of

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
REQUEST = "Change the home page heading to Hello, code0"
NO_SUCH = "No such change."
LINK = "Link your Slack account to Zer0 first — Zer0 sent you a one-time link."
EDITOR_ONLY = "You need editor access to code0 to change repos. Ask a Zer0 admin."
REPLAYED = "That request was already used once. Ask Zer0 again."
NOT_AWAITING = "This plan isn't waiting for approval."
PLAN_CHANGED = "The plan changed — check the change's status for the new version."
UNAVAILABLE = "GitHub or Zer0 is unavailable right now. Try again in a minute."
SCOPE_SENTENCE = "Your team's Zer0 admin needs to allow this for code0 on GitHub. Zer0 says: "
PLAN = {
    "summary": "Change the home heading to Hello there",
    "approach": "Change the HEADING constant in greet/app.py and update the home page test.",
    "files": [{"path": "greet/app.py", "change": "modify", "why": "the heading lives here"},
              {"path": "tests/test_app.py", "change": "modify", "why": "the test pins the heading"}],
    "risks": [], "questions": [], "test_command": "python3 -m unittest discover -s tests -q",
    "test_reason": "unittest in tests/", "ui_change": False, "pages": [], "app_command": None,
    "mock_html": None}


def _support():
    name = "code0_tests_publish_support"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "publish_support.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


# ---- helpers ------------------------------------------------------------------------------------------------


def ident(world, role="editor", tenant="acme", sub="u_ana_acme_0000001", **kw):
    return world.signer.mint_identity(role=role, tenant=tenant, sub=sub, **kw)


def _person(tenant="acme", sub="u_ana_acme_0000001"):
    with session_scope() as s:
        return s.execute(select(User).where(User.tenant == tenant, User.sub == sub)).scalar_one_or_none()


def _count_builds() -> int:
    with session_scope() as s:
        return s.execute(select(func.count()).select_from(Build)).scalar_one()


def _clones(world, repo=None) -> list:
    return [r for r in world.github.requests if "git-upload-pack" in r[1] and (repo is None or f"/{repo}.git" in r[1])]


def _seed_change(make_build, status="awaiting_approval", tenant="acme", **fields):
    """A repo change; ``awaiting_approval`` goes through the real ``record_plan`` (plan version 1)."""
    from code0.builds import lifecycle
    from code0.repo import service

    now = utcnow()
    first = "running" if status == "awaiting_approval" else status
    b = make_build(idea="heading", tenant=tenant, kind="repo_change", status=first, skip_intake=True,
                   bundle_kind="base", queued_at=now, stage="queued", title="acme-org/greeter: heading",
                   started_at=now if first == "running" else None, heartbeat_at=now if first == "running" else None)
    with session_scope() as s:
        s.add(RepoChange(build_id=b.id, tenant=tenant, repo_full_name=ACME_REPO, repo_id=7,
                         repo_url="https://github.com/acme-org/greeter", base_branch="main", base_sha="a" * 40,
                         branch=f"code0/{b.id}", request=REQUEST, next_session="plan", shots_key="k" * 43,
                         **fields))
    if status == "awaiting_approval":
        with session_scope() as s:
            build = lifecycle.lock_build(s, b.id)
            assert service.record_plan(s, build, {"plan": dict(PLAN)}) == 1
    return b.id


def _snap(build_id: str) -> dict:
    with session_scope() as s:
        b, rc = s.get(Build, build_id), s.get(RepoChange, build_id)
        evs = [(e.seq, e.kind, e.title) for e in s.execute(
            select(Event).where(Event.build_id == build_id).order_by(Event.seq)).scalars()]
        return {"build": {c.key: getattr(b, c.key) for c in Build.__mapper__.column_attrs},
                "change": {c.key: getattr(rc, c.key) for c in RepoChange.__mapper__.column_attrs}, "events": evs}


def _row(build_id: str):
    with session_scope() as s:
        b, rc = s.get(Build, build_id), s.get(RepoChange, build_id)
        s.expunge(b)
        s.expunge(rc)
        return b, rc


# ---- 1. start -----------------------------------------------------------------------------------------------


async def test_an_editor_starts_a_repo_change_as_themselves(zer0, github_world):
    w = github_world
    result = await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST}, identity=ident(w))
    assert result.is_error is False, text_of(result)
    out = result.structured_content
    cid = out["change_id"]
    assert out == {"change_id": cid, "url": f"{BASE}/b/{cid}", "status": "queued", "state": "planning",
                   "repo": ACME_REPO}
    assert f"Started change {cid} on {ACME_REPO}." in text_of(result) and "ghs_" not in text_of(result)
    person = _person()
    assert person is not None and person.notify_default is False
    b, rc = _row(cid)
    assert (b.kind, b.origin, b.notify, b.tenant, b.status) == ("repo_change", "mcp", True, "acme", "queued")
    assert b.created_by == person.id and rc.repo_full_name == ACME_REPO and rc.next_session == "plan"
    assert get_storage().exists(base_bundle_key(cid))
    kinds = [(r["kind"], r["subject_kind"], r["scope"]) for r in w.exchange.requests]
    assert kinds == [("delegation", "identity", None), ("github", "delegation", "github:read")]
    with session_scope() as s:
        left = s.get(Zer0Delegation, person.id).expires_at - utcnow()
    assert timedelta(minutes=29) < left < timedelta(minutes=31)


async def test_a_bare_name_means_the_teams_org_and_never_changes_the_web_default(zer0, github_world):
    w = github_world
    result = await zer0.call("start_repo_change", {"repo": "greeter", "request": REQUEST}, identity=ident(w))
    assert result.is_error is False, text_of(result)
    assert result.structured_content["repo"] == ACME_REPO
    assert _row(result.structured_content["change_id"])[1].repo_full_name == ACME_REPO
    # the second call reuses the stored 30-minute delegation: no second identity exchange
    again = await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST + " again"},
                            identity=ident(w))
    assert again.is_error is False, text_of(again)
    assert [r["subject_kind"] for r in w.exchange.requests if r["kind"] == "delegation"] == ["identity"]
    assert _person().notify_default is False


async def test_start_never_approves_anything(zer0, github_world):
    result = await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST}, identity=ident(github_world))
    b, rc = _row(result.structured_content["change_id"])
    assert rc.approved_by is None and rc.approved_plan_version is None and b.status == "queued"
    assert not any(r["scope"] == "github:code.write" for r in github_world.exchange.requests)


# ---- 3. start refusals --------------------------------------------------------------------------------------


async def _refused(zer0, w, args, sentence, identity=None, tool="start_repo_change"):
    before = _count_builds()
    result = await zer0.call(tool, args, identity=identity or ident(w))
    assert result.is_error is True, text_of(result)
    assert text_of(result).startswith(sentence), text_of(result)
    assert result.structured_content is None
    assert _count_builds() == before and _clones(w) == []
    return result


async def test_an_unlinked_identity_is_told_to_link_and_nothing_happens(zer0, github_world):
    w = github_world
    await _refused(zer0, w, {"repo": ACME_REPO, "request": REQUEST}, LINK,
                   identity=w.signer.mint_unlinked(role="editor", tenant="acme"))
    assert w.exchange.requests == []


async def test_a_viewer_cannot_change_repos(zer0, github_world):
    w = github_world
    await _refused(zer0, w, {"repo": ACME_REPO, "request": REQUEST}, EDITOR_ONLY, identity=ident(w, role="viewer"))
    assert w.exchange.requests == []


@pytest.mark.parametrize("args,sentence", [
    ({"repo": "a b", "request": REQUEST},
     "Give the repo as owner/name, or just its name in your team's GitHub organisation."),
    ({"repo": "x" * 141, "request": REQUEST},
     "Give the repo as owner/name, or just its name in your team's GitHub organisation."),
    ({"repo": "a/b/c", "request": REQUEST},
     "Give the repo as owner/name, or just its name in your team's GitHub organisation."),
    ({"repo": 5, "request": REQUEST},
     "Give the repo as owner/name, or just its name in your team's GitHub organisation."),
    ({"repo": ACME_REPO, "request": "123456789"}, "Describe the change in 10–4000 characters."),
    ({"repo": ACME_REPO, "request": "z" * 4001}, "Describe the change in 10–4000 characters."),
    ({"repo": ACME_REPO, "request": "a" * 16001}, "Describe the change in 10–4000 characters."),
    ({"repo": ACME_REPO, "request": 12}, "Describe the change you want."),
    ({"repo": ACME_REPO}, "Describe the change you want."),
])
async def test_bad_arguments_are_plain_sentences_and_create_nothing(zer0, github_world, args, sentence):
    await _refused(zer0, github_world, args, sentence)
    assert github_world.exchange.requests == []


async def test_the_same_identity_used_twice_is_a_replay(zer0, github_world):
    w = github_world
    token = ident(w)
    first = await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST}, identity=token)
    assert first.is_error is False, text_of(first)
    again = await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST}, identity=token)
    assert again.is_error is True and text_of(again) == REPLAYED
    assert _count_builds() == 1


async def test_a_replay_is_refused_before_anything_else_is_checked(zer0, github_world):
    w = github_world
    token = ident(w)
    bad = await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST}, identity=ident(w, role="viewer"))
    assert bad.is_error is True
    first = await zer0.call("approve_repo_change", {"change_id": "b_zzzzzzzzzz", "plan_version": 1}, identity=token)
    assert text_of(first) == NO_SUCH                                  # the jti was spent on a refused call
    again = await zer0.call("approve_repo_change", {"change_id": "b_zzzzzzzzzz", "plan_version": 1}, identity=token)
    assert text_of(again) == REPLAYED


async def test_no_claude_login_is_the_policy_sentence(zer0, github_world, no_claude_login):
    await _refused(zer0, github_world, {"repo": ACME_REPO, "request": REQUEST},
                   "No Claude login for this team yet — a code0 admin can add one in Settings.")


async def test_a_team_without_a_github_connection_is_told_to_connect_it(zer0, github_world):
    w = github_world
    await _refused(zer0, w, {"repo": ACME_REPO, "request": REQUEST},
                   "Connect GitHub for your team in Zer0 first. Zer0 says: GitHub is not connected for beta",
                   identity=ident(w, tenant="beta", sub="u_bea_beta_00000001"))


async def test_another_teams_repo_is_not_found_and_never_cloned(zer0, github_world):
    w = github_world
    await _refused(zer0, w, {"repo": OTHER_REPO, "request": REQUEST}, "Repo not found in your team's GitHub.")
    await _refused(zer0, w, {"repo": "acme-org/nothing-here", "request": REQUEST},
                   "Repo not found in your team's GitHub.")


async def test_a_sixth_unfinished_change_is_refused(zer0, github_world, make_build):
    for _ in range(5):
        _seed_change(make_build, "queued")
    before = _count_builds()
    result = await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST}, identity=ident(github_world))
    assert result.is_error is True
    assert text_of(result) == "Your team already has 5 repo changes in progress — finish or cancel one first."
    assert _count_builds() == before and _clones(github_world) == []


async def test_zer0_being_down_is_the_unavailable_sentence(zer0, github_world):
    w = github_world
    w.exchange.fail_next(1, "temporarily_unavailable", 503)
    await _refused(zer0, w, {"repo": ACME_REPO, "request": REQUEST}, UNAVAILABLE)


@pytest.mark.parametrize("reason,sentence", [
    ("invalid_grant", "code0 couldn't get GitHub access for you from Zer0. Ask again."),
    ("invalid_client", "code0 couldn't get GitHub access for you."),
])
async def test_github_access_errors_use_the_mcp_sentences(zer0, github_world, reason, sentence):
    w = github_world
    w.exchange.fail_next(1, reason, 401 if reason == "invalid_client" else 400)
    await _refused(zer0, w, {"repo": ACME_REPO, "request": REQUEST}, sentence)


# ---- 4. approve through a Confirm ---------------------------------------------------------------------------


async def test_an_editor_approves_the_plan_version_they_saw(zer0, github_world, make_build):
    w = github_world
    cid = _seed_change(make_build)
    result = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 1}, identity=ident(w))
    assert result.is_error is False, text_of(result)
    assert result.structured_content == {"change_id": cid, "url": f"{BASE}/b/{cid}", "status": "queued",
                                         "state": "working", "approved_plan_version": 1}
    assert f"Approved plan version 1 of {cid}." in text_of(result)
    person = _person()
    b, rc = _row(cid)
    assert b.status == "queued" and rc.next_session == "change" and rc.approved_plan_version == 1
    assert rc.approved_by == person.id == rc.acting_user_id
    with session_scope() as s:
        titles = [e.title for e in s.execute(select(Event).where(Event.build_id == cid)).scalars()]
    assert "Plan approved by Ana Rao" in titles
    assert [r["scope"] for r in w.exchange.requests if r["kind"] == "github"] == ["github:code.write"]


async def test_a_stale_plan_version_changes_nothing(zer0, github_world, make_build):
    cid = _seed_change(make_build)
    before = _snap(cid)
    result = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 2}, identity=ident(github_world))
    assert result.is_error is True and text_of(result) == PLAN_CHANGED
    assert _snap(cid) == before


async def test_a_change_that_is_not_awaiting_has_nothing_to_approve(zer0, github_world, make_build):
    cid = _seed_change(make_build, "queued")
    before = _snap(cid)
    result = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 1}, identity=ident(github_world))
    assert result.is_error is True and text_of(result) == NOT_AWAITING and _snap(cid) == before


async def test_only_an_editor_can_approve(zer0, github_world, make_build):
    w = github_world
    cid = _seed_change(make_build)
    before = _snap(cid)
    viewer = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 1},
                             identity=ident(w, role="viewer"))
    assert (viewer.is_error, text_of(viewer)) == (True, EDITOR_ONLY)
    unlinked = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 1},
                               identity=w.signer.mint_unlinked(role="editor", tenant="acme"))
    assert (unlinked.is_error, text_of(unlinked)) == (True, LINK)
    assert _snap(cid) == before and w.exchange.requests == []


async def test_a_replayed_identity_cannot_approve_twice(zer0, github_world, make_build):
    w = github_world
    cid = _seed_change(make_build)
    token = ident(w)
    ok = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 1}, identity=token)
    assert ok.is_error is False
    again = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 1}, identity=token)
    assert (again.is_error, text_of(again)) == (True, REPLAYED)


async def test_unknown_foreign_and_non_change_ids_are_the_same_answer(zer0, github_world, make_build):
    w = github_world
    mvp = make_build(tenant="acme", status="queued")
    foreign = _seed_change(make_build, tenant="smalltech")
    before = _snap(foreign)
    answers = []
    for bid in (mvp.id, "b_zzzzzzzzzz", foreign, "", "x" * 200, "../etc"):
        result = await zer0.call("approve_repo_change", {"change_id": bid, "plan_version": 1}, identity=ident(w))
        answers.append(result.model_dump_json())
        assert (result.is_error, text_of(result)) == (True, NO_SUCH)
    assert len(set(answers)) == 1
    assert _snap(foreign) == before and w.exchange.requests == []


async def test_a_team_that_may_not_write_cannot_approve(zer0, github_world, make_build):
    w = github_world
    w.exchange.link_scopes["acme"] = {"github:read"}
    cid = _seed_change(make_build)
    before = _snap(cid)
    result = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 1}, identity=ident(w))
    assert result.is_error is True and text_of(result).startswith(SCOPE_SENTENCE + "Scope github:code.write")
    assert _snap(cid) == before and _row(cid)[0].status == "awaiting_approval"


@pytest.mark.parametrize("version", [0, -1, True, "1", 1.5, None])
async def test_the_plan_version_must_be_a_whole_number(zer0, github_world, make_build, version):
    cid = _seed_change(make_build)
    before = _snap(cid)
    result = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": version},
                             identity=ident(github_world))
    assert result.is_error is True and text_of(result) == "plan_version must be a whole number of 1 or more."
    assert _snap(cid) == before


# ---- 5. publish ---------------------------------------------------------------------------------------------


def _approver(tenant="acme"):
    from code0.auth.sessions import upsert_user

    with session_scope() as s:
        return upsert_user(s, tenant=tenant, sub="zer0|approver-0001", email="approver@acme.example",
                           name="Approver").id


@pytest.fixture
def publishing(github_world, make_build, tmp_path):
    uid = _approver()
    b, head, _ = _support().make_publishing(make_build, github_world.github, tmp_path, tenant="acme",
                                            user_id=uid, repo=ACME_REPO, notify=True)
    return b, head


async def test_a_lapsed_approver_asks_for_someone_once_and_another_editor_publishes(zer0, github_world, publishing,
                                                                                    caplog):
    from code0.notify import outbox
    from code0.repo import publish

    w = github_world
    b, head = publishing
    assert publish.run_once(b.id).status == "error"
    assert publish.run_once(b.id).status == "error"                  # the second failed attempt adds no event
    with session_scope() as s:
        needs = [(e.title, e.detail) for e in s.execute(
            select(Event).where(Event.build_id == b.id, Event.kind == "needs_you")).scalars()]
    assert needs == [("code0 needs someone to open the pull request", {"publish": True})]
    assert _row(b.id)[1].publish_error and _row(b.id)[0].status == "publishing"
    assert outbox.enqueue_build(b.id) == 1
    with session_scope() as s:
        from code0.db.models import NotificationRow

        row = s.execute(select(NotificationRow).where(NotificationRow.build_id == b.id)).scalar_one()
        n = outbox.compose(s, row, s.get(Build, b.id))
    assert n.title == "code0 needs you to open the pull request: acme-org/greeter: heading"
    assert f'publish code0 change {b.id}' in n.text and n.deadline_at is None

    other = ident(w, sub="u_other_editor_00001", name="Other Editor")
    result = await zer0.call("publish_repo_change", {"change_id": b.id}, identity=other)
    assert result.is_error is False, text_of(result)
    out = result.structured_content
    assert out["change_id"] == b.id and out["status"] == "succeeded" and out["publish_error"] is None
    assert out["pr"] == {"number": 1, "url": out["pr"]["url"], "draft": False} and out["pr"]["url"].endswith("/pull/1")
    assert "Opened pull request #1" in text_of(result)
    person = _person(sub="u_other_editor_00001")
    assert _row(b.id)[1].acting_user_id == person.id
    assert [p[1] for p in w.github.pushes] == [f"refs/heads/code0/{b.id}"]
    assert "ghs_" not in text_of(result) and "z0d_" not in text_of(result)


async def test_publish_refuses_a_change_that_is_not_publishing(zer0, github_world, make_build):
    cid = _seed_change(make_build)
    before = _snap(cid)
    result = await zer0.call("publish_repo_change", {"change_id": cid}, identity=ident(github_world))
    assert (result.is_error, text_of(result)) == (True, "Nothing to publish.")
    assert _snap(cid) == before and github_world.github.pushes == []


async def test_publish_while_another_publish_runs_is_busy(zer0, github_world, publishing):
    from code0.repo import publish

    b, _ = publishing
    conn = publish._try_lock(b.id)
    try:
        result = await zer0.call("publish_repo_change", {"change_id": b.id}, identity=ident(github_world))
    finally:
        publish._unlock(conn, b.id)
    assert text_of(result).startswith("code0 is already opening the pull request. Ask for the status in a minute.")
    assert github_world.github.pushes == [] and _row(b.id)[0].status == "publishing"


async def test_publish_needs_an_editor_a_linked_person_and_the_right_tenant(zer0, github_world, publishing):
    w = github_world
    b, _ = publishing
    before = _snap(b.id)
    assert text_of(await zer0.call("publish_repo_change", {"change_id": b.id},
                                   identity=ident(w, role="viewer"))) == EDITOR_ONLY
    assert text_of(await zer0.call("publish_repo_change", {"change_id": b.id},
                                   identity=w.signer.mint_unlinked(role="editor", tenant="acme"))) == LINK
    foreign = await zer0.call("publish_repo_change", {"change_id": b.id}, identity=ident(w, tenant="smalltech"))
    unknown = await zer0.call("publish_repo_change", {"change_id": "b_zzzzzzzzzz"}, identity=ident(w, tenant="smalltech",
                                                                                                    sub="u_x_smalltech_0001"))
    assert (foreign.is_error, text_of(foreign)) == (True, NO_SUCH) and foreign.model_dump_json() == unknown.model_dump_json()
    assert _snap(b.id) == before and w.github.pushes == []


async def test_a_publisher_whose_team_may_not_write_gets_the_mcp_sentence(zer0, github_world, publishing):
    w = github_world
    b, _ = publishing
    w.exchange.link_scopes["acme"] = {"github:read"}
    result = await zer0.call("publish_repo_change", {"change_id": b.id}, identity=ident(w))
    assert result.is_error is True and text_of(result).startswith(SCOPE_SENTENCE)
    assert _row(b.id)[0].status == "publishing" and w.github.pushes == []


# ---- 7. logs ------------------------------------------------------------------------------------------------


async def test_one_auth_line_per_call_with_the_decision_and_never_the_token(zer0, github_world, make_build, all_logs):
    w = github_world
    cid = _seed_change(make_build)
    tokens = {
        "allowed": ident(w), "unlinked": w.signer.mint_unlinked(role="editor", tenant="acme"),
        "below_editor": ident(w, role="viewer"), "bad_arguments": ident(w),
    }
    ok = await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST}, identity=tokens["allowed"])
    await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST}, identity=tokens["unlinked"])
    await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST}, identity=tokens["below_editor"])
    await zer0.call("start_repo_change", {"repo": "a b", "request": REQUEST}, identity=tokens["bad_arguments"])
    await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST}, identity=tokens["allowed"])
    await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 9}, identity=ident(w))
    lines = [(r.tool, r.decision) for r in auth_lines(all_logs)]
    assert lines == [("start_repo_change", "allowed"), ("start_repo_change", "unlinked"),
                     ("start_repo_change", "below_editor"), ("start_repo_change", "bad_arguments"),
                     ("start_repo_change", "replay"), ("approve_repo_change", "refused_plan_changed")]
    first = auth_lines(all_logs)[0]
    assert first.build_id == ok.structured_content["change_id"] and first.role == "editor"
    blob = all_logs.text + " ".join(str(r.__dict__) for r in all_logs.records)
    for token in tokens.values():
        assert token not in blob
    assert "z0d_" not in blob and "ghs_" not in blob


# ---- 8. listing ---------------------------------------------------------------------------------------------


async def test_tools_list_has_the_three_write_tools_with_their_exact_schemas(zer0):
    tools = {t.name: t for t in await zer0.list_tools()}
    for name in ("start_repo_change", "approve_repo_change", "publish_repo_change"):
        assert name in tools and tools[name].annotations.read_only_hint is False
        assert tools[name].input_schema["additionalProperties"] is False
    sch = {n: tools[n].input_schema for n in ("start_repo_change", "approve_repo_change", "publish_repo_change")}
    assert set(sch["start_repo_change"]["properties"]) == {"repo", "request"}
    assert sch["start_repo_change"]["required"] == ["repo", "request"]
    assert sch["start_repo_change"]["properties"]["repo"]["maxLength"] == 140
    assert set(sch["approve_repo_change"]["properties"]) == {"change_id", "plan_version"}
    assert sch["approve_repo_change"]["required"] == ["change_id", "plan_version"]
    assert sch["approve_repo_change"]["properties"]["plan_version"]["minimum"] == 1
    assert sch["approve_repo_change"]["properties"]["change_id"]["maxLength"] == 64
    assert set(sch["publish_repo_change"]["properties"]) == {"change_id"}
    assert sch["publish_repo_change"]["required"] == ["change_id"]
    assert "never pushes to the main branch and never merges" in tools["start_repo_change"].description


# ---- 9. two tenants -----------------------------------------------------------------------------------------


async def test_a_person_in_two_teams_has_two_people_and_two_delegations(zer0, github_world):
    w = github_world
    sub = "u_both_teams_000001"
    a = await zer0.call("start_repo_change", {"repo": ACME_REPO, "request": REQUEST},
                        identity=ident(w, sub=sub, tenant="acme"))
    s = await zer0.call("start_repo_change", {"repo": OTHER_REPO, "request": REQUEST},
                        identity=ident(w, sub=sub, tenant="smalltech"))
    assert a.is_error is False and s.is_error is False, (text_of(a), text_of(s))
    with session_scope() as db:
        users = list(db.execute(select(User).where(User.sub == sub)).scalars())
        assert sorted(u.tenant for u in users) == ["acme", "smalltech"]
        assert db.execute(select(func.count()).select_from(Zer0Delegation)).scalar_one() == 2
        assert {db.get(Build, c).tenant for c in (a.structured_content["change_id"],
                                                  s.structured_content["change_id"])} == {"acme", "smalltech"}
    assert sorted((r["tenant"], r["subject_kind"]) for r in w.exchange.requests if r["kind"] == "delegation") == [
        ("acme", "identity"), ("smalltech", "identity")]
    assert sorted(r["tenant"] for r in w.exchange.requests if r["kind"] == "github") == ["acme", "smalltech"]


# ---- helpers, directly -----------------------------------------------------------------------------------------


def test_resolve_repo_and_the_github_sentences():
    from code0.errors import AppError
    from code0.github.exchange import access_error
    from code0.zer0.repo_tools import BAD_REPO, github_refusal, resolve_repo

    assert resolve_repo("acme-org/greeter", "acme-org") == "acme-org/greeter"
    assert resolve_repo(" greeter ", "acme-org") == "acme-org/greeter"
    assert resolve_repo("my.repo_1-x", "acme-org") == "acme-org/my.repo_1-x"
    for bad in ("a b", "", "a/b/c", "..", ".", "x" * 141, 5, None, "-x/y", "acme-org/.."):
        with pytest.raises(AppError) as e:
            resolve_repo(bad, "acme-org")
        assert e.value.message == BAD_REPO
    with pytest.raises(AppError):
        resolve_repo("greeter", None)                       # a bare name needs the team's org
    assert github_refusal(access_error("not_configured")) == "GitHub via Zer0 isn't set up for this code0 yet."
    assert github_refusal(access_error("no_delegation")) == (
        "code0 couldn't get GitHub access for you from Zer0. Ask again.")
    assert github_refusal(access_error("not_connected", "GitHub is not connected for beta.")) == (
        "Connect GitHub for your team in Zer0 first. Zer0 says: GitHub is not connected for beta.")
    assert github_refusal(access_error("scope")) == "Your team's Zer0 admin needs to allow this for code0 on GitHub."
    assert github_refusal(access_error("unavailable")) == UNAVAILABLE
    assert github_refusal(access_error("refused")) == "code0 couldn't get GitHub access for you."


def _give_the_approver_a_delegation():
    from code0.github import delegations
    from code0.github.exchange import Delegation

    with session_scope() as s:
        delegations.save(s, s.get(User, _approver()),
                         Delegation(token="z0d_not_known_to_zer0", expires_at=utcnow() + timedelta(hours=1)))


def _needs_you_count(build_id: str) -> int:
    with session_scope() as s:
        return s.execute(select(func.count()).select_from(Event).where(
            Event.build_id == build_id, Event.kind == "needs_you")).scalar_one()


async def test_a_delegation_zer0_no_longer_knows_is_a_lapsed_approver(github_world, publishing):
    from code0.repo import publish

    b, _ = publishing
    _give_the_approver_a_delegation()
    assert publish.run_once(b.id).status == "error"                      # Zer0 answers invalid_grant
    assert _needs_you_count(b.id) == 1


async def test_a_zer0_outage_is_not_a_lapsed_approver(github_world, publishing):
    from code0.repo import publish

    b, _ = publishing
    _give_the_approver_a_delegation()
    github_world.exchange.fail_next(1, "temporarily_unavailable", 503)
    assert publish.run_once(b.id).status == "error"
    assert _row(b.id)[1].publish_error == "GitHub or Zer0 is unavailable right now. Try again in a minute."
    assert _needs_you_count(b.id) == 0


# ---- audit fixes: state that changes between approve's early read and its lock ------------------------------------


def _during_exchange(monkeypatch, mutate):
    from code0.zer0 import repo_tools

    orig = repo_tools.github_person

    def patched(s, who, raw):
        user = orig(s, who, raw)
        mutate()
        return user

    monkeypatch.setattr(repo_tools, "github_person", patched)


async def test_a_plan_recorded_during_the_exchange_is_never_approved_unseen(zer0, github_world, make_build, monkeypatch):
    cid = _seed_change(make_build)

    def mutate():       # a revision's plan v2 lands while the person's identity is being exchanged
        with session_scope() as s:
            rc = s.get(RepoChange, cid)
            rc.plan_version = 2
            rc.plan = {**rc.plan, "summary": "UNSEEN PLAN V2"}

    _during_exchange(monkeypatch, mutate)
    before = _snap(cid)
    result = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 1}, identity=ident(github_world))
    assert (result.is_error, text_of(result)) == (True, PLAN_CHANGED)
    after = _snap(cid)
    assert after["build"] == before["build"] and after["events"] == before["events"]
    assert after["change"]["approved_by"] is None and after["change"]["approved_plan_version"] is None
    assert after["change"]["plan_version"] == 2 and after["build"]["status"] == "awaiting_approval"


async def test_a_cancel_during_the_exchange_is_not_approved(zer0, github_world, make_build, monkeypatch):
    cid = _seed_change(make_build)

    def mutate():
        from code0.builds import lifecycle

        with session_scope() as s:
            lifecycle.finish(s, lifecycle.lock_build(s, cid), BuildStatus.cancelled)

    _during_exchange(monkeypatch, mutate)
    result = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 1}, identity=ident(github_world))
    assert (result.is_error, text_of(result)) == (True, NOT_AWAITING)
    b, rc = _row(cid)
    assert b.status == "cancelled" and rc.approved_by is None and rc.next_session == "plan"


async def test_two_racing_approves_approve_exactly_once(zer0, github_world, make_build):
    import asyncio

    cid = _seed_change(make_build)
    w = github_world
    results = await asyncio.gather(*[
        zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 1},
                  identity=ident(w, sub=f"u_racer_{n}_0000000001")) for n in range(2)])
    texts = sorted(text_of(r) for r in results)
    assert sorted(r.is_error for r in results) == [False, True]
    assert any(t == NOT_AWAITING for t in texts)
    with session_scope() as s:
        approvals = s.execute(select(func.count()).select_from(Event).where(
            Event.build_id == cid, Event.kind == "approved")).scalar_one()
    assert approvals == 1 and _row(cid)[1].approved_plan_version == 1


@pytest.mark.parametrize("tool,args", [("approve_repo_change", {"plan_version": 1}), ("publish_repo_change", {})])
@pytest.mark.parametrize("bad", ["", "   ", "x" * 65, 5, None])
async def test_a_malformed_change_id_is_refused_before_the_jti_is_spent(zer0, github_world, tool, args, bad):
    from code0.zer0 import identity

    token = ident(github_world)
    result = await zer0.call(tool, {"change_id": bad, **args}, identity=token)
    assert (result.is_error, text_of(result)) == (True, NO_SUCH)
    assert github_world.exchange.requests == []
    jti = __import__("jwt").decode(token, options={"verify_signature": False})["jti"]
    assert identity.replay_cache.accept(jti) is True          # not spent


async def test_the_plan_notification_uses_the_events_own_plan_version_facts(github_world, make_build):
    from code0.notify import outbox

    cid = _seed_change(make_build)
    with session_scope() as s:
        s.get(Build, cid).notify = True
        rc = s.get(RepoChange, cid)
        rc.plan_version = 2                                       # revised since the event was written
        rc.plan = {**rc.plan, "summary": "A NEWER PLAN", "files": rc.plan["files"][:1]}
    outbox.enqueue_build(cid)
    from code0.db.models import NotificationRow

    with session_scope() as s:
        row = s.execute(select(NotificationRow).where(NotificationRow.build_id == cid)).scalar_one()
        n = outbox.compose(s, row, s.get(Build, cid))
    assert "Change the home heading to Hello there (plan version 1, 2 files)" in n.text and "NEWER" not in n.text
