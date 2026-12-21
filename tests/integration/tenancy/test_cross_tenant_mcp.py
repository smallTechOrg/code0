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
