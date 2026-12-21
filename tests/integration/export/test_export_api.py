"""Slice 4E — GitHub export (spec/api.md → Phase 4, spec/architecture.md → "GitHub export and download",
spec/capabilities/export.md). Real app over ASGI, real Postgres, real git bundles in the real
``LocalBucket``, the real ``HttpGitHubClient`` and real ``git push`` against ``fake_github.py``
(REST + git smart HTTP on 127.0.0.1). Nothing touches the network."""

from __future__ import annotations

import base64
import json
import logging
import uuid
from datetime import timedelta

from sqlalchemy import func, select, text

from code0.db.engine import session_scope
from code0.db.models import Build, Export, utcnow
from code0.export import service

from .conftest import TOKEN, git, load_fake_github

B64_TOKEN = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()


async def _export(client, who, build_id, body=None):
    return await client.post(f"/api/builds/{build_id}/export/github",
                             json={} if body is None else body, headers=who.h)


def _rows():
    with session_scope() as s:
        rows = s.execute(select(Export).order_by(Export.created_at)).scalars().all()
        for r in rows:
            s.expunge(r)
        return rows


def _root_tail(build_id: str) -> str:
    return build_id[2:]


# ---- happy path: create + push, then a fast-forward of revision 2 ---------------------------------------


async def test_export_creates_the_private_repo_and_pushes_main_and_tag(
        client, sign_in_tenant, lineage, github_on, wait_export):
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    resp = await _export(client, editor, r1.build.id)
    assert resp.status_code == 202, resp.text
    ex = resp.json()["export"]
    assert ex["status"] == "pending" and uuid.UUID(ex["id"])
    assert ex["repo_full_name"] is None and ex["finished_at"] is None

    done = await wait_export(r1.build.id, ex["id"], editor)
    name = f"smallTechOrg/item-list-{_root_tail(r1.build.id)}"
    assert done["status"] == "done", done
    assert done["repo_full_name"] == name
    assert done["repo_url"] == f"{github_on.url}/{name}"
    assert done["pushed_sha"] == r1.head and done["error"] is None
    assert done["finished_at"] is not None and done["created_at"] is not None

    # the fake's bare repo has the build's HEAD on main and the revision tag
    assert github_on.ref(name, "refs/heads/main") == r1.head
    assert github_on.ref(name, "refs/tags/code0-rev-1") == r1.head
    assert github_on.created == [{"org": "smallTechOrg", "name": name.split("/")[1], "private": True,
                                  "description": "Item list — built by code0"}]
    assert github_on.repos[name]["private"] is True
    # the pushed tree is the build's tree
    assert github_on.git(name, "show", "main:code0.json") == git(r1.repo, "show", "HEAD:code0.json")

    # the DB row and the build page agree
    (row,) = _rows()
    assert (row.status, row.repo_full_name, row.pushed_sha, row.root_build_id) == (
        "done", name, r1.head, r1.build.id)
    assert row.created_by == editor.user_id
    d = (await client.get(f"/api/builds/{r1.build.id}", headers=editor.h)).json()
    assert d["github_available"] is True
    assert [(e["id"], e["status"], e["repo_full_name"]) for e in d["exports"]] == [
        (ex["id"], "done", name)]


async def test_second_revision_fast_forwards_the_same_repo(client, sign_in_tenant, lineage,
                                                           github_on, wait_export):
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    first = (await _export(client, editor, r1.build.id)).json()["export"]
    assert (await wait_export(r1.build.id, first["id"], editor))["status"] == "done"

    r2 = lineage.revise(r1)
    resp = await _export(client, editor, r2.build.id)
    assert resp.status_code == 202, resp.text
    second = await wait_export(r2.build.id, resp.json()["export"]["id"], editor)
    name = f"smallTechOrg/item-list-{_root_tail(r1.build.id)}"
    assert second["status"] == "done", second
    assert second["repo_full_name"] == name and second["pushed_sha"] == r2.head
    assert len(github_on.created) == 1                        # no second repo
    assert github_on.ref(name, "refs/heads/main") == r2.head
    assert github_on.ref(name, "refs/tags/code0-rev-1") == r1.head
    assert github_on.ref(name, "refs/tags/code0-rev-2") == r2.head
    # fast-forward: revision 1 is an ancestor of the new main
    assert github_on.git(name, "merge-base", "--is-ancestor", r1.head, "main") == ""
    # both revisions' pages list the lineage's exports, newest first
    d = (await client.get(f"/api/builds/{r1.build.id}", headers=editor.h)).json()
    assert [e["status"] for e in d["exports"]] == ["done", "done"]
    assert d["exports"][0]["pushed_sha"] == r2.head

    # re-exporting the same (latest) revision is allowed and a no-op push
    again = (await _export(client, editor, r2.build.id)).json()["export"]
    assert (await wait_export(r2.build.id, again["id"], editor))["status"] == "done"
    assert github_on.ref(name, "refs/heads/main") == r2.head


async def test_older_revision_after_a_newer_one_is_refused(client, sign_in_tenant, lineage,
                                                           github_on, wait_export):
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    r2 = lineage.revise(r1)
    ex = (await _export(client, editor, r2.build.id)).json()["export"]
    assert (await wait_export(r2.build.id, ex["id"], editor))["status"] == "done"

    resp = await _export(client, editor, r1.build.id)
    assert resp.status_code == 409, resp.text
    err = resp.json()["error"]
    assert err["code"] == "conflict" and err["message"] == "A newer revision is already on GitHub."
    assert err["detail"] == {"reason": "newer_pushed", "pushed_revision": 2}
    assert len(_rows()) == 1
    name = f"smallTechOrg/item-list-{_root_tail(r1.build.id)}"
    assert github_on.ref(name, "refs/heads/main") == r2.head


async def test_newer_revision_pushed_while_queued_fails_the_older_job(sign_in_tenant, lineage,
                                                                      github_on):
    """The forward-only rule is checked again inside the job (a race with another export)."""
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    r2 = lineage.revise(r1)
    with session_scope() as s:
        old = service.start_export(s, s.get(Build, r1.build.id), editor.user_id)
        old_id = old.id
    # meanwhile revision 2 got pushed (simulated: a done row for it)
    with session_scope() as s:
        s.add(Export(build_id=r2.build.id, root_build_id=r1.build.id, status="done",
                     repo_full_name="smallTechOrg/x", created_by=editor.user_id))
    assert service.run_export(old_id) == "failed"
    with session_scope() as s:
        assert s.get(Export, old_id).error == service.NEWER_ON_GITHUB
    assert github_on.created == []


# ---- repo names ---------------------------------------------------------------------------------------


async def test_name_taken_is_retried_with_suffixes(client, sign_in_tenant, lineage, github_on,
                                                   wait_export):
    editor = sign_in_tenant("editor")
    r1 = lineage.root(title="Lunch Orders!! for the *team*")
    base = f"lunch-orders-for-the-team-{_root_tail(r1.build.id)}"
    github_on.take(f"smallTechOrg/{base}")
    ex = (await _export(client, editor, r1.build.id)).json()["export"]
    done = await wait_export(r1.build.id, ex["id"], editor)
    assert done["status"] == "done", done
    assert done["repo_full_name"] == f"smallTechOrg/{base}-2"
    assert [c["name"] for c in github_on.created] == [base, f"{base}-2"]
    assert github_on.ref(f"smallTechOrg/{base}-2", "main") == r1.head
    assert github_on.ref(f"smallTechOrg/{base}", "main") is None     # the taken repo is untouched

    # a later revision goes to the -2 repo (reused, never re-created)
    r2 = lineage.revise(r1)
    ex2 = (await _export(client, editor, r2.build.id)).json()["export"]
    assert (await wait_export(r2.build.id, ex2["id"], editor))["repo_full_name"] == \
        f"smallTechOrg/{base}-2"
    assert len(github_on.created) == 2


async def test_all_names_taken_fails_with_a_plain_reason(client, sign_in_tenant, lineage,
                                                         github_on, wait_export):
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    base = f"item-list-{_root_tail(r1.build.id)}"
    for suffix in ("", "-2", "-3"):
        github_on.take(f"smallTechOrg/{base}{suffix}")
    ex = (await _export(client, editor, r1.build.id)).json()["export"]
    done = await wait_export(r1.build.id, ex["id"], editor)
    assert done["status"] == "failed"
    assert done["error"] == (f"The repo names {base}, {base}-2, {base}-3 are all taken in "
                             "smallTechOrg on GitHub.")
    assert done["repo_full_name"] is None and done["pushed_sha"] is None


async def test_long_title_is_cut_to_40_chars(sign_in_tenant, lineage, github_on):
    editor = sign_in_tenant("editor")
    r1 = lineage.root(title="A " + "very " * 20 + "long title")
    with session_scope() as s:
        row = service.start_export(s, s.get(Build, r1.build.id), editor.user_id)
        eid = row.id
    assert service.run_export(eid) == "done"
    with session_scope() as s:
        name = s.get(Export, eid).repo_full_name.split("/")[1]
    slug, _, root = name.rpartition("-")
    assert root == _root_tail(r1.build.id) and len(slug) <= 40 and not slug.endswith("-")
    assert slug.startswith("a-very-very")


# ---- the token: only in git's env ----------------------------------------------------------------------


async def test_token_only_in_git_env_never_argv_logs_db_or_responses(
        client, sign_in_tenant, lineage, github_on, wait_export, git_calls, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    resp = await _export(client, editor, r1.build.id)
    done = await wait_export(r1.build.id, resp.json()["export"]["id"], editor)
    assert done["status"] == "done", done
    detail = await client.get(f"/api/builds/{r1.build.id}", headers=editor.h)

    # argv: recorded for every git the export ran; the push is there and carries no secret
    assert git_calls, "no git call was recorded"
    pushes = [c for c in git_calls if c.argv[:2] == ["git", "push"]]
    assert len(pushes) == 1
    for call in git_calls:
        joined = " ".join(call.argv)
        assert TOKEN not in joined and B64_TOKEN not in joined
        assert call.timeout and call.timeout <= service.EXPORT_TIMEOUT_S
    push = pushes[0]
    assert push.argv[4] == f"{github_on.url}/smallTechOrg/item-list-{_root_tail(r1.build.id)}.git"
    assert "@" not in push.argv[4]                                   # no credentials in the URL
    assert "--force" not in push.argv and "-f" not in push.argv
    # env: the credential only as a GIT_CONFIG_VALUE_n http.<origin>.extraHeader
    env = push.env
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_CONFIG_NOSYSTEM"] == "1"
    holders = [k for k, v in env.items() if TOKEN in v or B64_TOKEN in v]
    assert len(holders) == 1 and holders[0].startswith("GIT_CONFIG_VALUE_")
    n = holders[0].rsplit("_", 1)[1]
    assert env[f"GIT_CONFIG_KEY_{n}"] == f"http.{github_on.url}/.extraHeader"
    assert env[holders[0]] == f"Authorization: Basic {B64_TOKEN}"
    pairs = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
             for i in range(int(env["GIT_CONFIG_COUNT"]))]
    assert ("credential.helper", "") in pairs and ("http.followRedirects", "false") in pairs
    assert not any(k.startswith(("GIT_TRACE", "GIT_CURL")) for k in env)
    # the fake saw the token on the git requests (the push really authenticated through the env)
    git_reqs = [r for r in github_on.requests if ".git/" in r[1]]
    assert git_reqs and all(ok for _, _, ok in git_reqs)

    # logs, API responses, DB
    out = capfd.readouterr()
    blob = "\n".join([out.out, out.err, caplog.text, json.dumps([r.__dict__ for r in caplog.records],
                                                                 default=str),
                      resp.text, detail.text, json.dumps(done)])
    assert TOKEN not in blob and B64_TOKEN not in blob
    with session_scope() as s:
        dump = s.execute(text("SELECT coalesce(json_agg(t)::text, '') FROM exports t")).scalar()
        dump += s.execute(text("SELECT coalesce(json_agg(t)::text, '') FROM builds t")).scalar()
        dump += s.execute(text("SELECT coalesce(json_agg(t)::text, '') FROM events t")).scalar()
    assert TOKEN not in dump and B64_TOKEN not in dump


# ---- configuration + rules ------------------------------------------------------------------------------


async def test_no_token_is_409_github_not_configured(client, sign_in_tenant, lineage, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.delenv("CODE0_GITHUB_TOKEN", raising=False)
    reset_settings()
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    resp = await _export(client, editor, r1.build.id)
    assert resp.status_code == 409, resp.text
    err = resp.json()["error"]
    assert err["code"] == "conflict" and err["message"] == "GitHub via Zer0 isn't set up for this code0 yet."
    assert err["detail"] == {"reason": "github_not_configured"}
    assert _rows() == []
    d = (await client.get(f"/api/builds/{r1.build.id}", headers=editor.h)).json()
    assert d["github_available"] is False
    assert d["download_url"] == f"/api/builds/{r1.build.id}/download.zip"   # download still works


async def test_empty_token_reads_as_not_configured(client, sign_in_tenant, lineage, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_GITHUB_TOKEN", "   ")
    reset_settings()
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    resp = await _export(client, editor, r1.build.id)
    assert resp.status_code == 409 and resp.json()["error"]["message"] == \
        "GitHub via Zer0 isn't set up for this code0 yet."


async def test_viewer_cannot_export_and_other_tenant_gets_404(client, sign_in_tenant, lineage,
                                                              github_on):
    r1 = lineage.root()
    viewer = sign_in_tenant("viewer")
    resp = await _export(client, viewer, r1.build.id)
    assert resp.status_code == 403
    other = sign_in_tenant("editor", tenant="acme")
    resp = await _export(client, other, r1.build.id)
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"
    resp = await client.post(f"/api/builds/{r1.build.id}/export/github", json={})
    assert resp.status_code == 401
    assert _rows() == [] and github_on.created == []


async def test_missing_csrf_and_extra_fields_are_refused(client, sign_in_tenant, lineage, github_on):
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    no_csrf = {"Cookie": editor.h["Cookie"]}
    resp = await client.post(f"/api/builds/{r1.build.id}/export/github", json={}, headers=no_csrf)
    assert resp.status_code == 403
    resp = await _export(client, editor, r1.build.id, {"repo": "elsewhere/evil"})
    assert resp.status_code == 422
    assert _rows() == []


async def test_running_build_and_build_without_code_are_409(client, sign_in_tenant, lineage,
                                                            github_on):
    editor = sign_in_tenant("editor")
    running = lineage.root(status="running")
    resp = await _export(client, editor, running.build.id)
    assert resp.status_code == 409 and resp.json()["error"]["detail"]["reason"] == "not_terminal"
    nocode = lineage.root(status="failed", bundle=False)
    resp = await _export(client, editor, nocode.build.id)
    assert resp.status_code == 409
    assert resp.json()["error"]["message"] == "This build has no code to export yet."
    assert _rows() == []


async def test_one_export_per_lineage_at_a_time(client, sign_in_tenant, lineage, github_on):
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    r2 = lineage.revise(r1)
    with session_scope() as s:   # an export of the lineage is pending (another request's)
        s.add(Export(build_id=r1.build.id, root_build_id=r1.build.id, status="running",
                     created_by=editor.user_id))
    resp = await _export(client, editor, r2.build.id)
    assert resp.status_code == 409, resp.text
    err = resp.json()["error"]
    assert err["message"] == "An export of this build is already running."
    assert err["detail"] == {"reason": "export_running"}
    assert len(_rows()) == 1


async def test_stale_running_export_is_expired_and_the_lineage_unblocked(
        client, sign_in_tenant, lineage, github_on, wait_export):
    """State survival: a process that died mid-export leaves a ``running`` row; once it is older than
    STALE_AFTER the next export marks it failed and goes ahead."""
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    with session_scope() as s:
        s.add(Export(build_id=r1.build.id, root_build_id=r1.build.id, status="running",
                     created_by=editor.user_id,
                     created_at=utcnow() - service.STALE_AFTER - timedelta(minutes=1)))
    resp = await _export(client, editor, r1.build.id)
    assert resp.status_code == 202, resp.text
    done = await wait_export(r1.build.id, resp.json()["export"]["id"], editor)
    assert done["status"] == "done"
    stale = [r for r in _rows() if r.id != uuid.UUID(done["id"])]
    assert [(r.status, r.error) for r in stale] == [("failed", "The export was interrupted. Try again.")]
    assert stale[0].finished_at is not None


async def test_get_export_expires_a_stale_pending_row(client, sign_in_tenant, lineage, github_on):
    """4E audit follow-up: a crashed export must not read "pending" forever — GET expires it."""
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    stale_id = uuid.uuid4()
    fresh_id = uuid.uuid4()
    other = lineage.root(title="Other")
    with session_scope() as s:
        s.add(Export(id=stale_id, build_id=r1.build.id, root_build_id=r1.build.id, status="pending",
                     created_by=editor.user_id,
                     created_at=utcnow() - service.STALE_AFTER - timedelta(minutes=1)))
        s.add(Export(id=fresh_id, build_id=other.build.id, root_build_id=other.build.id,
                     status="running", created_by=editor.user_id, created_at=utcnow()))
    resp = await client.get(f"/api/builds/{r1.build.id}/exports/{stale_id}", headers=editor.h)
    assert resp.status_code == 200
    body = resp.json()
    assert (body["status"], body["error"]) == ("failed", "The export was interrupted. Try again.")
    assert body["finished_at"] is not None
    fresh = await client.get(f"/api/builds/{other.build.id}/exports/{fresh_id}", headers=editor.h)
    assert fresh.json()["status"] == "running"     # a young running export is left alone


def test_service_start_expires_stale_exports(sign_in_tenant, lineage):
    """4E audit follow-up: at service start every stale pending/running export becomes failed."""
    from code0.export import routes

    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    r2 = lineage.root(title="Second")
    with session_scope() as s:
        s.add(Export(build_id=r1.build.id, root_build_id=r1.build.id, status="running",
                     created_by=editor.user_id,
                     created_at=utcnow() - service.STALE_AFTER - timedelta(minutes=5)))
        s.add(Export(build_id=r2.build.id, root_build_id=r2.build.id, status="pending",
                     created_by=editor.user_id, created_at=utcnow()))
    routes.start(None)
    by_root = {r.root_build_id: r for r in _rows()}
    assert (by_root[r1.build.id].status, by_root[r1.build.id].error) == (
        "failed", "The export was interrupted. Try again.")
    assert by_root[r2.build.id].status == "pending"


async def test_job_closes_the_http_github_client(client, sign_in_tenant, lineage, github_on,
                                                 wait_export, monkeypatch):
    """4E audit follow-up: the job closes every ``HttpGitHubClient`` it made, success or failure."""
    from code0.export import github

    closed = []
    original = github.HttpGitHubClient.close

    def recording_close(self):
        closed.append(self)
        original(self)

    monkeypatch.setattr(github.HttpGitHubClient, "close", recording_close)
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    ex = (await _export(client, editor, r1.build.id)).json()["export"]
    assert (await wait_export(r1.build.id, ex["id"], editor))["status"] == "done"
    assert len(closed) == 2          # the push client and the one that created the repo
    github_on.token = "a-different-token"          # a failing job closes them too
    r2 = lineage.root(title="Again")
    ex = (await _export(client, editor, r2.build.id)).json()["export"]
    assert (await wait_export(r2.build.id, ex["id"], editor))["status"] == "failed"
    assert len(closed) == 4          # both again (the create client's first call is refused)


async def test_storage_down_is_503_unavailable(client, sign_in_tenant, lineage, github_on,
                                               monkeypatch):
    """4E audit follow-up: 503s carry the ``unavailable`` code, not ``internal``."""
    from code0.storage import StorageError
    from code0.storage.local import LocalBucket

    def boom(self, key):
        raise StorageError("down")

    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    monkeypatch.setattr(LocalBucket, "exists", boom)
    resp = await _export(client, editor, r1.build.id)
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "unavailable"


async def test_concurrent_requests_make_one_export(client, sign_in_tenant, lineage, github_on):
    import asyncio

    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    results = await asyncio.gather(*[_export(client, editor, r1.build.id) for _ in range(4)])
    codes = sorted(r.status_code for r in results)
    assert codes.count(202) >= 1 and set(codes) <= {202, 409}
    service.join_all(60)
    rows = _rows()
    assert all(r.status in ("done", "failed") for r in rows)
    assert sum(1 for r in rows if r.status == "done") == codes.count(202)
    assert len(github_on.created) == 1


# ---- GitHub / git failures -----------------------------------------------------------------------------


async def test_github_refusing_the_token_fails_plainly(client, sign_in_tenant, lineage, github_on,
                                                       wait_export):
    github_on.token = "a-different-token"
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    ex = (await _export(client, editor, r1.build.id)).json()["export"]
    done = await wait_export(r1.build.id, ex["id"], editor)
    assert (done["status"], done["error"]) == ("failed", "GitHub refused the token.")


async def test_github_5xx_fails_with_try_again(client, sign_in_tenant, lineage, github_on,
                                               wait_export):
    github_on.fail_next(1, 502)
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    ex = (await _export(client, editor, r1.build.id)).json()["export"]
    done = await wait_export(r1.build.id, ex["id"], editor)
    assert (done["status"], done["error"]) == ("failed", "GitHub is unavailable, try again.")
    # the next attempt works
    ex = (await _export(client, editor, r1.build.id)).json()["export"]
    assert (await wait_export(r1.build.id, ex["id"], editor))["status"] == "done"


async def test_api_redirect_is_not_followed_and_never_carries_the_token(
        client, sign_in_tenant, lineage, github_on, wait_export, tmp_path):
    elsewhere = load_fake_github().FakeGitHub(token="other", root=tmp_path / "elsewhere").start()
    try:
        github_on.redirect_next(f"{elsewhere.url}/orgs/smallTechOrg/repos")
        editor = sign_in_tenant("editor")
        r1 = lineage.root()
        ex = (await _export(client, editor, r1.build.id)).json()["export"]
        done = await wait_export(r1.build.id, ex["id"], editor)
        assert (done["status"], done["error"]) == ("failed", "GitHub is unavailable, try again.")
        assert elsewhere.requests == [] and elsewhere.seen_auth == []
    finally:
        elsewhere.stop()


async def test_lost_push_auth_fails_without_prompting(client, sign_in_tenant, lineage, github_on,
                                                      wait_export, monkeypatch):
    """git gets a 401 (credential not sent) → no prompt, no helper: a plain failure, fast."""
    from code0.export.github import HttpGitHubClient

    monkeypatch.setattr(HttpGitHubClient, "push_env", lambda self: {})
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    ex = (await _export(client, editor, r1.build.id)).json()["export"]
    done = await wait_export(r1.build.id, ex["id"], editor, timeout=30)
    assert (done["status"], done["error"]) == ("failed", "GitHub refused the token.")
    # the repo was created and is remembered, so the retry reuses it
    assert done["repo_full_name"] == f"smallTechOrg/item-list-{_root_tail(r1.build.id)}"


async def test_diverged_github_main_is_not_overwritten(client, sign_in_tenant, lineage, github_on,
                                                       wait_export, tmp_path):
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    ex = (await _export(client, editor, r1.build.id)).json()["export"]
    assert (await wait_export(r1.build.id, ex["id"], editor))["status"] == "done"
    name = f"smallTechOrg/item-list-{_root_tail(r1.build.id)}"
    # someone commits on GitHub directly
    side = tmp_path / "side"
    git(tmp_path, "clone", "-q", str(github_on.bare_path(name)), str(side))
    (side / "HOTFIX.md").write_text("hotfix\n")
    git(side, "add", "-A")
    git(side, "commit", "-q", "-m", "hotfix on github")
    git(side, "push", "-q", "origin", "main")
    theirs = github_on.ref(name, "main")

    r2 = lineage.revise(r1)
    ex2 = (await _export(client, editor, r2.build.id)).json()["export"]
    done = await wait_export(r2.build.id, ex2["id"], editor)
    assert done["status"] == "failed" and done["error"] == service.PUSH_REJECTED
    assert github_on.ref(name, "main") == theirs                  # not overwritten


async def test_repo_deleted_on_github_is_recreated_under_the_same_name(
        client, sign_in_tenant, lineage, github_on, wait_export):
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    ex = (await _export(client, editor, r1.build.id)).json()["export"]
    first = await wait_export(r1.build.id, ex["id"], editor)
    del github_on.repos[first["repo_full_name"]]
    import shutil

    shutil.rmtree(github_on.bare_path(first["repo_full_name"]))
    r2 = lineage.revise(r1)
    ex2 = (await _export(client, editor, r2.build.id)).json()["export"]
    second = await wait_export(r2.build.id, ex2["id"], editor)
    assert second["status"] == "done" and second["repo_full_name"] == first["repo_full_name"]
    assert github_on.ref(first["repo_full_name"], "main") == r2.head


async def test_unexpected_crash_still_ends_the_row(sign_in_tenant, lineage, github_on, monkeypatch):
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    with session_scope() as s:
        eid = service.start_export(s, s.get(Build, r1.build.id), editor.user_id).id

    def boom(*a, **k):
        raise RuntimeError("boom with a secret " + TOKEN)

    monkeypatch.setattr(service, "_resolve_repo", boom)
    assert service.run_export(eid) == "failed"
    with session_scope() as s:
        row = s.get(Export, eid)
        assert (row.status, row.error) == ("failed", "The export failed unexpectedly. Try again.")
        assert row.finished_at is not None
    assert service.run_export(eid) is None        # a finished row never runs again


# ---- GET export ----------------------------------------------------------------------------------------


async def test_get_export_is_lineage_and_tenant_scoped(client, sign_in_tenant, lineage, github_on,
                                                       wait_export):
    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    r2 = lineage.revise(r1)
    other_lineage = lineage.root(title="Other")
    ex = (await _export(client, editor, r1.build.id)).json()["export"]
    await wait_export(r1.build.id, ex["id"], editor)
    viewer = sign_in_tenant("viewer")
    ok = await client.get(f"/api/builds/{r2.build.id}/exports/{ex['id']}", headers=viewer.h)
    assert ok.status_code == 200
    assert set(ok.json()) == {"id", "status", "repo_full_name", "repo_url", "pushed_sha", "error",
                              "created_at", "finished_at"}
    for url in (f"/api/builds/{other_lineage.build.id}/exports/{ex['id']}",
                f"/api/builds/{r1.build.id}/exports/{uuid.uuid4()}",
                f"/api/builds/{r1.build.id}/exports/not-a-uuid"):
        resp = await client.get(url, headers=viewer.h)
        assert resp.status_code == 404, url
    acme = sign_in_tenant("viewer", tenant="acme")
    resp = await client.get(f"/api/builds/{r1.build.id}/exports/{ex['id']}", headers=acme.h)
    assert resp.status_code == 404


def test_github_export_is_off_by_default_in_tests(settings):
    """No token unless a test sets one, so nothing can reach the real GitHub by accident."""
    assert settings.github_token is None and settings.github_available is False


def test_export_rows_survive_a_fresh_engine(sign_in_tenant, lineage, github_on):
    """State survival: a finished export is read back by a new engine (as after a restart)."""
    from code0.db.engine import reset_engine

    editor = sign_in_tenant("editor")
    r1 = lineage.root()
    with session_scope() as s:
        eid = service.start_export(s, s.get(Build, r1.build.id), editor.user_id).id
    assert service.run_export(eid) == "done"
    reset_engine()
    with session_scope() as s:
        row = s.get(Export, eid)
        assert (row.status, row.pushed_sha) == ("done", r1.head)
        count = s.execute(select(func.count()).select_from(Export)).scalar_one()
    assert count == 1


# ---- Round 2 R3-D: every team exports into its own org (the R2 owner-only rule is gone) -----------------


async def test_acme_exports_into_acme_org_and_download_still_works(
        client, zer0_tenant, lineage, zer0_on, fake_github, git_calls, wait_export):
    """Was ``test_acme_export_is_refused_owner_only_and_download_still_works``."""
    zer0_on.connected.update({"smalltech": "smallTechOrg", "acme": "acme-org"})
    acme = zer0_tenant("editor", "acme")
    r1 = lineage.root(tenant="acme")
    resp = await _export(client, acme, r1.build.id)
    assert resp.status_code == 202, resp.text
    done = await wait_export(r1.build.id, resp.json()["export"]["id"], acme)
    name = f"acme-org/item-list-{_root_tail(r1.build.id)}"
    assert done["status"] == "done" and done["repo_full_name"] == name, done
    assert fake_github.ref(name, "refs/heads/main") == r1.head
    assert not any(repo.startswith("smallTechOrg/") for repo in fake_github.repos)
    assert all("ghs_" not in " ".join(c.argv) for c in git_calls)
    detail = await client.get(f"/api/builds/{r1.build.id}", headers=acme.h)
    assert detail.json()["github_available"] is True
    assert detail.json()["download_url"] == f"/api/builds/{r1.build.id}/download.zip"
    zipped = await client.get(detail.json()["download_url"], headers=acme.h)
    assert zipped.status_code == 200 and zipped.headers["content-type"] == "application/zip"
