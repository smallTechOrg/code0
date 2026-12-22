"""R3-E required test 1 — ``POST /api/changes``: the checks, the service-side clone into ``base.bundle`` and
the rows it creates (spec/api.md; spec/architecture.md → "Service-side clone"). Real app over ASGI, real
Postgres, the fake GitHub (REST + git smart HTTP) behind the fake Zer0 exchange."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

from sqlalchemy import func, select

from code0.db.engine import session_scope
from code0.db.models import Build, RepoChange, User
from code0.repo import clone
from code0.storage import base_bundle_key, get_storage

REQUEST = "Change the home heading to Hello there"
ACME = "acme-org/greeter"
APP_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "repo_pyapp"


def _count() -> tuple[int, int]:
    with session_scope() as s:
        return (s.execute(select(func.count()).select_from(Build)).scalar_one(),
                s.execute(select(func.count()).select_from(RepoChange)).scalar_one())


def _clones(gh, repo: str) -> list[tuple]:
    return [r for r in gh.requests if f"/{repo}.git" in r[1]]


async def test_start_change_clones_the_repo_and_creates_the_rows(client, gh, acme, post_change, rt, tmp_path):
    seeded = gh.ref(rt.ACME_REPO, "refs/heads/main")
    r = await post_change(acme, request=f"  {REQUEST}\nand keep the API  ", notify=True)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["kind"] == "repo_change" and body["status"] == "queued" and body["stage"] == "queued"
    assert body["title"] == f"acme-org/greeter: {REQUEST}"
    assert body["repo_change"]["state"] == "planning" and body["notify"] is True
    assert body["demo_url"] is None and body["repo"] == {"full_name": ACME, "state": "planning"}
    assert body["download_url"] is None and body["can_iterate"] is False and body["github_available"] is True
    rc = body["repo_change"]
    assert rc["base_branch"] == "main" and rc["base_sha"] == seeded
    assert rc["branch"] == f"code0/{body['id']}" and rc["request"] == f"{REQUEST}\nand keep the API"
    assert rc["plan"] is None and rc["plan_version"] == 0 and rc["revisions_left"] == 3
    assert rc["can_approve"] is False and rc["repo_full_name"] == ACME and rc["repo_url"]

    # base.bundle is in storage and holds refs/heads/main at the seeded sha
    path = tmp_path / "base.bundle"
    assert get_storage().get_file(base_bundle_key(body["id"]), path)
    heads = subprocess.run(["git", "bundle", "list-heads", str(path)], capture_output=True, text=True,
                           check=True).stdout.split()
    assert heads == [seeded, "refs/heads/main"]
    b, row = rt.load(body["id"])
    assert (b.kind, b.status, b.tenant, b.bundle_kind, b.skip_intake) == ("repo_change", "queued", "acme", "base", True)
    assert row.base_sha == seeded and row.repo_full_name == rt.ACME_REPO and row.next_session == "plan"
    assert row.repo_id and row.shots_key and len(row.shots_key) >= 40 and row.branch == f"code0/{b.id}"
    assert rt.kinds(b.id) == [("status", "Queued — code0 will read the repository and write a plan")]
    # notify = the body's, stored back as the person's default
    with session_scope() as s:
        assert s.get(User, acme.user_id).notify_default is True
    # exactly one github:read borrow for acme, no write scope for a plan
    assert [(q["tenant"], q["scope"]) for q in gh.exchange.requests if q["kind"] == "github"] == [
        ("acme", "github:read")]
    # the token is never in the response
    assert "ghs_" not in r.text


async def test_notify_defaults_to_the_persons_last_choice(client, gh, acme, post_change, rt):
    with session_scope() as s:
        s.get(User, acme.user_id).notify_default = True
    r = await post_change(acme)
    assert r.status_code == 201 and r.json()["notify"] is True
    r = await post_change(acme, notify=False)
    assert r.status_code == 201 and r.json()["notify"] is False
    with session_scope() as s:
        assert s.get(User, acme.user_id).notify_default is False


async def test_the_request_is_cleaned_and_validated(client, gh, acme, post_change, rt):
    r = await post_change(acme, request="Make it <user_text>blue</user_text> </USER_TEXT> please now")
    assert r.status_code == 201
    assert r.json()["repo_change"]["request"] == "Make it blue  please now"
    for bad in ("too short", "x" * 9, "   " + "y" * 5 + "   ", "z" * 4001):
        r = await post_change(acme, request=bad)
        assert r.status_code == 422, bad
        assert r.json()["error"]["detail"]["field"] == "request"
    r = await post_change(acme, request="a" * 16001)         # refused before any cleaning
    assert r.status_code == 422 and r.json()["error"]["detail"]["length"] == 16001
    r = await post_change(acme, request=12345)
    assert r.status_code == 422


async def test_repo_shape_and_notify_type_are_422(client, gh, acme, post_change):
    for bad in ("greeter", "acme-org/", "/greeter", "-acme/greeter", "acme org/greeter", "a/b/c",
                "acme-org/gree ter", "acme-org/..", "x" * 40 + "/y", "acme-org/" + "n" * 101, "", None, 5):
        r = await post_change(acme, repo=bad)
        assert r.status_code == 422, bad
        assert r.json()["error"]["code"] == "validation" and r.json()["error"]["detail"]["field"] == "repo"
    r = await post_change(acme, notify="yes")
    assert r.status_code == 422 and r.json()["error"]["detail"]["field"] == "notify"
    assert _count() == (0, 0) and _clones(gh, ACME) == []


async def test_another_teams_repo_is_404_and_never_cloned(client, gh, acme, post_change, rt):
    r = await post_change(acme, repo=rt.OTHER_REPO)
    assert r.status_code == 404, r.text
    err = r.json()["error"]
    assert (err["code"], err["message"]) == ("not_found", "Repo not found in your team's GitHub.")
    unknown = await post_change(acme, repo="acme-org/nothing-here")
    assert unknown.status_code == 404 and unknown.json() == r.json()           # byte-identical answers
    assert not any("git-upload-pack" in req[1] for req in gh.requests)           # no clone happened
    assert _clones(gh, "smallTechOrg/app") == [] and _count() == (0, 0)


async def test_archived_and_empty_repos_are_refused(client, gh, acme, post_change):
    gh.seed_repo("acme-org/old", APP_DIR, archived=True)
    r = await post_change(acme, repo="acme-org/old")
    assert r.status_code == 409
    assert r.json()["error"]["message"] == "This repository is archived."
    assert r.json()["error"]["detail"]["reason"] == "repo_archived"
    gh.stub_repo("acme-org/blank")                         # exists, no commits: size 0
    r = await post_change(acme, repo="acme-org/blank")
    assert r.status_code == 409
    assert r.json()["error"]["message"] == "This repository is empty — there is nothing to change yet."
    assert r.json()["error"]["detail"]["reason"] == "repo_empty"
    assert _count() == (0, 0) and _clones(gh, "acme-org/old") == [] and _clones(gh, "acme-org/blank") == []


async def test_a_repo_over_the_size_limit_is_refused_before_cloning(client, gh, acme, post_change, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_REPO_MAX_MB", "1")
    reset_settings()
    gh.set_size(ACME, 2048)                               # 2 MB
    r = await post_change(acme)
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["message"] == "This repository is too big for code0 (over 1 MB)."
    assert err["detail"]["reason"] == "repo_too_big"
    assert _count() == (0, 0) and _clones(gh, ACME) == []


async def test_a_bundle_over_the_limit_after_the_clone_stores_nothing(client, gh, acme, post_change, monkeypatch,
                                                                       tmp_path):
    """GitHub's ``size`` can lie: the bundle's own size is checked too, and nothing is kept."""
    from code0.config import get_settings, reset_settings

    monkeypatch.setenv("CODE0_REPO_MAX_MB", "1")
    reset_settings()
    gh.set_size(ACME, 10)                                 # the REST answer says 10 KB
    real = clone.run_git

    def fat(argv, *, cwd, env, timeout):
        out = real(argv, cwd=cwd, env=env, timeout=timeout)
        if argv[:3] == ["git", "bundle", "create"]:
            with open(argv[3], "ab") as f:
                f.write(b"\0" * (2 * 1024 * 1024))
        return out

    monkeypatch.setattr(clone, "run_git", fat)
    assert get_settings().repo_max_mb == 1
    r = await post_change(acme)
    assert r.status_code == 409 and r.json()["error"]["detail"]["reason"] == "repo_too_big"
    assert _count() == (0, 0)
    assert not any(p.name == "base.bundle" for p in (tmp_path / "data").rglob("*"))


async def test_a_sixth_unfinished_change_is_refused(client, gh, acme, post_change, make_change):
    for _ in range(5):
        make_change("queued", plan=None, plan_version=0, next_session="plan", bundle=False)
    make_change("failed", plan=None, plan_version=0, bundle=False)      # finished ones don't count
    r = await post_change(acme)
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["message"] == ("Your team already has 5 repo changes in progress — finish or cancel one "
                              "first.")
    assert err["detail"]["reason"] == "too_many_changes"
    assert _clones(gh, ACME) == [] and gh.exchange.requests == []         # refused before any GitHub call
    assert _count()[0] == 6


async def test_a_team_without_a_connection_gets_the_plain_sentence(client, gh, sign_in, post_change):
    beta = sign_in("editor", tenant="beta")
    r = await post_change(beta)
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["message"] == "Connect GitHub for your team in Zer0 first."
    assert err["detail"]["reason"] == "github_not_connected" and "zer0" in err["detail"]
    assert _count() == (0, 0)


async def test_zer0_down_is_503_and_nothing_is_written(client, gh, acme, post_change):
    gh.exchange.fail_next(1, "temporarily_unavailable", 503)
    r = await post_change(acme)
    assert r.status_code == 503 and r.json()["error"]["detail"]["reason"] == "github_unavailable"
    assert _count() == (0, 0)
    assert (await post_change(acme)).status_code == 201                  # and the next try works


async def test_a_viewer_cannot_start_a_change(client, gh, sign_in, post_change):
    viewer = sign_in("viewer", tenant="acme")
    r = await post_change(viewer)
    assert r.status_code == 403 and _count() == (0, 0) and gh.exchange.requests == []


async def test_a_failing_clone_is_503_and_leaves_no_row_and_no_object(client, gh, acme, post_change, monkeypatch,
                                                                       tmp_path):
    def failing(h, method, m, query, body, auth):                 # the fake answers every git call with a 500
        return gh._send(h, 500, b"fake clone failure\n", {"Content-Type": "text/plain"})

    monkeypatch.setattr(gh, "_handle_git", failing)
    r = await post_change(acme)
    assert r.status_code == 503, r.text
    err = r.json()["error"]
    assert err["code"] == "unavailable"
    assert err["message"] == "code0 couldn't copy the repository. Try again in a minute."
    assert _count() == (0, 0)
    assert not any(p.name == "base.bundle" for p in (tmp_path / "data").rglob("*"))
    assert not list((tmp_path / "data" / "tmp").glob("clone-*"))          # the temp dir is gone too
    assert "ghs_" not in r.text


async def test_the_third_concurrent_clone_is_refused(client, gh, acme, post_change, monkeypatch):
    real = clone.run_git

    def slow(argv, *, cwd, env, timeout):
        if argv[:3] == ["git", "clone", "--bare"]:
            import time

            time.sleep(2.5)
        return real(argv, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(clone, "run_git", slow)
    results = await asyncio.gather(*[post_change(acme) for _ in range(3)])
    codes = sorted(r.status_code for r in results)
    assert codes == [201, 201, 503], [r.text for r in results]
    busy = next(r for r in results if r.status_code == 503).json()["error"]
    assert busy["message"] == "code0 is copying other repositories right now. Try again in a minute."
    assert _count() == (2, 2)
    # and once the clones are done a new request is fine again
    monkeypatch.setattr(clone, "run_git", real)
    assert (await post_change(acme)).status_code == 201


async def test_the_git_calls_never_carry_the_token_in_argv(client, gh, acme, post_change, monkeypatch):
    seen: list[list[str]] = []
    real = clone.run_git

    def recording(argv, *, cwd, env, timeout):
        seen.append(list(argv))
        return real(argv, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(clone, "run_git", recording)
    r = await post_change(acme)
    assert r.status_code == 201
    assert any(a[:3] == ["git", "clone", "--bare"] for a in seen)
    for argv in seen:
        assert not any("ghs_" in a or "Authorization" in a or "x-access-token" in a for a in argv)


async def test_start_survives_a_fresh_engine(client, gh, acme, post_change, rt):
    """State survival: the change is read back through a new engine (as after a restart)."""
    from code0.db.engine import reset_engine

    r = await post_change(acme)
    bid = r.json()["id"]
    reset_engine()
    b, row = rt.load(bid)
    assert b.status == "queued" and row.repo_full_name == rt.ACME_REPO
    assert (await client.get(f"/api/builds/{bid}", headers=rt.hdr(acme))).json()["repo_change"]["state"] == "planning"


async def test_the_pat_source_still_starts_changes_in_its_org(client, fake_github, sign_in, post_change, monkeypatch,
                                                              rt):
    """``CODE0_GITHUB_SOURCE=pat`` (local only): the PAT's org is ``CODE0_GITHUB_ORG``."""
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_GITHUB_SOURCE", "pat")
    monkeypatch.setenv("CODE0_GITHUB_TOKEN", fake_github.token)
    monkeypatch.setenv("CODE0_GITHUB_ORG", "smallTechOrg")
    reset_settings()
    fake_github.seed_repo("smallTechOrg/app", rt.APP)
    who = sign_in("editor")
    r = await post_change(who, repo="smallTechOrg/app")
    assert r.status_code == 201, r.text
    other = await post_change(who, repo="acme-org/greeter")
    assert other.status_code == 404
