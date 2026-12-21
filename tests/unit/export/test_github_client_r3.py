"""R3-C required test 8: the R3 additions of ``HttpGitHubClient`` against the fake GitHub."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from code0.export.github import GitHubError, HttpGitHubClient, PullRequest, RepoInfo

FIXTURE_APP = Path(__file__).resolve().parents[2] / "fixtures" / "repo_pyapp"
REPO = "acme-org/greeter"


@pytest.fixture
def gh(fake_github):
    fake_github.seed_repo(REPO, FIXTURE_APP)
    fake_github.git(REPO, "branch", "code0/b_1", "main")
    return fake_github


@pytest.fixture
def client(gh):
    c = HttpGitHubClient(gh.token, gh.url)
    yield c
    c.close()


def test_list_installation_repos_pages_and_stops_on_a_short_page(fake_github, client):
    for i in range(130):
        fake_github.stub_repo(f"acme-org/r{i:03d}")
    repos = client.list_installation_repos()
    assert len(repos) == 131 and all(isinstance(r, RepoInfo) for r in repos)
    pages = [p for m, p, ok in fake_github.requests if p == "/installation/repositories"]
    assert len(pages) == 2                                           # 100 + a short page of 31
    assert len(client.list_installation_repos(max_pages=1)) == 100


def test_repo_info_carries_the_r3_fields(gh, client):
    r = client.get_repo(REPO)
    assert r.id and r.owner == "acme-org" and r.private is True and r.size_kb >= 1
    assert r.archived is False and r.pushed_at and r.default_branch == "main"
    assert r.clone_url == f"{gh.url}/{REPO}.git"


def test_pull_request_create_find_update(gh, client):
    assert client.find_pull_request(REPO, head="acme-org:code0/b_1") is None
    pr = client.create_pull_request(REPO, title="code0: a change", head="code0/b_1", base="main",
                                    body="body", draft=True)
    assert isinstance(pr, PullRequest) and pr.number == 1 and pr.draft is True and pr.state == "open"
    assert pr.head_ref == "code0/b_1" and pr.base_ref == "main" and pr.merged is False
    assert pr.head_sha == gh.ref(REPO, "refs/heads/main") and pr.html_url.endswith("/acme-org/greeter/pull/1")
    found = client.find_pull_request(REPO, head="acme-org:code0/b_1")
    assert found == pr
    gh.close_pull(REPO, 1)
    assert client.find_pull_request(REPO, head="acme-org:code0/b_1").state == "closed"   # state=all
    updated = client.update_pull_request(REPO, 1, body="new body")
    assert updated.number == 1
    assert gh.patches == [(REPO, 1, ["body"])]                       # the PATCH body has no other key
    assert gh.pulls[REPO][0]["body"] == "new body" and gh.pulls[REPO][0]["draft"] is True


def test_create_pull_request_errors(gh, client):
    client.create_pull_request(REPO, title="t", head="code0/b_1", base="main", body="", draft=False)
    with pytest.raises(GitHubError) as e:
        client.create_pull_request(REPO, title="t", head="code0/b_1", base="main", body="", draft=False)
    assert e.value.code == "pr_exists"
    with pytest.raises(GitHubError) as e:
        client.create_pull_request(REPO, title="t", head="code0/b_1", base="gone", body="", draft=False)
    assert e.value.code == "bad_base"
    with pytest.raises(GitHubError) as e:
        client.create_pull_request(REPO, title="t", head="code0/missing", base="main", body="", draft=False)
    assert e.value.code == "unprocessable"
    with pytest.raises(GitHubError) as e:
        client.create_pull_request("acme-org/nope", title="t", head="x", base="main", body="", draft=False)
    assert e.value.code == "not_found"


def test_ci_reads_parse_the_fakes_answers(gh, client):
    sha = gh.ref(REPO, "refs/heads/main")
    gh.add_check(REPO, sha, "tests", "completed", "success")
    gh.add_check(REPO, sha, "lint", "in_progress", None)
    gh.add_status(REPO, sha, "ci/build", "failure", "http://ci.example/1")
    dep = gh.add_deployment(REPO, sha, "preview", "http://preview.example/x", "success")
    assert client.check_runs(REPO, sha) == [
        {"name": "tests", "status": "completed", "conclusion": "success"},
        {"name": "lint", "status": "in_progress", "conclusion": None}]
    assert client.commit_statuses(REPO, sha) == [
        {"context": "ci/build", "state": "failure", "target_url": "http://ci.example/1"}]
    assert client.deployments(REPO, sha) == [
        {"id": dep, "environment": "preview", "production_environment": False}]
    assert client.deployment_statuses(REPO, dep) == [
        {"state": "success", "environment_url": "http://preview.example/x",
         "target_url": "http://preview.example/x"}]
    assert client.check_runs(REPO, "0" * 40) == []


def test_redirects_and_auth_failures(gh):
    c = HttpGitHubClient(gh.token, gh.url)
    gh.redirect_next("http://elsewhere.example/")
    with pytest.raises(GitHubError) as e:
        c.list_installation_repos()
    assert e.value.code == "unavailable"
    gh.fail_next(1, 403)
    with pytest.raises(GitHubError) as e:
        c.check_runs(REPO, "a" * 40)
    assert e.value.code == "unauthorized"
    gh.fail_next(1, 401)
    with pytest.raises(GitHubError) as e:
        c.find_pull_request(REPO, head="acme-org:x")
    assert e.value.code == "unauthorized"
    gh.fail_next(1, 502)
    with pytest.raises(GitHubError) as e:
        c.update_pull_request(REPO, 1, body="b")
    assert e.value.code == "unavailable"
    assert not any("elsewhere" in a for a in gh.seen_auth)
    c.close()


def test_bad_json_and_bad_names_are_clean_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    c = HttpGitHubClient("t", "http://x.test", transport=httpx.MockTransport(handler))
    with pytest.raises(GitHubError) as e:
        c.list_installation_repos()
    assert e.value.code == "unavailable"
    with pytest.raises(GitHubError) as e:
        c.check_runs("no-slash", "abc")
    assert e.value.code == "not_found"


def test_a_token_never_appears_in_the_repr():
    assert "tok123" not in repr(HttpGitHubClient("tok123", "http://x.test"))
