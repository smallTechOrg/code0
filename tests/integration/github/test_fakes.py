"""R3-C required test 9: the extended fake GitHub (org/permission model, smart-HTTP clone and push,
protected branches, push log) and the fake Zer0 exchange's standalone / CLI modes."""

from __future__ import annotations

import base64
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from code0.export.github import HttpGitHubClient

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
APP = FIXTURES / "repo_pyapp"
ACME = "acme-org/greeter"


@pytest.fixture
def gh(fake_github):
    fake_github.seed_repo(ACME, APP)
    fake_github.seed_repo("smallTechOrg/payroll", APP)
    return fake_github


def _fake_mod():
    import sys as _s
    return _s.modules["code0_tests_fake_github"]


def _git(args, token=None, cwd=None, gh=None, check=False):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
                "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@x"})
    if token:
        env.update(HttpGitHubClient(token, gh.url).push_env())
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60,
                          check=check)


def _grant(gh, org, scopes, token):
    gh.grant(token, org, _fake_mod().permissions_for_scopes(scopes))
    return token


def test_a_token_of_another_org_gets_404_on_rest_and_git(gh):
    tok = _grant(gh, "acme-org", ["github:read"], "ghs_acme")
    r = httpx.get(f"{gh.url}/repos/smallTechOrg/payroll", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 404
    assert httpx.get(f"{gh.url}/repos/{ACME}", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    assert _git(["ls-remote", f"{gh.url}/smallTechOrg/payroll.git"], tok, gh=gh).returncode != 0
    assert _git(["ls-remote", f"{gh.url}/{ACME}.git"], tok, gh=gh).returncode == 0
    # the PAT keeps every org
    assert httpx.get(f"{gh.url}/repos/smallTechOrg/payroll",
                     headers={"Authorization": f"Bearer {gh.token}"}).status_code == 200


def test_unknown_tokens_are_401_and_missing_permissions_403(gh):
    assert httpx.get(f"{gh.url}/repos/{ACME}", headers={"Authorization": "Bearer nope"}).status_code == 401
    tok = _grant(gh, "acme-org", ["github:read"], "ghs_read")
    h = {"Authorization": f"Bearer {tok}"}
    r = httpx.post(f"{gh.url}/orgs/acme-org/repos", json={"name": "x"}, headers=h)
    assert r.status_code == 403                                       # needs administration:write
    r = httpx.post(f"{gh.url}/repos/{ACME}/pulls", json={"head": "a", "base": "main"}, headers=h)
    assert r.status_code == 403                                       # needs pull_requests:write
    assert httpx.get(f"{gh.url}/repos/{ACME}/deployments", headers=h).status_code == 403  # read set has none
    tok2 = _grant(gh, "acme-org", ["github:repo.create"], "ghs_create")
    r = httpx.post(f"{gh.url}/orgs/acme-org/repos", json={"name": "fresh"},
                   headers={"Authorization": f"Bearer {tok2}"})
    assert r.status_code == 201 and r.json()["owner"]["login"] == "acme-org"


def test_seed_repo_and_a_smart_http_clone_reproduce_the_fixture(gh, tmp_path):
    tok = _grant(gh, "acme-org", ["github:read"], "ghs_read")
    info = httpx.get(f"{gh.url}/repos/{ACME}", headers={"Authorization": f"Bearer {tok}"}).json()
    assert info["size"] >= 1 and info["archived"] is False and info["default_branch"] == "main"
    out = tmp_path / "clone"
    r = _git(["clone", "--quiet", info["clone_url"], str(out)], tok, gh=gh)
    assert r.returncode == 0, r.stderr
    for f in ("pyproject.toml", "uv.lock", "greet/app.py", "tests/test_app.py", "README.md"):
        assert (out / f).read_bytes() == (APP / f).read_bytes()
    assert _git(["log", "--format=%an <%ae>"], cwd=out).stdout.strip() == "fixture <f@x>"
    assert not any(p[0] == ACME for p in gh.pushes)                   # seeding is not a push


def test_a_read_token_cannot_push_and_nothing_is_logged(gh, tmp_path):
    tok = _grant(gh, "acme-org", ["github:read"], "ghs_read")
    out = tmp_path / "c"
    assert _git(["clone", "--quiet", f"{gh.url}/{ACME}.git", str(out)], tok, gh=gh).returncode == 0
    _git(["checkout", "-q", "-b", "code0/b_1"], cwd=out, check=True)
    (out / "x.txt").write_text("x")
    _git(["add", "-A"], cwd=out, check=True)
    _git(["commit", "-q", "-m", "x"], cwd=out, check=True)
    r = _git(["push", f"{gh.url}/{ACME}.git", "code0/b_1:refs/heads/code0/b_1"], tok, cwd=out, gh=gh)
    assert r.returncode != 0 and "403" in r.stderr
    assert gh.pushes == [] and gh.ref(ACME, "refs/heads/code0/b_1") is None


def test_a_write_token_pushes_a_branch_and_the_log_records_it(gh, tmp_path):
    tok = _grant(gh, "acme-org", ["github:code.write"], "ghs_write")
    out = tmp_path / "c"
    _git(["clone", "--quiet", f"{gh.url}/{ACME}.git", str(out)], tok, gh=gh, check=True)
    _git(["checkout", "-q", "-b", "code0/b_1"], cwd=out, check=True)
    (out / "x.txt").write_text("x")
    _git(["add", "-A"], cwd=out, check=True)
    _git(["commit", "-q", "-m", "x"], cwd=out, check=True)
    head = _git(["rev-parse", "HEAD"], cwd=out).stdout.strip()
    r = _git(["push", "--porcelain", f"{gh.url}/{ACME}.git", "HEAD:refs/heads/code0/b_1"], tok,
             cwd=out, gh=gh)
    assert r.returncode == 0, r.stderr
    assert gh.ref(ACME, "refs/heads/code0/b_1") == head
    assert gh.pushes == [(ACME, "refs/heads/code0/b_1", "0" * 40, head, "acme-org")]
    assert gh.pushes_full[0][5] is True


def test_a_push_to_the_protected_default_branch_is_refused_and_logged(gh, tmp_path):
    tok = _grant(gh, "acme-org", ["github:code.write"], "ghs_write")
    out = tmp_path / "c"
    _git(["clone", "--quiet", f"{gh.url}/{ACME}.git", str(out)], tok, gh=gh, check=True)
    before = gh.ref(ACME, "refs/heads/main")
    (out / "y.txt").write_text("y")
    _git(["add", "-A"], cwd=out, check=True)
    _git(["commit", "-q", "-m", "y"], cwd=out, check=True)
    r = _git(["push", f"{gh.url}/{ACME}.git", "HEAD:refs/heads/main"], tok, cwd=out, gh=gh)
    assert r.returncode != 0 and "protected branch" in r.stderr
    assert gh.ref(ACME, "refs/heads/main") == before
    assert [(p[0], p[1]) for p in gh.pushes] == [(ACME, "refs/heads/main")]
    assert gh.pushes_full[0][5] is False
    gh.protect(ACME, "release")                                      # an explicit list replaces the default
    r = _git(["push", f"{gh.url}/{ACME}.git", "HEAD:refs/heads/main"], tok, cwd=out, gh=gh)
    assert r.returncode == 0, r.stderr


def test_a_fresh_repo_accepts_its_first_push_to_main(gh, tmp_path):
    gh.grant("ghs_admin", "acme-org", _fake_mod().permissions_for_scopes(
        ["github:repo.create", "github:code.write"]))
    r = httpx.post(f"{gh.url}/orgs/acme-org/repos", json={"name": "fresh", "private": True},
                   headers={"Authorization": "Bearer ghs_admin"})
    assert r.status_code == 201 and r.json()["size"] == 0             # empty
    src = tmp_path / "s"
    src.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=src, check=True)
    (src / "a").write_text("a")
    _git(["add", "-A"], cwd=src, check=True)
    _git(["commit", "-q", "-m", "a"], cwd=src, check=True)
    r = _git(["push", f"{gh.url}/acme-org/fresh.git", "main:refs/heads/main"], "ghs_admin", cwd=src, gh=gh)
    assert r.returncode == 0, r.stderr
    assert httpx.get(f"{gh.url}/repos/acme-org/fresh",
                     headers={"Authorization": "Bearer ghs_admin"}).json()["size"] >= 1


def test_installation_repositories_are_the_tokens_org(gh):
    tok = _grant(gh, "acme-org", ["github:read"], "ghs_read")
    body = httpx.get(f"{gh.url}/installation/repositories", params={"per_page": 100},
                     headers={"Authorization": f"Bearer {tok}"}).json()
    assert [r["full_name"] for r in body["repositories"]] == [ACME] and body["total_count"] == 1
    all_ = httpx.get(f"{gh.url}/installation/repositories",
                     headers={"Authorization": f"Bearer {gh.token}"}).json()
    assert all_["total_count"] == 2


def test_archived_repos_refuse_pushes(gh, tmp_path):
    gh.seed_repo("acme-org/old", APP, archived=True)
    tok = _grant(gh, "acme-org", ["github:code.write"], "ghs_write")
    out = tmp_path / "c"
    _git(["clone", "--quiet", f"{gh.url}/acme-org/old.git", str(out)], tok, gh=gh, check=True)
    _git(["checkout", "-q", "-b", "b"], cwd=out, check=True)
    (out / "z").write_text("z")
    _git(["add", "-A"], cwd=out, check=True)
    _git(["commit", "-q", "-m", "z"], cwd=out, check=True)
    r = _git(["push", f"{gh.url}/acme-org/old.git", "b:refs/heads/b"], tok, cwd=out, gh=gh)
    assert r.returncode != 0


def test_admin_tokens_endpoint_is_loopback_only_and_validated(gh):
    r = httpx.post(f"{gh.url}/_fake/tokens", json={"token": "ghs_new", "org": "acme-org",
                                                    "permissions": {"metadata": "read"}})
    assert r.status_code == 204
    assert httpx.get(f"{gh.url}/repos/{ACME}", headers={"Authorization": "Bearer ghs_new"}).status_code == 200
    assert httpx.post(f"{gh.url}/_fake/tokens", json={"org": "x"}).status_code == 400
    assert httpx.get(f"{gh.url}/_fake/tokens").status_code == 404


def _spawn(args):
    p = subprocess.Popen([sys.executable, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = p.stdout.readline().strip()
    return p, line.split("=", 1)[1]


def test_the_cli_processes_work_together(tmp_path):
    """fake_zer0_exchange.py (its own process) registers its tokens with fake_github.py (another)."""
    procs = []
    try:
        gp, gh_url = _spawn([str(FIXTURES / "fake_github.py"), "--port", "0", "--token", "ghp_cli",
                             "--root", str(tmp_path / "gh"), "--seed", f"{ACME}={APP}"])
        procs.append(gp)
        zp, z_url = _spawn([str(FIXTURES / "fake_zer0_exchange.py"), "--port", "0", "--client-secret", "S3cret",
                            "--github-url", gh_url, "--connect", "acme=acme-org"])
        procs.append(zp)
        assert gh_url.startswith("http://127.0.0.1:") and z_url.startswith("http://127.0.0.1:")
        disc = httpx.get(f"{z_url}/.well-known/openid-configuration").json()
        assert disc["token_endpoint"] == f"{z_url}/oauth2/token"
        assert set(disc) >= {"issuer", "token_endpoint", "jwks_uri", "authorization_endpoint"}
        assert httpx.get(disc["jwks_uri"]).json() == {"keys": []}
        basic = base64.b64encode(b"code0:S3cret").decode()
        r = httpx.post(disc["token_endpoint"], headers={"Authorization": f"Basic {basic}"}, data={
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token": "dev:acme:dev:me@acme.example",
            "subject_token_type": "urn:zer0:params:oauth:token-type:delegation",
            "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
            "audience": "github", "scope": "github:read"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["github_account"] == "acme-org" and body["token_type"] == "Bearer"
        ok = httpx.get(f"{gh_url}/repos/{ACME}", headers={"Authorization": f"Bearer {body['access_token']}"})
        assert ok.status_code == 200
        other = httpx.get(f"{gh_url}/repos/smallTechOrg/x", headers={"Authorization": f"Bearer {body['access_token']}"})
        assert other.status_code == 404
        wrong = httpx.post(disc["token_endpoint"], headers={"Authorization": "Basic " + base64.b64encode(b"code0:bad").decode()},
                           data={"grant_type": "authorization_code"})
        assert wrong.status_code == 401 and wrong.json()["error"] == "invalid_client"
        auth_code = httpx.post(disc["token_endpoint"], headers={"Authorization": f"Basic {basic}"},
                               data={"grant_type": "authorization_code", "code": "x"})
        assert auth_code.status_code == 400 and auth_code.json()["error"] == "unsupported_grant_type"
    finally:
        for p in procs:
            p.terminate()
            p.wait(timeout=10)
