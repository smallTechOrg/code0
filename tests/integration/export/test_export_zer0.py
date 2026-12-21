"""R3-D — export through a token borrowed from Zer0 into the team's own org (spec/architecture.md →
"Export into the team's org (R3-D)"). Real app over ASGI, real Postgres, real git push against
``fake_github.py``, the fake Zer0 exchange for the borrow. Nothing touches the network."""

from __future__ import annotations

import base64
import logging
from datetime import timedelta

from sqlalchemy import select, text

from code0.db.engine import session_scope
from code0.db.models import Build, Export, User, utcnow
from code0.export import service
from code0.github import access, delegations

from .test_export_api import _export, _rows, _root_tail

CONNECTED = {"smalltech": "smallTechOrg", "acme": "acme-org"}


def _borrows(ex, tenant=None):
    return [r["scope"] for r in ex.requests
            if r["kind"] == "github" and r["decision"] == "ok" and (tenant is None or r["tenant"] == tenant)]


async def test_acme_editor_exports_into_acme_org_with_the_right_borrows(
        client, zer0_tenant, lineage, zer0_on, fake_github, wait_export):
    zer0_on.connected.update(CONNECTED)
    editor = zer0_tenant("editor", "acme")
    r1 = lineage.root(tenant="acme")
    resp = await _export(client, editor, r1.build.id)
    assert resp.status_code == 202, resp.text
    # the request borrowed github:code.write for the session user, nothing else yet
    assert _borrows(zer0_on) == ["github:code.write"]
    done = await wait_export(r1.build.id, resp.json()["export"]["id"], editor)
    name = f"acme-org/item-list-{_root_tail(r1.build.id)}"
    assert done["status"] == "done" and done["repo_full_name"] == name, done
    # the job borrowed github:repo.create to create; the push reused the cached github:code.write token
    assert _borrows(zer0_on) == ["github:code.write", "github:repo.create"]
    assert fake_github.ref(name, "refs/heads/main") == r1.head
    assert fake_github.ref(name, "refs/tags/code0-rev-1") == r1.head
    assert fake_github.created == [{"org": "acme-org", "name": name.split("/")[1], "private": True,
                                    "description": "Item list — built by code0"}]
    assert [p[0] for p in fake_github.pushes] and {p[4] for p in fake_github.pushes} == {"acme-org"}
    assert all(r["tenant"] == "acme" for r in zer0_on.requests if r["kind"] == "github")

    # revision 2: a fast-forward of the same repo, no repo creation, only github:code.write borrowed
    r2 = lineage.revise(r1, tenant="acme")
    access.reset_caches()
    before = len(zer0_on.requests)
    resp = await _export(client, editor, r2.build.id)
    assert resp.status_code == 202, resp.text
    done2 = await wait_export(r2.build.id, resp.json()["export"]["id"], editor)
    assert done2["status"] == "done" and done2["repo_full_name"] == name
    assert [r["scope"] for r in zer0_on.requests[before:] if r["kind"] == "github"] == ["github:code.write"]
    assert len(fake_github.created) == 1
    assert fake_github.ref(name, "refs/heads/main") == r2.head
    assert fake_github.ref(name, "refs/tags/code0-rev-2") == r2.head


async def test_each_teams_token_only_reaches_its_own_org(
        client, zer0_tenant, lineage, zer0_on, fake_github, wait_export):
    zer0_on.connected.update(CONNECTED)
    small = zer0_tenant("editor", "smalltech")
    acme = zer0_tenant("editor", "acme")
    b_small = lineage.root(title="Small app")
    b_acme = lineage.root(title="Acme app", tenant="acme")
    for who, b in ((small, b_small), (acme, b_acme)):
        resp = await _export(client, who, b.build.id)
        assert resp.status_code == 202, resp.text
        assert (await wait_export(b.build.id, resp.json()["export"]["id"], who))["status"] == "done"
    assert fake_github.ref(f"smallTechOrg/small-app-{_root_tail(b_small.build.id)}", "refs/heads/main") == b_small.head
    assert fake_github.ref(f"acme-org/acme-app-{_root_tail(b_acme.build.id)}", "refs/heads/main") == b_acme.head
    assert sorted(c["org"] for c in fake_github.created) == ["acme-org", "smallTechOrg"]
    # push log: every push of a repo carries a token of that repo's own org (and only those two orgs)
    by_org = {(p[0].split("/")[0], p[4]) for p in fake_github.pushes}
    assert by_org == {("smallTechOrg", "smallTechOrg"), ("acme-org", "acme-org")}
    # REST log: nothing was refused (a cross-org token would have been a 404 on the other org)
    assert all(ok for (_m, _path, ok) in fake_github.requests)
    # the fake exchange issued each tenant's tokens for that tenant only
    assert {t for t in (r["tenant"] for r in zer0_on.requests if r["kind"] == "github")} == {"smalltech", "acme"}


async def test_team_without_a_connection_is_409_not_connected_and_no_row(
        client, zer0_tenant, lineage, zer0_on, fake_github):
    zer0_on.connected.update(CONNECTED)
    beta = zer0_tenant("editor", "beta")
    r1 = lineage.root(tenant="beta")
    resp = await _export(client, beta, r1.build.id)
    assert resp.status_code == 409, resp.text
    err = resp.json()["error"]
    assert err["code"] == "conflict" and err["message"] == "Connect GitHub for your team in Zer0 first."
    assert err["detail"]["reason"] == "github_not_connected" and "GitHub is not connected for beta" in err["detail"]["zer0"]
    assert _rows() == [] and fake_github.created == []


async def test_user_without_a_delegation_is_409_no_delegation(client, zer0_tenant, lineage, zer0_on):
    zer0_on.connected.update(CONNECTED)
    who = zer0_tenant("editor", "acme", delegate=False)
    r1 = lineage.root(tenant="acme")
    resp = await _export(client, who, r1.build.id)
    assert resp.status_code == 409, resp.text
    err = resp.json()["error"]
    assert err["message"] == "Sign out and sign in again so code0 can use GitHub for you."
    assert err["detail"] == {"reason": "github_no_delegation"}
    assert _rows() == [] and zer0_on.requests == []


async def test_zer0_down_is_503_and_no_row(client, zer0_tenant, lineage, zer0_on):
    zer0_on.connected.update(CONNECTED)
    who = zer0_tenant("editor", "acme")
    r1 = lineage.root(tenant="acme")
    zer0_on.fail_next(1, "temporarily_unavailable", 503)
    resp = await _export(client, who, r1.build.id)
    assert resp.status_code == 503, resp.text
    err = resp.json()["error"]
    assert err["code"] == "unavailable" and err["detail"]["reason"] == "github_unavailable"
    assert err["message"] == "GitHub or Zer0 is unavailable right now. Try again in a minute."
    assert _rows() == []
    # and the next try works (nothing was cached from the failure)
    resp = await _export(client, who, r1.build.id)
    assert resp.status_code == 202, resp.text


async def test_scope_not_allowed_is_409_scope(client, zer0_tenant, lineage, zer0_on):
    zer0_on.connected.update(CONNECTED)
    zer0_on.link_scopes["acme"] = {"github:read"}
    who = zer0_tenant("editor", "acme")
    r1 = lineage.root(tenant="acme")
    resp = await _export(client, who, r1.build.id)
    assert resp.status_code == 409
    assert resp.json()["error"]["detail"]["reason"] == "github_scope"
    assert _rows() == []


async def test_connection_on_a_personal_account_fails_the_export_plainly(
        client, zer0_tenant, lineage, zer0_on, fake_github, wait_export, monkeypatch):
    zer0_on.connected["solo"] = "solo-user"
    real_grant = fake_github.grant

    def grant_without_org(token, org, permissions=None):      # a user account is not an organisation
        with fake_github._lock:
            fake_github.tokens[token] = {"org": org, "permissions": None if permissions is None else dict(permissions)}

    monkeypatch.setattr(fake_github, "grant", grant_without_org)
    who = zer0_tenant("editor", "solo")
    r1 = lineage.root(tenant="solo")
    resp = await _export(client, who, r1.build.id)
    assert resp.status_code == 202, resp.text
    done = await wait_export(r1.build.id, resp.json()["export"]["id"], who)
    assert done["status"] == "failed"
    assert done["error"] == "code0 can only create repos in a GitHub organisation."
    assert fake_github.repos == {}
    monkeypatch.setattr(fake_github, "grant", real_grant)


async def test_delegation_gone_before_the_job_runs_fails_the_row_plainly(
        zer0_tenant, lineage, zer0_on, fake_github):
    zer0_on.connected.update(CONNECTED)
    who = zer0_tenant("editor", "acme")
    r1 = lineage.root(tenant="acme")
    with session_scope() as s:
        eid = service.start_export(s, s.get(Build, r1.build.id), who.user_id).id
    with session_scope() as s:
        s.execute(text("DELETE FROM zer0_delegations"))
    access.reset_caches()
    assert service.run_export(eid) == "failed"
    with session_scope() as s:
        row = s.get(Export, eid)
        assert row.error == "Sign out and sign in again so code0 can use GitHub for you."
    assert fake_github.created == []


async def test_job_borrows_for_the_person_who_pressed_export(
        client, zer0_tenant, lineage, zer0_on, wait_export):
    """The token is borrowed for ``exports.created_by``: an editor whose role was dropped to viewer in
    Zer0 between the click and the job makes the job fail with Zer0's scope sentence."""
    zer0_on.connected.update(CONNECTED)
    who = zer0_tenant("editor", "acme")
    r1 = lineage.root(tenant="acme")
    with session_scope() as s:
        eid = service.start_export(s, s.get(Build, r1.build.id), who.user_id).id
        sub = s.get(User, who.user_id).sub
    access.reset_caches()
    zer0_on.roles[("acme", sub)] = "viewer"
    assert service.run_export(eid) == "failed"
    with session_scope() as s:
        assert s.get(Export, eid).error == "Your team's Zer0 admin needs to allow this for code0 on GitHub."


async def test_no_borrowed_token_in_argv_logs_db_or_responses(
        client, zer0_tenant, lineage, zer0_on, fake_github, git_calls, wait_export, caplog):
    caplog.set_level(logging.DEBUG)
    zer0_on.connected.update(CONNECTED)
    editor = zer0_tenant("editor", "acme")
    r1 = lineage.root(tenant="acme")
    resp = await _export(client, editor, r1.build.id)
    body = resp.text
    done = await wait_export(r1.build.id, resp.json()["export"]["id"], editor)
    assert done["status"] == "done"
    detail = await client.get(f"/api/builds/{r1.build.id}", headers=editor.h)
    tokens = [t for t in fake_github.tokens if t.startswith("ghs_")]
    assert tokens, "the fake exchange issued no token"
    forms = tokens + [base64.b64encode(f"x-access-token:{t}".encode()).decode() for t in tokens]
    pushes = [c for c in git_calls if c.argv[:2] == ["git", "push"]]
    assert pushes
    for c in git_calls:
        assert not any(f in a for f in forms for a in c.argv)
    # the token travels only in the git env's GIT_CONFIG_* extraheader
    assert any(any(f in v for f in forms) for v in pushes[0].env.values())
    assert all(k.startswith("GIT_CONFIG_") for k, v in pushes[0].env.items() if any(f in v for f in forms))
    logs = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
    with session_scope() as s:
        dump = "".join(s.execute(text(f"SELECT coalesce(json_agg(t)::text, '') FROM {tbl} t")).scalar()
                       for tbl in ("exports", "builds", "events", "zer0_delegations"))
    for blob in (body, done.__repr__(), detail.text, logs, dump):
        assert not any(f in blob for f in forms)
        assert "ghs_" not in blob


async def test_github_available_follows_the_delegation_without_a_request(
        client, zer0_tenant, lineage, zer0_on):
    zer0_on.connected.update(CONNECTED)
    r1 = lineage.root(tenant="acme")
    with_deleg = zer0_tenant("editor", "acme")
    without = zer0_tenant("viewer", "acme", delegate=False)
    before = len(zer0_on.requests)
    d1 = (await client.get(f"/api/builds/{r1.build.id}", headers=with_deleg.h)).json()
    d2 = (await client.get(f"/api/builds/{r1.build.id}", headers=without.h)).json()
    assert d1["github_available"] is True and d2["github_available"] is False
    assert len(zer0_on.requests) == before            # no exchange request made by the GET


async def test_github_available_false_for_an_expired_delegation(client, zer0_tenant, lineage, zer0_on):
    zer0_on.connected.update(CONNECTED)
    r1 = lineage.root(tenant="acme")
    who = zer0_tenant("editor", "acme")
    with session_scope() as s:
        s.execute(text("UPDATE zer0_delegations SET expires_at = :t"), {"t": utcnow() - timedelta(minutes=1)})
    d = (await client.get(f"/api/builds/{r1.build.id}", headers=who.h)).json()
    assert d["github_available"] is False


async def test_pat_source_still_exports_with_the_local_token(
        client, sign_in_tenant, lineage, github_on, wait_export):
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    resp = await _export(client, editor, r1.build.id)
    assert resp.status_code == 202, resp.text
    done = await wait_export(r1.build.id, resp.json()["export"]["id"], editor)
    assert done["status"] == "done"
    assert done["repo_full_name"] == f"smallTechOrg/item-list-{_root_tail(r1.build.id)}"
    assert [c["org"] for c in github_on.created] == ["smallTechOrg"]
