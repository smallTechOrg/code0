"""R4-C — ``get_status`` / ``get_build`` / ``list_builds`` over the wire (a REAL ``mcp`` SDK client), the generic
unknown-argument refusal on every tool, ``tools/list`` and the server ``instructions``."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from code0.db.engine import session_scope
from code0.db.models import RepoChange, utcnow

from .conftest import BASE, text_of

INSTRUCTIONS = ("code0 builds apps from ideas, changes a team's GitHub repositories through pull requests a person "
                "reviews, and answers questions about a repository's code. Every tool acts for the asking person "
                "in their team.")
PLAN = {"summary": "Make the home heading say Hello, code0", "approach": "Edit the template. " * 5,
        "files": [{"path": "home.html", "change": "modify", "why": "heading"}], "risks": [], "questions": [],
        "test_command": "pytest -q", "test_reason": "", "ui_change": False, "pages": []}


@pytest.fixture
def make_change(make_build):
    def _make(status="awaiting_approval", tenant="smalltech", user=None, title="acme/web: heading", **row):
        b = make_build(kind="repo_change", status=status, tenant=tenant, user=user, skip_intake=True,
                       bundle_kind="base", queued_at=utcnow(), title=title, idea="heading",
                       **({"created_at": row.pop("created_at")} if "created_at" in row else {}))
        values = dict(build_id=b.id, tenant=tenant, repo_full_name="acme/web", repo_id=7,
                      repo_url="https://github.com/acme/web", base_branch="main", base_sha="a" * 40,
                      branch=f"code0/{b.id}", request="Change the heading", next_session="plan",
                      shots_key="k" * 20, plan=dict(PLAN), plan_version=1)
        values.update(row)
        with session_scope() as s:
            s.add(RepoChange(**values))
        return b
    return _make


def viewer(signer, **kw):
    return signer.mint_identity(role="viewer", **kw)


# ---- get_status ---------------------------------------------------------------------------------------------


async def test_get_status_of_an_mvp_build_equals_get_build(zer0, signer, make_build):
    b = make_build(title="Grocery list", status="running")
    status = await zer0.call("get_status", {"id": b.id}, identity=viewer(signer))
    alias = await zer0.call("get_build", {"build_id": b.id}, identity=viewer(signer))
    assert status.is_error is False and alias.is_error is False, text_of(status)
    assert status.structured_content == alias.structured_content
    assert text_of(status) == text_of(alias)
    assert status.structured_content["kind"] == "mvp" and status.structured_content["next_step"] == "wait"
    assert text_of(status).startswith("Grocery list is running.")
    assert json.loads(text_of(status).partition("\n\n")[2]) == status.structured_content


async def test_get_status_of_a_change_awaiting_approval(zer0, signer, make_change):
    b = make_change("awaiting_approval")
    r = await zer0.call("get_status", {"id": b.id}, identity=signer.mint_identity(role="editor"))
    d = r.structured_content
    assert r.is_error is False, text_of(r)
    assert (d["kind"], d["state"], d["next_step"], d["can_approve"]) == (
        "repo_change", "awaiting_approval", "approve_plan", True)
    assert d["plan"]["version"] == 1 and d["url"] == f"{BASE}/b/{b.id}"
    assert text_of(r).startswith("acme/web: heading: plan version 1 is waiting for approval")
    same = await zer0.call("get_build", {"build_id": b.id}, identity=signer.mint_identity(role="editor"))
    assert same.structured_content == d
    v = await zer0.call("get_status", {"id": b.id}, identity=viewer(signer))
    assert v.structured_content["can_approve"] is False


async def test_get_status_asks_answer_ids_are_no_such_question_until_r4d(zer0, signer):
    r = await zer0.call("get_status", {"id": "a_abcdefghij"}, identity=viewer(signer))
    assert r.is_error is True and text_of(r) == "No such question."


async def test_get_status_unknown_malformed_ids_are_no_such_build(zer0, signer):
    for args in ({"id": "b_doesnotexist"}, {"id": ""}, {}, {"id": 42}, {"id": "x" * 200}, {"id": "zzz"}):
        r = await zer0.call("get_status", args, identity=viewer(signer))
        assert r.is_error is True and text_of(r) == "No such build.", args


async def test_get_status_needs_a_role_and_logs_the_tool(zer0, signer, make_build, all_logs):
    from .conftest import auth_lines

    b = make_build(status="running")
    r = await zer0.call("get_status", {"id": b.id}, identity=signer.mint_identity(roles=[]))
    assert r.is_error is True and "access" in text_of(r)
    ok = await zer0.call("get_status", {"id": b.id}, identity=viewer(signer))
    assert ok.is_error is False
    line = auth_lines(all_logs)[-1]
    assert (line.tool, line.decision) == ("get_status", "allowed")


# ---- list_builds ---------------------------------------------------------------------------------------------


async def test_list_builds_includes_changes_with_their_fields(zer0, signer, make_build, make_change):
    now = utcnow()
    m1 = make_build(title="App one", status="succeeded", created_at=now - timedelta(hours=4))
    c1 = make_change("succeeded", created_at=now - timedelta(hours=3), next_session="change", pr_number=5,
                     pr_draft=False, pr_url="https://github.com/acme/web/pull/5")
    m2 = make_build(title="App two", status="running", created_at=now - timedelta(hours=2))
    c2 = make_change("awaiting_approval", created_at=now - timedelta(hours=1))

    async def listed(args):
        r = await zer0.call("list_builds", args, identity=viewer(signer))
        assert r.is_error is False, text_of(r)
        return r.structured_content

    out = await listed({})
    assert [b["id"] for b in out["builds"]] == [c2.id, m2.id, c1.id, m1.id]
    assert (out["total"], out["truncated"]) == (4, False)
    row = out["builds"][0]
    assert set(row) == {"id", "kind", "title", "status", "stage", "state", "repo", "revision", "created_by",
                        "created_at", "url", "demo_url", "pr_url"}
    assert (row["kind"], row["state"], row["repo"], row["pr_url"]) == ("repo_change", "awaiting_approval",
                                                                       "acme/web", None)
    done = out["builds"][2]
    assert (done["state"], done["pr_url"]) == ("pr_open", "https://github.com/acme/web/pull/5")
    app = out["builds"][1]
    assert (app["kind"], app["state"], app["repo"], app["pr_url"]) == ("mvp", None, None, None)
    assert [b["id"] for b in (await listed({"kind": "apps"}))["builds"]] == [m2.id, m1.id]
    assert [b["id"] for b in (await listed({"kind": "changes"}))["builds"]] == [c2.id, c1.id]
    assert [b["id"] for b in (await listed({"kind": "all", "status": "active"}))["builds"]] == [c2.id, m2.id]


async def test_list_builds_default_limit_20_total_and_truncated(zer0, signer, make_build):
    for i in range(25):
        make_build(title=f"b{i}", status="succeeded", created_at=utcnow() - timedelta(minutes=i))
    out = (await zer0.call("list_builds", {}, identity=viewer(signer))).structured_content
    assert (len(out["builds"]), out["total"], out["truncated"]) == (20, 25, True)
    big = (await zer0.call("list_builds", {"limit": 50}, identity=viewer(signer))).structured_content
    assert (len(big["builds"]), big["total"], big["truncated"]) == (25, 25, False)
    five = await zer0.call("list_builds", {"limit": 5}, identity=viewer(signer))
    assert len(five.structured_content["builds"]) == 5 and "5 of 25" in text_of(five)


async def test_list_builds_limit_bounds_and_bad_arguments(zer0, signer):
    for args in ({"limit": 51}, {"limit": 0}, {"limit": "5"}, {"limit": True}):
        r = await zer0.call("list_builds", args, identity=viewer(signer))
        assert r.is_error is True and text_of(r) == "limit must be a whole number from 1 to 50.", args
    for args in ({"kind": "everything"}, {"kind": 1}, {"status": "done"}, {"mine": "yes"}):
        r = await zer0.call("list_builds", args, identity=viewer(signer))
        assert r.is_error is True and "\n" not in text_of(r), args
    assert (await zer0.call("list_builds", {"limit": 50, "kind": "all"}, identity=viewer(signer))).is_error is False


async def test_list_builds_mine_covers_changes_and_an_empty_list(zer0, signer, make_build, make_change, make_user):
    sub = "u_mine0000000000000"
    nobody = await zer0.call("list_builds", {"mine": True}, identity=viewer(signer, sub=sub))
    assert nobody.structured_content == {"builds": [], "total": 0, "truncated": False}
    assert text_of(nobody).startswith("You haven't started any builds yet.")
    with session_scope() as s:
        from code0.zer0 import tools
        from code0.zer0.identity import Zer0Identity

        from code0.db.models import Role

        uid = tools.upsert_person(s, Zer0Identity(sub=sub, tenant="smalltech", email="m@smalltech.in", name="Me",
                                                  role=Role.editor, linked=True, slack_user_id=None, jti="j"))
        user = s.get(__import__("code0.db.models", fromlist=["User"]).User, uid)
        s.expunge(user)
    mine = make_change("queued", user=user)
    make_change("queued", user=make_user(email="other@smalltech.in", name="Other"))
    got = await zer0.call("list_builds", {"mine": True}, identity=viewer(signer, sub=sub))
    assert [b["id"] for b in got.structured_content["builds"]] == [mine.id]
    assert got.structured_content["builds"][0]["created_by"] == "Me"


# ---- unknown arguments ---------------------------------------------------------------------------------------

EVERY_TOOL = [
    ("list_builds", {"status": "all", "foo": 1}, "editor"),
    ("get_status", {"id": "b_x", "foo": 1}, "viewer"),
    ("get_build", {"build_id": "b_x", "foo": 1}, "viewer"),
    ("start_build", {"idea": "a shared grocery list for a flat", "foo": 1}, "editor"),
    ("start_repo_change", {"repo": "acme-org/greeter", "request": "Change the heading to Hello", "foo": 1}, "editor"),
    ("approve_repo_change", {"change_id": "b_x", "plan_version": 1, "foo": 1}, "editor"),
    ("publish_repo_change", {"change_id": "b_x", "foo": 1}, "editor"),
    ("ask_code", {"repo": "acme-org/greeter", "question": "What does it do?", "foo": 1}, "viewer"),
]


@pytest.mark.parametrize("tool,args,role", EVERY_TOOL, ids=[t[0] for t in EVERY_TOOL])
async def test_every_tool_refuses_an_undeclared_argument_by_name(zer0, signer, make_build, tool, args, role):
    r = await zer0.call(tool, args, identity=signer.mint_identity(role=role))
    assert r.is_error is True and text_of(r) == "Unknown argument: foo.", (tool, text_of(r))
    assert r.structured_content is None
    # nothing was created
    from sqlalchemy import func, select

    from code0.db.models import Build

    with session_scope() as s:
        assert s.execute(select(func.count()).select_from(Build)).scalar_one() == 0


async def test_unknown_argument_comes_after_identity_and_role_and_names_the_first(zer0, signer):
    r = await zer0.call("start_build", {"idea": "x", "foo": 1}, identity=signer.mint_identity(role="viewer"))
    assert text_of(r) == "You need editor access to code0 to start builds. Ask a Zer0 admin."
    r = await zer0.call("list_builds", {"zed": 1, "foo": 2}, identity=viewer(signer))
    assert text_of(r) == "Unknown argument: zed."
    r = await zer0.call("list_builds", {"limit": 99, "foo": 2}, identity=viewer(signer))
    assert text_of(r) == "Unknown argument: foo."          # before the tool's own checks
    for name in ("ctx", "extra", "self"):
        r = await zer0.call("list_builds", {name: 1}, identity=viewer(signer))
        assert text_of(r) == f"Unknown argument: {name}.", name


# ---- cross tenant ----------------------------------------------------------------------------------------------


async def test_another_tenants_build_or_change_is_no_such_build_and_not_listed(zer0, signer, make_build,
                                                                              make_change, make_user):
    other = make_user(email="x@acme.example", name="X", tenant="acme")
    theirs_app = make_build(title="Theirs", tenant="acme", user=other)
    theirs_change = make_change("awaiting_approval", tenant="acme", user=other)
    ours = make_change("queued")
    unknown = await zer0.call("get_status", {"id": "b_zzzzzzzzzz"}, identity=viewer(signer, tenant="smalltech"))
    for tool, key in (("get_status", "id"), ("get_build", "build_id")):
        for b in (theirs_app, theirs_change):
            r = await zer0.call(tool, {key: b.id}, identity=viewer(signer, tenant="smalltech"))
            assert r.is_error is True and text_of(r) == text_of(unknown) == "No such build."
            assert r.structured_content == unknown.structured_content
    listed = await zer0.call("list_builds", {}, identity=viewer(signer, tenant="smalltech"))
    assert [b["id"] for b in listed.structured_content["builds"]] == [ours.id]
    assert listed.structured_content["total"] == 1
    assert "Theirs" not in text_of(listed)


# ---- tools/list, instructions -------------------------------------------------------------------------------------


async def test_tools_list_read_hints_schemas_and_instructions(zer0):
    tools = {t.name: t for t in await zer0.list_tools()}
    assert set(tools) == {"list_builds", "get_status", "get_build", "start_build", "start_repo_change",
                          "approve_repo_change", "publish_repo_change", "ask_code"}
    for name in ("get_status", "get_build", "list_builds"):
        assert tools[name].annotations.read_only_hint is True, name
    assert tools["get_status"].input_schema["required"] == ["id"]
    assert tools["get_status"].input_schema["properties"]["id"]["maxLength"] == 64
    props = tools["list_builds"].input_schema["properties"]
    assert (props["limit"]["maximum"], props["limit"]["default"]) == (50, 20)
    assert props["kind"]["enum"] == ["all", "apps", "changes"] and props["kind"]["default"] == "all"
    for t in tools.values():
        assert t.input_schema["additionalProperties"] is False, t.name
    assert tools["get_build"].description.startswith("Same as get_status")
    assert "repo changes" in tools["list_builds"].description
    async with zer0.session(None) as client:
        assert client.instructions == INSTRUCTIONS
