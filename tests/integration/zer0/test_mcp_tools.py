"""Slice 4F — the three MCP tools (spec/api.md → "Zer0 MCP surface"), called by a REAL ``mcp`` SDK
streamable-HTTP client with identities from ``fake_zer0_signer.py``. Real app, real Postgres."""

from __future__ import annotations

import json
import time
from datetime import timedelta

from sqlalchemy import func, select

from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import Build, User, utcnow
from code0.tenants.service import NO_LOGIN_MESSAGE

from .conftest import BASE, MCP_TOKEN, auth_lines, text_of

IDEA = "a shared grocery list for a flat"
BELOW_EDITOR = "You need editor access to code0 to start builds. Ask a Zer0 admin."
UNLINKED = "Link your Slack account to Zer0 first — Zer0 sent you a one-time link."


def _builds() -> list[Build]:
    with session_scope() as s:
        rows = s.execute(select(Build).order_by(Build.created_at)).scalars().all()
        for r in rows:
            s.expunge(r)
        return rows


def _user_count() -> int:
    with session_scope() as s:
        return s.execute(select(func.count()).select_from(User)).scalar_one()


def _json_block(result) -> object:
    text = text_of(result)
    sentence, _, block = text.partition("\n\n")
    assert sentence and "\n" not in sentence          # one human sentence, then the JSON block
    return json.loads(block)


# ---- start_build -------------------------------------------------------------------------------------


async def test_editor_starts_a_build_owned_by_the_tenant_sub_user(zer0, signer, all_logs):
    sub = "u_editor000000000000"
    token = signer.mint_identity(sub=sub, role="editor", name="Ana Rao", email="ana@smalltech.in")
    result = await zer0.call("start_build", {"idea": f"  {IDEA}  "}, identity=token)
    assert result.is_error is False, text_of(result)
    out = result.structured_content
    assert set(out) == {"build_id", "url", "status"}
    assert out["url"] == f"{BASE}/b/{out['build_id']}"
    assert out["status"] == "intake"
    assert _json_block(result) == out
    (build,) = _builds()
    assert build.id == out["build_id"]
    assert (build.origin, build.notify, build.skip_intake, build.scope, build.tenant, build.idea) == (
        "mcp", True, True, "phase1", "smalltech", IDEA)
    with session_scope() as s:
        user = s.get(User, build.created_by)
        assert (user.tenant, user.sub, user.email, user.name) == ("smalltech", sub,
                                                                  "ana@smalltech.in", "Ana Rao")
    line = auth_lines(all_logs)[-1]
    assert (line.sub, line.tenant, line.tool, line.decision) == (sub, "smalltech", "start_build",
                                                                 "allowed")


async def test_start_build_reuses_the_existing_user_and_refreshes_name(zer0, signer):
    sub = "u_again0000000000000"
    r1 = await zer0.call("start_build", {"idea": IDEA},
                         identity=signer.mint_identity(sub=sub, name="Ana"))
    r2 = await zer0.call("start_build", {"idea": IDEA + " v2", "scope": "full"},
                         identity=signer.mint_identity(sub=sub, name="Ana Rao"))
    assert not r1.is_error and not r2.is_error
    builds = _builds()
    assert len(builds) == 2 and builds[0].created_by == builds[1].created_by
    assert builds[1].scope == "full"
    assert _user_count() == 1
    with session_scope() as s:
        assert s.get(User, builds[0].created_by).name == "Ana Rao"


async def test_same_sub_in_web_login_and_mcp_is_one_person(zer0, signer, make_user):
    """People are keyed by (tenant, sub): a web sign-in through Zer0 and Slack share the row."""
    from code0.auth.sessions import upsert_user

    sub = "u_shared000000000000"
    with session_scope() as s:
        web = upsert_user(s, tenant="smalltech", sub=sub, email="ana@smalltech.in", name="Ana")
        web_id = web.id
    result = await zer0.call("start_build", {"idea": IDEA}, identity=signer.mint_identity(sub=sub))
    assert not result.is_error
    assert _builds()[0].created_by == web_id
    assert _user_count() == 1


async def test_admin_may_start_too(zer0, signer):
    result = await zer0.call("start_build", {"idea": IDEA}, identity=signer.mint_identity(role="admin"))
    assert result.is_error is False


async def test_viewer_may_list_and_get_but_not_start(zer0, signer, make_build, all_logs):
    b = make_build(title="Grocery list", status="queued")
    viewer = lambda: signer.mint_identity(role="viewer")  # noqa: E731
    assert (await zer0.call("list_builds", {}, identity=viewer())).is_error is False
    assert (await zer0.call("get_build", {"build_id": b.id}, identity=viewer())).is_error is False
    result = await zer0.call("start_build", {"idea": IDEA}, identity=viewer())
    assert result.is_error is True
    assert text_of(result) == BELOW_EDITOR
    assert len(_builds()) == 1                      # nothing new
    assert auth_lines(all_logs)[-1].decision == "below_editor"


async def test_unlinked_slack_identity_may_list_but_not_start(zer0, signer, make_build, all_logs):
    b = make_build(title="Grocery list")
    users_before = _user_count()
    listed = await zer0.call("list_builds", {}, identity=signer.mint_unlinked(role="editor"))
    assert listed.is_error is False and [x["id"] for x in listed.structured_content["builds"]] == [b.id]
    got = await zer0.call("get_build", {"build_id": b.id}, identity=signer.mint_unlinked())
    assert got.is_error is False
    mine = await zer0.call("list_builds", {"mine": True}, identity=signer.mint_unlinked())
    assert mine.structured_content == {"builds": [], "total": 0, "truncated": False}
    result = await zer0.call("start_build", {"idea": IDEA},
                             identity=signer.mint_unlinked(role="editor"))
    assert result.is_error is True and text_of(result) == UNLINKED
    assert len(_builds()) == 1
    assert _user_count() == users_before            # no durable row for an unlinked person
    line = auth_lines(all_logs)[-1]
    assert (line.sub, line.decision) == ("slack:T0SMALL:U0BOB", "unlinked")


async def test_token_without_linked_claim_is_treated_as_unlinked_for_start(zer0, signer):
    result = await zer0.call("start_build", {"idea": IDEA},
                             identity=signer.mint_identity(linked=None))
    assert result.is_error is True and text_of(result) == UNLINKED
    # a slack: subject is never linked, whatever the claim says
    result = await zer0.call("start_build", {"idea": IDEA},
                             identity=signer.mint_identity(sub="slack:T1:U1", linked=True))
    assert result.is_error is True and text_of(result) == UNLINKED
    assert _builds() == []


async def test_replayed_jti_on_start_build_is_refused(zer0, signer, all_logs):
    token = signer.mint_identity()
    first = await zer0.call("start_build", {"idea": IDEA}, identity=token)
    assert first.is_error is False
    again = await zer0.call("start_build", {"idea": IDEA}, identity=token)
    assert again.is_error is True
    assert text_of(again) == "That request was already used once. Ask Zer0 again."
    assert len(_builds()) == 1
    assert auth_lines(all_logs)[-1].decision == "replay"
    # a fresh token (new jti) for the same person works
    assert (await zer0.call("start_build", {"idea": IDEA},
                            identity=signer.mint_identity(sub=signer.claims()["sub"]))).is_error is False


async def test_read_tools_do_not_burn_the_jti(zer0, signer):
    token = signer.mint_identity(role="viewer")
    for _ in range(2):
        assert (await zer0.call("list_builds", {}, identity=token)).is_error is False


async def test_tenant_without_a_claude_login_is_refused_plainly(zer0, signer, no_claude_login,
                                                                all_logs):
    result = await zer0.call("start_build", {"idea": IDEA}, identity=signer.mint_identity())
    assert result.is_error is True
    assert text_of(result) == NO_LOGIN_MESSAGE
    assert _builds() == [] and _user_count() == 0
    assert auth_lines(all_logs)[-1].decision == "refused_no_claude_login"


async def test_start_build_argument_errors_are_plain_and_store_nothing(zer0, signer):
    for args, message in (
            ({}, "Describe the idea in 10–4000 characters."),
            ({"idea": "too short"}, "Describe the idea in 10–4000 characters."),
            ({"idea": "x" * 4001}, "Describe the idea in 10–4000 characters."),
            ({"idea": 12345678901}, "Describe the idea in 10–4000 characters."),
            ({"idea": IDEA, "scope": "everything"}, "scope must be phase1 or full.")):
        result = await zer0.call("start_build", args, identity=signer.mint_identity())
        assert result.is_error is True, args
        assert text_of(result) == message
    assert _builds() == []
    # the boundary values are fine
    ok = await zer0.call("start_build", {"idea": "x" * 4000}, identity=signer.mint_identity())
    assert ok.is_error is False


async def test_start_build_runs_the_build_created_hooks(zer0, signer, monkeypatch):
    seen = []
    monkeypatch.setattr(queue, "ON_BUILD_CREATED", [seen.append])
    result = await zer0.call("start_build", {"idea": IDEA}, identity=signer.mint_identity())
    deadline = time.monotonic() + 5
    while not seen and time.monotonic() < deadline:
        time.sleep(0.02)
    assert seen == [result.structured_content["build_id"]]


async def test_mcp_build_is_a_normal_build_for_the_web_ui(zer0, signer, client, sign_in):
    """State survival: the row reads back through the web API like any other build."""
    result = await zer0.call("start_build", {"idea": IDEA}, identity=signer.mint_identity())
    viewer = sign_in("viewer")
    resp = await client.get(f"/api/builds/{result.structured_content['build_id']}",
                            headers=viewer.cookie_header)
    assert resp.status_code == 200
    body = resp.json()
    assert (body["origin"], body["notify"], body["idea"]) == ("mcp", True, IDEA)
    assert body["created_by"]["name"] == "Ana Rao"


# ---- list_builds ---------------------------------------------------------------------------------------


async def test_list_builds_newest_first_with_the_spec_fields(zer0, signer, make_build, make_user):
    ana = make_user(email="ana@smalltech.in", name="Ana")
    now = utcnow()
    old = make_build(title="Old", status="succeeded", user=ana, created_at=now - timedelta(hours=2),
                     demo_status="ready")
    new = make_build(title="New", status="running", user=ana, created_at=now - timedelta(hours=1))
    result = await zer0.call("list_builds", {}, identity=signer.mint_identity(role="viewer"))
    assert result.is_error is False
    builds = result.structured_content["builds"]
    assert [b["id"] for b in builds] == [new.id, old.id]
    assert set(builds[0]) == {"id", "kind", "title", "status", "stage", "state", "repo", "revision", "created_by",
                              "created_at", "url", "demo_url", "pr_url"}      # R4-C: + kind, state, repo, pr_url
    # Phase 5: demo URLs are on the demos origin (default local demos server), not under BASE
    assert builds[1]["demo_url"] == f"http://127.0.0.1:8002/apps/{old.id}/" and builds[0]["demo_url"] is None
    assert builds[0]["url"] == f"{BASE}/b/{new.id}"
    assert builds[0]["created_by"] == "Ana" and builds[0]["revision"] == 1
    assert builds[0]["created_at"].endswith("+00:00")
    assert _json_block(result) == {"builds": builds, "total": 2, "truncated": False}
    assert text_of(result).startswith("2 builds, newest first.")


async def test_list_builds_status_filter(zer0, signer, make_build):
    ids = {st: make_build(status=st).id for st in ("intake", "queued", "running", "waiting",
                                                    "succeeded", "failed", "cancelled")}
    token = lambda: signer.mint_identity(role="viewer")  # noqa: E731

    async def listed(status):
        r = await zer0.call("list_builds", {"status": status, "limit": 20}, identity=token())
        return {b["id"] for b in r.structured_content["builds"]}

    assert await listed("active") == {ids[s] for s in ("intake", "queued", "running", "waiting")}
    assert await listed("succeeded") == {ids["succeeded"]}
    assert await listed("failed") == {ids["failed"]}
    assert await listed("all") == set(ids.values())


async def test_list_builds_mine_and_limit(zer0, signer, make_build, make_user):
    sub = "u_mine0000000000000"
    me = await zer0.call("start_build", {"idea": IDEA}, identity=signer.mint_identity(sub=sub))
    other = make_user(email="bo@smalltech.in", name="Bo")
    for _ in range(3):
        make_build(user=other)
    mine = await zer0.call("list_builds", {"mine": True},
                           identity=signer.mint_identity(sub=sub, role="viewer"))
    assert [b["id"] for b in mine.structured_content["builds"]] == [me.structured_content["build_id"]]
    assert mine.structured_content["builds"][0]["created_by"] == "Ana Rao"
    nobody = await zer0.call("list_builds", {"mine": True}, identity=signer.mint_identity())
    assert nobody.structured_content == {"builds": [], "total": 0, "truncated": False}
    assert text_of(nobody).startswith("You haven't started any builds yet.")
    two = await zer0.call("list_builds", {"limit": 2}, identity=signer.mint_identity())
    assert len(two.structured_content["builds"]) == 2


async def test_list_builds_bad_arguments_are_plain_errors(zer0, signer):
    for args in ({"limit": 0}, {"limit": 51}, {"limit": "5"}, {"limit": True}, {"status": "done"},
                 {"mine": "yes"}):
        result = await zer0.call("list_builds", args, identity=signer.mint_identity())
        assert result.is_error is True, args
        assert "\n" not in text_of(result)
    edge = await zer0.call("list_builds", {"limit": 50, "status": "all", "mine": False},
                           identity=signer.mint_identity())
    assert edge.is_error is False


async def test_list_and_get_are_tenant_isolated(zer0, signer, make_build, make_user):
    ours = make_build(title="Ours")
    theirs = make_build(title="Theirs", tenant="acme", user=make_user(email="x@acme.test",
                                                                       tenant="acme"))
    listed = await zer0.call("list_builds", {}, identity=signer.mint_identity(role="viewer"))
    assert [b["id"] for b in listed.structured_content["builds"]] == [ours.id]
    got = await zer0.call("get_build", {"build_id": theirs.id}, identity=signer.mint_identity())
    assert got.is_error is True and text_of(got) == "No such build."


# ---- get_build -----------------------------------------------------------------------------------------


async def test_get_build_returns_the_spec_fields_only(zer0, signer, make_build):
    now = utcnow()
    b = make_build(title="Grocery list", status="failed", failure_kind="agent_blocked",
                   failure_reason="The build agent got stuck.", output_tail="SECRET-TAIL raw output",
                   brief="the brief", started_at=now - timedelta(minutes=5), finished_at=now,
                   queued_at=now - timedelta(minutes=6))
    result = await zer0.call("get_build", {"build_id": b.id},
                             identity=signer.mint_identity(role="viewer"))
    assert result.is_error is False
    data = result.structured_content
    assert set(data) == {"id", "title", "status", "stage", "needs_you", "queue_position", "timers",
                         "failure_reason", "url", "demo_url", "partial_demo_url", "kind", "next_step"}
    assert set(data["timers"]) == {"total_s", "active_s"}
    assert (data["id"], data["status"], data["failure_reason"]) == (b.id, "failed",
                                                                     "The build agent got stuck.")
    assert data["url"] == f"{BASE}/b/{b.id}" and data["needs_you"] is False
    text = text_of(result)
    assert "SECRET-TAIL" not in text and "the brief" not in text and "a shared grocery" not in text
    assert text.startswith("Grocery list is failed.")
    assert (data["kind"], data["next_step"]) == ("mvp", "none")
    assert _json_block(result) == data


async def test_get_build_needs_you_and_queue_position(zer0, signer, make_build):
    from code0.db.models import QuestionCard

    q1 = make_build(status="queued", queued_at=utcnow() - timedelta(minutes=2))
    q2 = make_build(status="queued", queued_at=utcnow() - timedelta(minutes=1))
    waiting = make_build(status="waiting", title="Needs you")
    with session_scope() as s:
        s.add(QuestionCard(build_id=waiting.id, source="build", round=1, questions=[],
                           deadline_at=utcnow() + timedelta(hours=1),
                           status="pending"))
    r = await zer0.call("get_build", {"build_id": q2.id}, identity=signer.mint_identity())
    assert r.structured_content["queue_position"] == 2
    r = await zer0.call("get_build", {"build_id": waiting.id}, identity=signer.mint_identity())
    assert r.structured_content["needs_you"] is True
    assert text_of(r).startswith("Needs you is waiting. It needs someone to answer questions in code0.")
    assert r.structured_content["next_step"] == "answer_questions"
    assert q1


async def test_get_build_unknown_or_malformed_id(zer0, signer):
    for args in ({"build_id": "b_doesnotexist"}, {"build_id": ""}, {}, {"build_id": 42},
                 {"build_id": "b_" + "x" * 200}):
        r = await zer0.call("get_build", args, identity=signer.mint_identity())
        assert r.is_error is True and text_of(r) == "No such build.", args


# ---- secrets and logs ----------------------------------------------------------------------------------


async def test_tokens_never_appear_in_logs_or_results(zer0, signer, make_build, all_logs, capsys):
    """Neither the identity token nor the MCP bearer is logged (at any level, any logger) or returned.
    ``event=auth`` lines carry sub, tenant, tool and decision."""
    make_build(title="Something")
    tokens = [signer.mint_identity(role="editor"), signer.mint_identity(role="viewer"),
              signer.mint_identity(tenant="ACME"), signer.mint_identity(aud="sales0"),
              signer.mint_unlinked()]
    results = []
    for i, token in enumerate(tokens):
        results.append(await zer0.call("list_builds", {}, identity=token))
        results.append(await zer0.call("start_build", {"idea": f"{IDEA} {i}"}, identity=token))
        results.append(await zer0.call("get_build", {"build_id": "b_nope"}, identity=token))
    secrets_ = [*tokens, MCP_TOKEN, *[t.split(".")[2] for t in tokens]]
    everything = "\n".join(
        [r.getMessage() + " " + json.dumps(r.__dict__, default=str) for r in all_logs.records]
        + [text_of(r) + json.dumps(r.structured_content) for r in results])
    out = capsys.readouterr()
    everything += out.out + out.err
    for secret in secrets_:
        assert secret not in everything
    lines = auth_lines(all_logs)
    assert len(lines) == 15
    for line in lines:
        assert {"sub", "tenant", "tool", "decision"} <= set(line.__dict__)
    assert {line.decision for line in lines} >= {"allowed", "below_editor", "invalid:bad_tenant",
                                                 "invalid:wrong_aud", "unlinked"}


async def test_mcp_start_build_on_the_owner_fallback_and_under_a_refusing_policy(zer0, signer, all_logs):
    """R2-D: a team without its own login starts on the owner login (was "No Claude login"); a policy that
    refuses shared decisions answers its sentence, the ``jti`` is consumed (a replay → "already used")."""
    from code0.claude import policy

    ok = await zer0.call("start_build", {"idea": IDEA}, identity=signer.mint_identity(tenant="acme"))
    assert ok.is_error is False and _builds()[0].tenant == "acme"

    class Quota:
        name = "quota"

        def decide(self, tenant, kind, *, session=None):
            return policy.LoginDecision(tenant, "owner", "owner", True, False, "Quota used")

        def pools(self, session, tenants):
            return {t: "owner" for t in tenants}

    policy.set_policy(Quota())
    count = len(_builds())
    token = signer.mint_identity(tenant="acme")
    refused = await zer0.call("start_build", {"idea": IDEA}, identity=token)
    assert refused.is_error is True and text_of(refused) == "Quota used"
    assert len(_builds()) == count
    assert auth_lines(all_logs)[-1].decision == "refused_claude_login_refused"
    again = await zer0.call("start_build", {"idea": IDEA}, identity=token)
    assert text_of(again) == "That request was already used once. Ask Zer0 again."


async def test_get_build_queue_position_is_per_login_pool(zer0, signer, make_build, make_user,
                                                          monkeypatch):
    from cryptography.fernet import Fernet

    from code0.config import reset_settings
    from code0.db.models import TenantSettings

    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "db")
    monkeypatch.setenv("CODE0_CREDENTIALS_KEY", Fernet.generate_key().decode())
    reset_settings()

    smalltech_first = make_build(status="queued", queued_at=utcnow() - timedelta(minutes=3))
    acme = make_build(status="queued", tenant="acme", queued_at=utcnow() - timedelta(minutes=2),
                      user=make_user(email="a@acme.example", tenant="acme"))
    r = await zer0.call("get_build", {"build_id": acme.id}, identity=signer.mint_identity(tenant="acme"))
    assert r.structured_content["queue_position"] == 2          # behind smalltech's build on the owner pool
    assert smalltech_first
    with session_scope() as s:
        s.merge(TenantSettings(tenant="acme", claude_token_set=True))
    r = await zer0.call("get_build", {"build_id": acme.id}, identity=signer.mint_identity(tenant="acme"))
    assert r.structured_content["queue_position"] == 1          # its own login → its own pool
