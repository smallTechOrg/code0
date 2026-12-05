"""GitHub behind one small interface (spec/architecture.md → Interfaces "export/github.py", → "GitHub
export and download").

``GitHubClient`` is what the export job needs: create a repo in an org, read a repo, and the git env
that carries the push credential. ``HttpGitHubClient`` is the httpx implementation over the REST API
with a fine-grained token (``CODE0_GITHUB_TOKEN``).

Token handling (the hard rule — the token never appears on an argv, in a URL, in logs, in the DB or in
an API response):

- REST calls send it only as the ``Authorization`` header; the client has fixed timeouts, ignores
  proxy env (``trust_env=False``) and **never follows redirects** (a 3xx is "GitHub is unavailable"),
  so the header can't be replayed to another host.
- ``push_env()`` returns ``GIT_CONFIG_COUNT`` / ``GIT_CONFIG_KEY_n`` / ``GIT_CONFIG_VALUE_n`` entries:
  ``http.<git origin>/.extraHeader = Authorization: Basic base64(x-access-token:<token>)`` — scoped to
  the GitHub git host only — plus ``http.followRedirects=false`` and an empty ``credential.helper``.
  git reads them from its environment; nothing reaches a command line or a remote URL.
- ``repr()`` of the client never shows the token.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote, urlsplit

import httpx

from code0.logging import get_logger

log = get_logger("code0.export.github")

API_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
USER_AGENT = "code0-export"


@dataclass(frozen=True)
class RepoInfo:
    full_name: str
    html_url: str
    clone_url: str
    default_branch: str


class GitHubError(Exception):
    """``code``: ``name_taken`` | ``unauthorized`` | ``not_found`` | ``unavailable``. The message is
    a plain sentence with no token and no response body."""

    CODES = ("name_taken", "unauthorized", "not_found", "unavailable")

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


@runtime_checkable
class GitHubClient(Protocol):
    def create_repo(self, org: str, name: str, *, private: bool, description: str) -> RepoInfo: ...
    def get_repo(self, full_name: str) -> RepoInfo | None: ...
    def push_env(self) -> dict[str, str]: ...   # git env carrying auth (GIT_CONFIG_*), never argv/URL


# ---- git env config (GIT_CONFIG_COUNT / KEY_n / VALUE_n) --------------------------------------------


def git_config_env(pairs: list[tuple[str, str]]) -> dict[str, str]:
    """``[(key, value), …]`` → the ``GIT_CONFIG_*`` env entries git (≥ 2.31) reads as config."""
    env = {"GIT_CONFIG_COUNT": str(len(pairs))}
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def git_config_pairs(env: dict[str, str]) -> list[tuple[str, str]]:
    """The inverse of ``git_config_env`` (unknown/malformed entries are ignored)."""
    try:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        return []
    out = []
    for i in range(max(0, count)):
        key = env.get(f"GIT_CONFIG_KEY_{i}")
        if key is not None:
            out.append((key, env.get(f"GIT_CONFIG_VALUE_{i}", "")))
    return out


def basic_auth_header(token: str) -> str:
    """The git-over-HTTPS header GitHub accepts for a PAT / installation token."""
    raw = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    return f"Authorization: Basic {raw}"


def git_origin_for(api_url: str) -> str:
    """The git host prefix for an API base URL: ``https://api.github.com`` → ``https://github.com/``;
    GitHub Enterprise / the test fake (``https://ghe.example/api/v3``, ``http://127.0.0.1:P``) → the
    API's own origin."""
    parts = urlsplit(api_url.strip())
    host = parts.netloc
    if host.lower() == "api.github.com":
        host = "github.com"
    return f"{parts.scheme}://{host}/"


# ---- HTTP client ----------------------------------------------------------------------------------------


def _repo_info(data: Any) -> RepoInfo:
    if not isinstance(data, dict):
        raise GitHubError("unavailable", "GitHub sent an answer code0 couldn't read.")
    try:
        return RepoInfo(full_name=str(data["full_name"]), html_url=str(data["html_url"]),
                        clone_url=str(data["clone_url"]),
                        default_branch=str(data.get("default_branch") or "main"))
    except KeyError:
        raise GitHubError("unavailable", "GitHub sent an answer code0 couldn't read.") from None


def _name_taken(resp: httpx.Response) -> bool:
    try:
        body = resp.json()
    except ValueError:
        return False
    errors = body.get("errors") if isinstance(body, dict) else None
    for err in errors or []:
        if isinstance(err, dict) and "already exists" in str(err.get("message", "")).lower():
            return True
    return "already exists" in str((body or {}).get("message", "")).lower() if isinstance(body, dict) \
        else False


class HttpGitHubClient:
    """``GitHubClient`` over GitHub's REST API (httpx; timeouts; no redirects; no proxy env)."""

    def __init__(self, token: str, api_url: str = "https://api.github.com", *,
                 timeout: httpx.Timeout | float = API_TIMEOUT,
                 transport: httpx.BaseTransport | None = None):
        if not token:
            raise ValueError("a GitHub token is required")
        self._token = token
        self.api_url = api_url.rstrip("/")
        self.git_origin = git_origin_for(self.api_url)
        self._http = httpx.Client(
            base_url=self.api_url, timeout=timeout, follow_redirects=False, trust_env=False,
            transport=transport,
            headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT,
                     "X-GitHub-Api-Version": "2022-11-28"})

    def __repr__(self) -> str:   # never the token
        return f"HttpGitHubClient(api_url={self.api_url!r})"

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            resp = self._http.request(method, path,
                                      headers={"Authorization": f"Bearer {self._token}"}, **kw)
        except httpx.HTTPError as exc:
            log.warning("github_request_failed", extra={"method": method, "path": path,
                                                        "error": type(exc).__name__})
            raise GitHubError("unavailable", "GitHub is unavailable, try again.") from None
        log.info("github_request", extra={"method": method, "path": path,
                                          "status": resp.status_code})
        if 300 <= resp.status_code < 400:   # never follow: the Authorization header must not travel
            raise GitHubError("unavailable", "GitHub is unavailable, try again.")
        if resp.status_code in (401, 403):
            raise GitHubError("unauthorized", "GitHub refused the token.")
        if resp.status_code >= 500 or resp.status_code == 429:
            raise GitHubError("unavailable", "GitHub is unavailable, try again.")
        return resp

    def create_repo(self, org: str, name: str, *, private: bool, description: str) -> RepoInfo:
        resp = self._request("POST", f"/orgs/{quote(org, safe='')}/repos",
                             json={"name": name, "private": bool(private),
                                   "description": description[:350], "auto_init": False,
                                   "has_issues": True, "has_wiki": False})
        if resp.status_code == 201:
            return _repo_info(resp.json())
        if resp.status_code == 422 and _name_taken(resp):
            raise GitHubError("name_taken", f"A repo named {org}/{name} already exists on GitHub.")
        if resp.status_code == 404:
            raise GitHubError("not_found",
                              f"GitHub organisation {org} wasn't found or the token can't reach it.")
        raise GitHubError("unavailable", "GitHub didn't create the repo, try again.")

    def get_repo(self, full_name: str) -> RepoInfo | None:
        owner, _, name = full_name.partition("/")
        if not owner or not name:
            return None
        resp = self._request("GET", f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}")
        if resp.status_code == 404:
            return None
        if resp.status_code == 200:
            return _repo_info(resp.json())
        raise GitHubError("unavailable", "GitHub is unavailable, try again.")

    def push_env(self) -> dict[str, str]:
        return git_config_env([
            ("credential.helper", ""),
            ("http.followRedirects", "false"),
            (f"http.{self.git_origin}.extraHeader", basic_auth_header(self._token)),
        ])


__all__ = ["RepoInfo", "GitHubError", "GitHubClient", "HttpGitHubClient", "git_config_env",
           "git_config_pairs", "basic_auth_header", "git_origin_for"]
