"""R3-E required test 8 — repo changes are per tenant: another team's change (approve / revise) is the unknown
id's 404, another team's repository is "not found in your team's GitHub" (and never cloned), and one build's
bridge token cannot post another build's plan."""

from __future__ import annotations

from sqlalchemy import select

from code0.db.engine import session_scope
from code0.db.models import RepoChange
from code0.github import access

from .conftest import UNKNOWN_ID, assert_unknown_404


def _rc(build_id):
    with session_scope() as s:
        rc = s.get(RepoChange, build_id)
        return {c.key: getattr(rc, c.key) for c in RepoChange.__mapper__.column_attrs}


async def _post(client, who, path, json):
    return await client.post(path, json=json, headers=who.h)


async def test_approve_cross_tenant_is_the_unknown_id_404(repo_world, client, snap, fake_exchange):
    w = repo_world
    before_rc, before_b = _rc(w.A.change.id), snap(w.A.change.id)
    for who in (w.B.editor, w.B.admin):
        unknown = await _post(client, who, f"/api/builds/{UNKNOWN_ID}/plan/approve", {"plan_version": 1})
        r = await _post(client, who, f"/api/builds/{w.A.change.id}/plan/approve", {"plan_version": 1})
        assert_unknown_404(r, unknown)
    assert fake_exchange.requests == []                            # nothing was borrowed for either
    assert _rc(w.A.change.id) == before_rc and snap(w.A.change.id) == before_b
    # B's own change approves with B's own org token only
    r = await _post(client, w.B.editor, f"/api/builds/{w.B.change.id}/plan/approve", {"plan_version": 1})
    assert r.status_code == 202, r.text
    assert [(q["tenant"], q["scope"]) for q in fake_exchange.requests] == [("acme", "github:code.write")]
    assert _rc(w.A.change.id) == before_rc


async def test_revise_cross_tenant_is_the_unknown_id_404(repo_world, client, snap, fake_exchange):
    w = repo_world
    before_rc, before_b = _rc(w.A.change.id), snap(w.A.change.id)
    unknown = await _post(client, w.B.editor, f"/api/builds/{UNKNOWN_ID}/plan/revise", {"feedback": "also a footer"})
    r = await _post(client, w.B.editor, f"/api/builds/{w.A.change.id}/plan/revise", {"feedback": "also a footer"})
    assert_unknown_404(r, unknown)
    assert _rc(w.A.change.id) == before_rc and snap(w.A.change.id) == before_b
    r = await _post(client, w.A.editor, f"/api/builds/{w.A.change.id}/plan/revise", {"feedback": "also a footer"})
    assert r.status_code == 202 and r.json()["repo_change"]["feedback"][0]["text"] == "also a footer"
    assert _rc(w.B.change.id)["feedback"] == [] and _rc(w.B.change.id)["next_session"] == "plan"
    assert fake_exchange.requests == []                            # asking for changes borrows nothing


async def test_the_detail_of_another_tenants_change_is_the_unknown_id_404(repo_world, client):
    w = repo_world
    unknown = await client.get(f"/api/builds/{UNKNOWN_ID}", headers=w.B.viewer.h)
    r = await client.get(f"/api/builds/{w.A.change.id}", headers=w.B.viewer.h)
    assert_unknown_404(r, unknown)
    listing = (await client.get("/api/builds", headers=w.B.viewer.h)).json()["builds"]
    assert w.A.change.id not in {b["id"] for b in listing} and w.B.change.id in {b["id"] for b in listing}


async def test_start_change_resolves_repos_only_in_the_session_tenants_org(repo_world, client, fake_github,
                                                                           fake_exchange, build_count):
    w = repo_world
    n = build_count()
    unknown = await _post(client, w.B.editor, "/api/changes", {"repo": "acme-org/none", "request": "change it please"})
    # B asks for A's repository (and A for B's): the same 404, no clone, no row
    for who, theirs in ((w.B.editor, w.A.repo), (w.A.editor, w.B.repo)):
        fake_exchange.requests.clear()
        access.reset_caches()                                  # a cached token would hide the exchange call
        r = await _post(client, who, "/api/changes", {"repo": theirs, "request": "change it please",
                                                      "tenant": "smalltech", "org": "smallTechOrg"})
        assert r.status_code == 404, r.text
        if who is w.B.editor:
            assert r.content == unknown.content
        assert r.json()["error"]["message"] == "Repo not found in your team's GitHub."
        assert {q["tenant"] for q in fake_exchange.requests if q["kind"] == "github"} == {who.tenant}
    assert not any("git-upload-pack" in req[1] for req in fake_github.requests)
    assert build_count() == n
    # each team starts a change on its own repository, under its own tenant and its own token
    fake_exchange.requests.clear()
    access.reset_caches()
    mine = await _post(client, w.B.editor, "/api/changes", {"repo": w.B.repo, "request": "change it please",
                                                            "tenant": "smalltech"})
    assert mine.status_code == 201, mine.text
    theirs = await _post(client, w.A.editor, "/api/changes", {"repo": w.A.repo, "request": "change it please"})
    assert theirs.status_code == 201, theirs.text
    assert {q["tenant"] for q in fake_exchange.requests if q["kind"] == "github"} == {"acme", "smalltech"}
    with session_scope() as s:
        from code0.db.models import Build

        tenants = {b.id: b.tenant for b in s.execute(select(Build)).scalars()}
    assert tenants[mine.json()["id"]] == "acme" and tenants[theirs.json()["id"]] == "smalltech"
    listing = (await client.get("/api/builds", headers=w.A.viewer.h)).json()["builds"]
    assert mine.json()["id"] not in {b["id"] for b in listing}
    pushes_by_org = {(p[0].split("/")[0], p[4]) for p in fake_github.pushes}
    assert pushes_by_org == set()                                 # a clone never pushes


async def test_repo_plan_refuses_another_builds_token(repo_world, client, snap):
    w = repo_world
    plan = {"summary": "Change the home heading", "approach": "Change the HEADING constant and its test.",
            "files": [{"path": "greet/app.py", "change": "modify", "why": "the heading"}]}
    body = {"plan": plan, "detected_test": {"command": None, "rule": "no test setup found"},
            "mock_key": None, "mock_note": None}
    before_rc, before_b = _rc(w.A.planning.id), snap(w.A.planning.id)
    for token in (w.B.planning_token, w.B.token, "tok-nothing", ""):
        r = await client.post(f"/internal/builds/{w.A.planning.id}/repo-plan", json=body,
                              headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401, (token, r.text)
    assert (await client.post(f"/internal/builds/{w.A.planning.id}/repo-plan", json=body)).status_code == 401
    assert _rc(w.A.planning.id) == before_rc and snap(w.A.planning.id) == before_b
    # a build's own token works for that build only
    r = await client.post(f"/internal/builds/{w.B.planning.id}/repo-plan", json=body,
                          headers={"Authorization": f"Bearer {w.B.planning_token}"})
    assert r.status_code == 200 and r.json() == {"plan_version": 1}
    assert _rc(w.A.planning.id) == before_rc


async def test_repo_result_refuses_another_builds_token(repo_world, client, snap):
    w = repo_world
    body = {"result": {"head_sha": "a" * 40, "summary": "x", "tests": {"status": "none"}}}
    before_rc, before_b = _rc(w.A.planning.id), snap(w.A.planning.id)
    for token in (w.B.planning_token, w.B.token, "tok-nothing", ""):
        r = await client.post(f"/internal/builds/{w.A.planning.id}/repo-result", json=body,
                              headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401, (token, r.text)
    assert (await client.post(f"/internal/builds/{w.A.planning.id}/repo-result", json=body)).status_code == 401
    assert _rc(w.A.planning.id) == before_rc and snap(w.A.planning.id) == before_b
    # a build's own token reaches the route — and a plan session's token is refused there (next_session plan)
    from code0.builds import queue
    from code0.repo import service as repo_service

    key = repo_service.result_key(w.B.planning.id, queue.hash_token(w.B.planning_token))
    assert (await client.post(f"/internal/builds/{w.B.planning.id}/repo-result", json=body,
                              headers={"Authorization": f"Bearer {w.B.planning_token}"})).status_code == 401
    r = await client.post(f"/internal/builds/{w.B.planning.id}/repo-result", json=body,
                          headers={"Authorization": f"Bearer {w.B.planning_token}",
                                   "X-Code0-Result-Key": key})
    assert r.status_code == 409 and r.json()["error"]["detail"]["reason"] == "not_change_session"
    assert _rc(w.A.planning.id) == before_rc


async def test_the_matrix_lists_the_new_routes(matrix):
    for key in ("POST /api/changes", "POST /api/builds/{build_id}/plan/approve",
                "POST /api/builds/{build_id}/plan/revise", "POST /internal/builds/{build_id}/repo-plan",
                "POST /internal/builds/{build_id}/repo-result"):
        assert matrix[key].file == "test_cross_tenant_repo.py"
