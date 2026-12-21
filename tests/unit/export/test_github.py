"""Slice 4E — ``HttpGitHubClient`` against ``httpx.MockTransport`` (request shapes, error mapping,
no redirects, timeouts) and the git env it hands out."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from code0.export.github import (
    GitHubClient,
    GitHubError,
    HttpGitHubClient,
    RepoInfo,
    basic_auth_header,
    git_config_env,
    git_config_pairs,
    git_origin_for,
)

TOKEN = "github_pat_UNIT_sentinel_0123456789"
REPO = {"full_name": "smallTechOrg/lunch-abc", "html_url": "https://github.com/smallTechOrg/lunch-abc",
        "clone_url": "https://github.com/smallTechOrg/lunch-abc.git", "default_branch": "main",
        "private": True}


def _client(handler, api_url="https://api.github.com"):
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    c = HttpGitHubClient(TOKEN, api_url, transport=httpx.MockTransport(wrapped))
    return c, seen


def test_create_repo_request_and_result():
    c, seen = _client(lambda r: httpx.Response(201, json=REPO))
    info = c.create_repo("smallTechOrg", "lunch-abc", private=True, description="Lunch — built by code0")
    assert (info.full_name, info.html_url, info.clone_url, info.default_branch) == (
        "smallTechOrg/lunch-abc", REPO["html_url"], REPO["clone_url"], "main")
    assert info.owner == "smallTechOrg"
    (req,) = seen
    assert req.method == "POST" and str(req.url) == "https://api.github.com/orgs/smallTechOrg/repos"
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert req.headers["accept"] == "application/vnd.github+json"
    body = json.loads(req.content)
    assert body["name"] == "lunch-abc" and body["private"] is True and body["auto_init"] is False
    assert body["description"] == "Lunch — built by code0"
    assert isinstance(c, GitHubClient)


@pytest.mark.parametrize("status,body,code", [
    (422, {"message": "Repository creation failed.",
           "errors": [{"resource": "Repository", "field": "name",
                       "message": "name already exists on this account"}]}, "name_taken"),
    (422, {"message": "Validation Failed", "errors": [{"message": "name is invalid"}]}, "unavailable"),
    (401, {"message": "Bad credentials"}, "unauthorized"),
    (403, {"message": "Resource not accessible by personal access token"}, "unauthorized"),
    (404, {"message": "Not Found"}, "not_found"),
    (500, {"message": "oops"}, "unavailable"),
    (502, None, "unavailable"),
    (429, {"message": "rate limited"}, "unavailable"),
])
def test_create_repo_error_mapping(status, body, code):
    c, _ = _client(lambda r: httpx.Response(status, json=body) if body is not None
                   else httpx.Response(status, text="<html>bad gateway</html>"))
    with pytest.raises(GitHubError) as ei:
        c.create_repo("smallTechOrg", "x", private=True, description="d")
    assert ei.value.code == code
    assert TOKEN not in str(ei.value) and TOKEN not in ei.value.message


def test_redirect_is_never_followed():
    calls = []

    def handler(r):
        calls.append(str(r.url))
        return httpx.Response(307, headers={"Location": "https://evil.example/steal"})

    c, _ = _client(handler)
    with pytest.raises(GitHubError) as ei:
        c.create_repo("smallTechOrg", "x", private=True, description="d")
    assert ei.value.code == "unavailable"
    assert calls == ["https://api.github.com/orgs/smallTechOrg/repos"]   # one request, no follow


def test_transport_errors_and_timeouts_are_unavailable():
    def handler(r):
        raise httpx.ReadTimeout("slow", request=r)

    c, _ = _client(handler)
    with pytest.raises(GitHubError) as ei:
        c.get_repo("smallTechOrg/x")
    assert ei.value.code == "unavailable"

    def refuse(r):
        raise httpx.ConnectError("refused", request=r)

    c, _ = _client(refuse)
    with pytest.raises(GitHubError):
        c.create_repo("o", "n", private=True, description="")


def test_client_has_timeouts_and_no_redirects_or_proxy_env():
    c = HttpGitHubClient(TOKEN)
    try:
        assert c._http.follow_redirects is False
        assert c._http.timeout.read is not None and c._http.timeout.connect is not None
        assert c._http.timeout.read <= 30
        assert c._http._trust_env is False
    finally:
        c.close()


def test_get_repo():
    c, seen = _client(lambda r: httpx.Response(200, json=REPO) if r.url.path.endswith("/lunch-abc")
                      else httpx.Response(404, json={"message": "Not Found"}))
    assert c.get_repo("smallTechOrg/lunch-abc").full_name == "smallTechOrg/lunch-abc"
    assert c.get_repo("smallTechOrg/missing") is None
    assert c.get_repo("no-slash") is None
    assert [str(r.url) for r in seen] == ["https://api.github.com/repos/smallTechOrg/lunch-abc",
                                          "https://api.github.com/repos/smallTechOrg/missing"]


def test_unreadable_repo_json_is_unavailable():
    c, _ = _client(lambda r: httpx.Response(201, json={"name": "x"}))
    with pytest.raises(GitHubError) as ei:
        c.create_repo("o", "x", private=True, description="")
    assert ei.value.code == "unavailable"


def test_push_env_carries_the_token_only_as_a_scoped_extraheader():
    c = HttpGitHubClient(TOKEN)
    env = c.push_env()
    pairs = git_config_pairs(env)
    assert env["GIT_CONFIG_COUNT"] == str(len(pairs))
    assert ("credential.helper", "") in pairs and ("http.followRedirects", "false") in pairs
    header = dict(pairs)["http.https://github.com/.extraHeader"]
    raw = base64.b64decode(header.removeprefix("Authorization: Basic ")).decode()
    assert raw == f"x-access-token:{TOKEN}"
    secret_keys = [k for k, v in env.items()
                   if TOKEN in v or base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode() in v]
    assert len(secret_keys) == 1 and secret_keys[0].startswith("GIT_CONFIG_VALUE_")
    assert TOKEN not in repr(c) and "api.github.com" in repr(c)


@pytest.mark.parametrize("api,origin", [
    ("https://api.github.com", "https://github.com/"),
    ("https://api.github.com/", "https://github.com/"),
    ("https://ghe.example.com/api/v3", "https://ghe.example.com/"),
    ("http://127.0.0.1:5555", "http://127.0.0.1:5555/"),
])
def test_git_origin_for(api, origin):
    assert git_origin_for(api) == origin


def test_git_config_env_roundtrip_and_header():
    env = git_config_env([("a.b", "1"), ("c.d", "")])
    assert env == {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "1",
                   "GIT_CONFIG_KEY_1": "c.d", "GIT_CONFIG_VALUE_1": ""}
    assert git_config_pairs(env) == [("a.b", "1"), ("c.d", "")]
    assert git_config_pairs({"GIT_CONFIG_COUNT": "x"}) == []
    assert git_config_pairs({}) == []
    assert basic_auth_header("t") == "Authorization: Basic " + base64.b64encode(b"x-access-token:t").decode()


def test_empty_token_is_refused():
    with pytest.raises(ValueError):
        HttpGitHubClient("")
