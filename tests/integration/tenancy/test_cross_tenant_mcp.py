"""R2-C — the three MCP tools across tenants (a REAL ``mcp`` SDK client, identities from the fake
Zer0 signer): every tool runs in the identity's tenant; an ``acme`` identity sees only acme builds."""

from __future__ import annotations

from sqlalchemy import select

from code0.db.engine import session_scope
from code0.db.models import Build, User

from .conftest import auth_lines, text_of

IDEA = "a shared grocery list for a flat"
NO_SUCH = "No such build."


def _ids(result) -> set[str]:
    return {b["id"] for b in result.structured_content["builds"]}


def identity(signer, who, role: str = "viewer", **kw):
    return signer.mint_identity(sub=who.sub, role=role, tenant=who.tenant, email=who.email,
                                name=who.name, **kw)


async def test_list_builds_is_the_identitys_tenant_only(zer0, signer, world):
    A, B = world.A, world.B
    a_ids, b_ids = {b.id for b in A.builds}, {b.id for b in B.builds}
    # an acme identity (the acme-identity case): only acme builds, every filter
    for args in ({}, {"status": "all"}, {"status": "all", "limit": 20}, {"status": "active"},
                 {"status": "succeeded"}, {"status": "failed"}, {"mine": True}):
        result = await zer0.call("list_builds", args, identity=identity(signer, B.editor))
        assert result.is_error is False, text_of(result)
        got = _ids(result)
        assert got and got <= b_ids and not got & a_ids, args
        assert "Smalltech" not in text_of(result), args
    everything = await zer0.call("list_builds", {"status": "all"}, identity=identity(signer, B.viewer))
    assert _ids(everything) == b_ids
    # …and smalltech's identity sees only smalltech's
    mine = await zer0.call("list_builds", {"status": "all"}, identity=identity(signer, A.viewer))
    assert _ids(mine) == a_ids
    # a claim-less acme person whose ``sub`` equals an A user's ``sub``: still no A builds
    for args in ({"status": "all"}, {"mine": True}):
        result = await zer0.call("list_builds", args, identity=signer.mint_identity(
            sub=A.editor.sub, tenant="acme", role="editor"))
        assert result.is_error is False
        assert not _ids(result) & a_ids
        if args.get("mine"):
            assert _ids(result) == set()                   # (acme, that sub) has no builds


async def test_get_build_of_another_tenant_is_no_such_build(zer0, signer, world):
    A, B = world.A, world.B
    token = lambda who: identity(signer, who)   # noqa: E731
    unknown = await zer0.call("get_build", {"build_id": "b_zzzzzzzzzz"}, identity=token(B.viewer))
    assert unknown.is_error is True and text_of(unknown) == NO_SUCH
    for build in A.builds:
        result = await zer0.call("get_build", {"build_id": build.id}, identity=token(B.viewer))
        assert result.is_error is True and text_of(result) == NO_SUCH     # same text as an unknown id
        assert result.structured_content == unknown.structured_content
        assert A.succeeded.title not in text_of(result)
    own = await zer0.call("get_build", {"build_id": B.succeeded.id}, identity=token(B.viewer))
    assert own.is_error is False and own.structured_content["id"] == B.succeeded.id
    theirs = await zer0.call("get_build", {"build_id": A.succeeded.id}, identity=token(A.viewer))
    assert theirs.is_error is False and theirs.structured_content["id"] == A.succeeded.id


def _make_change(make_build, tenant: str, user_id) -> object:
    """A repo change of ``tenant`` (R4-C: ``list_builds`` / ``get_status`` / ``get_build`` now cover changes)."""
    from types import SimpleNamespace

    from code0.db.models import RepoChange, utcnow

    change = make_build(idea="heading", tenant=tenant, kind="repo_change", status="awaiting_approval",
                        skip_intake=True, bundle_kind="base", queued_at=utcnow(), title=f"{tenant} change",
                        user=SimpleNamespace(id=user_id))
    with session_scope() as s:
        s.add(RepoChange(build_id=change.id, tenant=tenant, repo_full_name="o/r", repo_id=1, repo_url="u",
                         base_branch="main", base_sha="a" * 40, branch=f"code0/{change.id}", request="x" * 12,
                         next_session="plan", shots_key="k", plan_version=1,
                         plan={"summary": "Make the heading blue", "approach": "x" * 30,
                               "files": [{"path": "a.html", "change": "modify", "why": "y"}]}))
    return change


async def test_get_status_of_another_tenants_build_or_change_is_no_such_build(zer0, signer, world, make_build):
    A, B = world.A, world.B
    a_change = _make_change(make_build, A.name, A.editor.user_id)
    b_change = _make_change(make_build, B.name, B.editor.user_id)
    token = lambda who: identity(signer, who)   # noqa: E731
    unknown = await zer0.call("get_status", {"id": "b_zzzzzzzzzz"}, identity=token(B.viewer))
    assert unknown.is_error is True and text_of(unknown) == NO_SUCH
    for tool, key in (("get_status", "id"), ("get_build", "build_id")):
        for victim in [*A.builds, a_change]:
            r = await zer0.call(tool, {key: victim.id}, identity=token(B.viewer))
            assert r.is_error is True and text_of(r) == NO_SUCH, (tool, victim.id)
            assert r.structured_content == unknown.structured_content
            assert "smalltech" not in text_of(r).lower() and A.succeeded.title not in text_of(r)
        own = await zer0.call(tool, {key: b_change.id}, identity=token(B.viewer))
        assert own.is_error is False and own.structured_content["kind"] == "repo_change"
        assert own.structured_content["id"] == b_change.id
    # the list: each tenant sees its own change and never the other's
    for kind in ("all", "changes"):
        got_b = _ids(await zer0.call("list_builds", {"kind": kind, "limit": 50}, identity=token(B.viewer)))
        got_a = _ids(await zer0.call("list_builds", {"kind": kind, "limit": 50}, identity=token(A.viewer)))
        assert b_change.id in got_b and a_change.id not in got_b
        assert a_change.id in got_a and b_change.id not in got_a


async def test_start_build_runs_in_the_identitys_tenant(zer0, signer, world, all_logs):
    sub = "u_acme_newcomer0000000"
    with session_scope() as s:
        before = set(s.execute(select(Build.id)).scalars())
    result = await zer0.call("start_build", {"idea": IDEA}, identity=signer.mint_identity(
        sub=sub, tenant="acme", role="editor", name="New Comer", email="new@acme.example"))
    assert result.is_error is False, text_of(result)
    new_id = result.structured_content["build_id"]
    with session_scope() as s:
        build = s.get(Build, new_id)
        assert build.id not in before and build.tenant == "acme"
        creator = s.get(User, build.created_by)
        assert (creator.tenant, creator.sub) == ("acme", sub)
        assert set(s.execute(select(Build.id)).scalars()) - before == {new_id}
    # it is acme's, not smalltech's
    a_list = await zer0.call("list_builds", {"status": "all"}, identity=identity(signer, world.A.viewer))
    assert new_id not in _ids(a_list)
    b_list = await zer0.call("list_builds", {"status": "all"}, identity=identity(signer, world.B.viewer))
    assert new_id in _ids(b_list)
    lines = [r for r in auth_lines(all_logs) if r.tool == "start_build"]
    assert lines and all(r.tenant == "acme" for r in lines)
    assert all(r.tenant in ("acme", "smalltech") for r in auth_lines(all_logs))
    assert {r.sub for r in auth_lines(all_logs) if r.tenant == "acme"} >= {sub}


# ---- Round 2 R4 (R4-B): the repo-change tools ----------------------------------------------------------------

REQUEST = "Change the home page heading to Hello, code0"
NO_SUCH_CHANGE = "No such change."


def _change_row(change_id: str) -> dict:
    from code0.db.models import RepoChange

    with session_scope() as s:
        b, rc = s.get(Build, change_id), s.get(RepoChange, change_id)
        return {"build": {c.key: getattr(b, c.key) for c in Build.__mapper__.column_attrs},
                "change": {c.key: getattr(rc, c.key) for c in RepoChange.__mapper__.column_attrs}}


async def test_start_repo_change_runs_in_the_identitys_tenant_and_repo_scope(zer0, mcp_github_world, all_logs):
    w = mcp_github_world
    sub = "u_acme_changer_000001"
    acme = w.signer.mint_identity(sub=sub, tenant="acme", role="editor")
    result = await zer0.call("start_repo_change", {"repo": "acme-org/greeter", "request": REQUEST}, identity=acme)
    assert result.is_error is False, text_of(result)
    with session_scope() as s:
        build = s.get(Build, result.structured_content["change_id"])
        creator = s.get(User, build.created_by)
        assert build.tenant == "acme" and (creator.tenant, creator.sub) == ("acme", sub)
    # another team's repo, by full name or by a bare name: refused like an unknown repo, nothing cloned
    others = []
    for repo in ("smallTechOrg/app", "acme-org/nothing-here"):
        r = await zer0.call("start_repo_change", {"repo": repo, "request": REQUEST},
                            identity=w.signer.mint_identity(sub=sub, tenant="acme", role="editor"))
        assert (r.is_error, text_of(r)) == (True, "Repo not found in your team's GitHub.")
        others.append(r.model_dump_json())
    assert len(set(others)) == 1
    assert not any("git-upload-pack" in req[1] and "smallTechOrg" in req[1] for req in w.github.requests)
    with session_scope() as s:
        assert [b.tenant for b in s.execute(select(Build)).scalars()] == ["acme"]
    lines = [r for r in auth_lines(all_logs) if r.tool == "start_repo_change"]
    assert lines and all(r.tenant == "acme" for r in lines)


async def _acme_change(zer0, w) -> str:
    started = await zer0.call("start_repo_change", {"repo": "acme-org/greeter", "request": REQUEST},
                              identity=w.signer.mint_identity(sub="u_acme_owner_0000001", tenant="acme",
                                                              role="editor"))
    assert started.is_error is False, text_of(started)
    return started.structured_content["change_id"]


async def test_approve_repo_change_of_another_tenant_is_no_such_change(zer0, mcp_github_world):
    w = mcp_github_world
    cid = await _acme_change(zer0, w)
    before = _change_row(cid)
    smalltech = lambda sub: w.signer.mint_identity(sub=sub, tenant="smalltech", role="editor")   # noqa: E731
    foreign = await zer0.call("approve_repo_change", {"change_id": cid, "plan_version": 1},
                              identity=smalltech("u_st_editor_0000001"))
    unknown = await zer0.call("approve_repo_change", {"change_id": "b_zzzzzzzzzz", "plan_version": 1},
                              identity=smalltech("u_st_editor_0000002"))
    assert (foreign.is_error, text_of(foreign)) == (True, NO_SUCH_CHANGE)
    assert foreign.model_dump_json() == unknown.model_dump_json()           # byte-identical to an unknown id
    assert _change_row(cid) == before
    assert not any(r["scope"] == "github:code.write" for r in w.exchange.requests)


async def test_publish_repo_change_of_another_tenant_is_no_such_change(zer0, mcp_github_world):
    w = mcp_github_world
    cid = await _acme_change(zer0, w)
    before = _change_row(cid)
    smalltech = lambda sub: w.signer.mint_identity(sub=sub, tenant="smalltech", role="editor")   # noqa: E731
    foreign = await zer0.call("publish_repo_change", {"change_id": cid}, identity=smalltech("u_st_editor_0000003"))
    unknown = await zer0.call("publish_repo_change", {"change_id": "b_zzzzzzzzzz"},
                              identity=smalltech("u_st_editor_0000004"))
    assert (foreign.is_error, text_of(foreign)) == (True, NO_SUCH_CHANGE)
    assert foreign.model_dump_json() == unknown.model_dump_json()
    assert _change_row(cid) == before and w.github.pushes == []


# ---- Round 2 R4 (R4-D): code questions ------------------------------------------------------------------------

NO_SUCH_QUESTION = "No such question."


class _NoWorker:
    """A runner that starts nothing: the question stays ``queued``."""

    def __init__(self):
        self.started: list[str] = []

    def start(self, ask_id, env, *, command="run"):
        self.started.append(ask_id)
        return f"local:{4000 + len(self.started)}"

    def stop(self, ref):
        pass


async def test_ask_code_runs_in_the_identitys_tenant_and_a_question_is_its_askers_only(
        zer0, mcp_github_world, monkeypatch):
    from code0.asks import service
    from code0.db.models import CodeAsk

    w = mcp_github_world
    service.set_runner(_NoWorker())
    monkeypatch.setattr(service, "ASK_WAIT_S", 0.3)
    monkeypatch.setattr(service, "POLL_S", 0.1)
    try:
        sub = "u_acme_asker_0000001"
        acme = w.signer.mint_identity(sub=sub, tenant="acme", role="viewer")
        r = await zer0.call("ask_code", {"repo": "acme-org/greeter", "question": "What does it do?"}, identity=acme)
        assert r.is_error is False, text_of(r)
        ask_id = r.structured_content["ask_id"]
        assert r.structured_content["status"] == "queued"
        with session_scope() as s:
            ask = s.get(CodeAsk, ask_id)
            asker = s.get(User, ask.user_id)
            assert ask.tenant == "acme" and (asker.tenant, asker.sub) == ("acme", sub)
        # another team's repo (by full name): refused like an unknown repo, nothing cloned
        others = []
        for repo in ("smallTechOrg/app", "acme-org/nothing-here"):
            res = await zer0.call("ask_code", {"repo": repo, "question": "What does it do?"},
                                  identity=w.signer.mint_identity(sub=sub, tenant="acme", role="viewer"))
            assert (res.is_error, text_of(res)) == (True, "Repo not found in your team's GitHub.")
            others.append(res.model_dump_json())
        assert len(set(others)) == 1
        assert not any("git-upload-pack" in req[1] and "smallTechOrg" in req[1] for req in w.github.requests)
        # the question: other team, another person of the same team, an unknown id — all the same sentence
        results = []
        for who in (w.signer.mint_identity(sub="u_st_viewer_0000001", tenant="smalltech", role="viewer"),
                    w.signer.mint_identity(sub="u_st_admin_00000001", tenant="smalltech", role="admin"),
                    w.signer.mint_identity(sub="u_acme_other_000001", tenant="acme", role="viewer")):
            res = await zer0.call("get_status", {"id": ask_id}, identity=who)
            assert (res.is_error, text_of(res)) == (True, NO_SUCH_QUESTION)
            results.append(res.model_dump_json())
        unknown = await zer0.call("get_status", {"id": "a_zzzzzzzzzz"},
                                  identity=w.signer.mint_identity(sub="u_st_viewer_0000002", tenant="smalltech",
                                                                  role="viewer"))
        assert len(set(results + [unknown.model_dump_json()])) == 1
        mine = await zer0.call("get_status", {"id": ask_id},
                               identity=w.signer.mint_identity(sub=sub, tenant="acme", role="viewer"))
        assert mine.is_error is False and mine.structured_content["id"] == ask_id
    finally:
        service.set_runner(None)
        with service._process_lock:
            service._mine.clear()


def _two_asks(make_user):
    from code0.builds import worker_ops
    from code0.db.models import CodeAsk, new_ask_id, utcnow
    from code0.tokens import hash_token

    out = []
    for tenant in ("smalltech", "acme"):
        user = make_user(email=f"asker@{tenant}.example", tenant=tenant)
        claim, token, ask_id = f"claim-{tenant}-" + "c" * 20, f"token-{tenant}-" + "t" * 20, new_ask_id()
        with session_scope() as s:
            s.add(CodeAsk(id=ask_id, tenant=tenant, user_id=user.id, repo_full_name="o/r", repo_id=1,
                          repo_url="https://github.com/o/r", base_branch="main", base_sha="b" * 40, question="why?",
                          status="queued", claude_pool="owner", files=[], claim_hash=worker_ops.hash_claim(claim),
                          claim_expires_at=utcnow().replace(year=2099), token_hash=hash_token(token)))
        out.append((ask_id, claim, token))
    return out


async def test_ask_claim_code_of_another_ask_is_403(client, make_user):
    (a_id, a_claim, a_token), (b_id, b_claim, b_token) = _two_asks(make_user)
    for code in (b_claim, b_token):
        r = await client.post(f"/internal/asks/{a_id}/claim", json={"execution": "local:4242"},
                              headers={"Authorization": f"Bearer {code}"})
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    with session_scope() as s:
        from code0.db.models import CodeAsk

        assert s.get(CodeAsk, a_id).status == "queued"
    ok = await client.post(f"/internal/asks/{a_id}/claim", json={"execution": "local:4242"},
                           headers={"Authorization": f"Bearer {a_claim}"})
    assert ok.status_code == 200, ok.text


async def test_ask_answer_refuses_another_asks_token(client, make_user):
    from code0.db.models import CodeAsk

    (a_id, a_claim, a_token), (b_id, b_claim, b_token) = _two_asks(make_user)
    with session_scope() as s:
        for ask_id in (a_id, b_id):
            s.get(CodeAsk, ask_id).status = "running"
    r = await client.post(f"/internal/asks/{a_id}/answer", json={"answer": "an answer to it", "files": []},
                          headers={"Authorization": f"Bearer {b_token}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"
    r = await client.post(f"/internal/asks/{a_id}/answer", json={"answer": "an answer to it", "files": []},
                          headers={"Authorization": f"Bearer {a_claim}"})
    assert r.status_code == 401
    with session_scope() as s:
        a = s.get(CodeAsk, a_id)
        assert (a.status, a.answer) == ("running", None)
    ok = await client.post(f"/internal/asks/{a_id}/answer", json={"answer": "an answer to it", "files": []},
                           headers={"Authorization": f"Bearer {a_token}"})
    assert ok.status_code == 200
