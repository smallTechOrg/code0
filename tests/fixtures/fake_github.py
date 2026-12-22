"""A local fake GitHub for tests (slice 4E, extended in R3-C): the REST calls code0 uses plus real git
smart-HTTP clone and push over bare repos, on one ``127.0.0.1`` port. Never talks to the network.

Tokens (``Authorization: Bearer|token <token>`` for REST, ``Basic base64("x-access-token:<token>")`` for
git; unknown -> 401): the constructor's PAT (``token``) keeps **all orgs and all permissions**;
``grant(token, org, permissions)`` registers an installation-style token limited to one org and to
``permissions`` (``{"contents": "write", "pull_requests": "write", ...}``; ``"read"`` < ``"write"``). Like
GitHub: a token of another org gets **404** on that org's REST paths and git (never 403), and a missing
permission is **403**. ``POST /_fake/tokens {token, org, permissions}`` (127.0.0.1 only, no auth) does the
same for a fake Zer0 exchange running in another process. ``permissions_for_scopes`` is Zer0's scope
mapping (``github:read`` ... ``github:repo.create``).

REST:
- ``POST /orgs/<org>/repos`` ``{name, private, description}`` (administration:write) -> 201 repo JSON; an
  existing name -> 422 "name already exists on this account"; an unknown org -> 404.
- ``GET /repos/<owner>/<name>`` (metadata:read) -> repo JSON ``{id, full_name, name, owner: {login},
  private, description, archived, size (KB of the bare repo: 0 when empty, min 1 otherwise), pushed_at,
  html_url, clone_url, default_branch}`` / 404.
- ``GET /installation/repositories?per_page&page`` -> ``{total_count, repositories}`` of the token's org
  (every repo for the PAT).
- ``POST|GET /repos/<o>/<n>/pulls``, ``GET|PATCH .../pulls/<number>`` (pull_requests): create validates
  head and base branches (422), a second open PR for the same head -> 422 "A pull request already exists";
  list filters ``head=<owner>:<branch>`` and ``state``. ``patches`` records the key set of every PATCH.
- ``GET .../commits/<sha>/check-runs`` (checks), ``.../commits/<sha>/status`` (statuses),
  ``.../deployments?sha=`` and ``.../deployments/<id>/statuses`` (deployments), fed by the knobs
  ``add_check``, ``add_status``, ``add_deployment``.

git (served by the real ``git http-backend`` over ``root/<owner>/<name>.git``; real semantics): clone
(``git-upload-pack``) needs contents:read, push (``git-receive-pack``) contents:write (else 403); a push to
an archived repo is 403. A ``pre-receive`` hook writes every pushed ref update to the **push log**
(``pushes`` -> ``[(repo, ref, old, new, token_org)]``; ``pushes_full`` adds ``accepted``) and refuses a ref
in ``protected[repo]`` (default for a ``seed_repo`` repo: its default branch) with "protected branch".

Knobs/assertions: ``orgs`` (known orgs; default ``{"smallTechOrg"}``), ``seed_repo(full_name, source_dir,
default_branch="main", archived=False)`` (one commit by "fixture <f@x>" of the directory's files),
``stub_repo`` (a listing-only repo, no git), ``take(full_name)`` (pre-create a repo so the name is taken),
``protect``, ``set_size``, ``fail_next(n, status)``, ``redirect_next(location)``, ``requests`` --
``(method, path, auth_ok)`` for REST and git (never header values or bodies), ``created`` -- the create
bodies, ``seen_auth`` -- every Authorization header value received, ``ref(full_name, ref)`` -> sha or None,
``bare_path(full_name)``, ``pulls`` (repo -> list of PR dicts), ``close_pull``.

Command line: ``python tests/fixtures/fake_github.py --port 0 --token T --root DIR [--org O]
[--seed owner/name=DIR]`` prints ``FAKE_GITHUB_URL=http://127.0.0.1:<port>`` and serves until killed;
point ``CODE0_GITHUB_API_URL`` at that URL.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

_GIT_PATH = re.compile(r"^/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)\.git(/.*)$")
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
GIT_ENV_BASE = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
FIXTURE_AUTHOR = {"GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "f@x",
                  "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "f@x"}
ZEROS = "0" * 40

_READ_SET = {"metadata": "read", "contents": "read", "issues": "read", "pull_requests": "read",
             "checks": "read", "statuses": "read"}
# Zer0's scope -> GitHub App permission mapping (spec/architecture.md -> "The Zer0 contract")
SCOPE_PERMISSIONS = {
    "github:read": dict(_READ_SET),
    "github:write": {**_READ_SET, "issues": "write", "pull_requests": "write"},
    "github:code.write": {**_READ_SET, "contents": "write", "pull_requests": "write",
                          "deployments": "read"},
    "github:repo.create": {**_READ_SET, "administration": "write"},
}

_HOOK = """#!/bin/sh
# fake GitHub pre-receive: log every ref update, refuse protected refs
while read old new ref; do
  status=ok
  case ":$FAKE_GH_PROTECTED:" in
    *":$ref:"*) status=refused ;;
  esac
  printf '%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n' "$FAKE_GH_REPO" "$ref" "$old" "$new" "$FAKE_GH_ORG" "$status" >> "$FAKE_GH_LOG"
  if [ "$status" = refused ]; then
    echo "remote: error: protected branch $ref" >&2
    exit 1
  fi
done
exit 0
"""


def permissions_for_scopes(scopes) -> dict[str, str]:
    """The union of the GitHub permissions Zer0 grants for ``scopes`` (write beats read)."""
    out: dict[str, str] = {}
    for scope in scopes:
        for perm, level in SCOPE_PERMISSIONS.get(scope, {}).items():
            if out.get(perm) != "write":
                out[perm] = level
    return out


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git(*args: str, cwd: str | Path | None = None, env: dict[str, str] | None = None) -> str:
    base = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **GIT_ENV_BASE}
    return subprocess.run(["git", *args], cwd=cwd, env={**base, **(env or {})}, check=True,
                          capture_output=True, text=True, timeout=60).stdout.strip()


class FakeGitHub:
    @property
    def token(self) -> str:
        return self._pat

    @token.setter
    def token(self, value: str) -> None:
        """Re-keys the PAT (a test makes the fake refuse the configured token by changing it)."""
        self.tokens[value] = self.tokens.pop(self._pat, {"org": None, "permissions": None})
        self._pat = value

    def __init__(self, token: str = "ghp_fake_token", root: str | Path | None = None,
                 host: str = "127.0.0.1", port: int = 0) -> None:
        self._pat = token
        self._tmp = None if root else tempfile.TemporaryDirectory(prefix="fake-github-")
        self.root = Path(root or self._tmp.name)
        self.root.mkdir(parents=True, exist_ok=True)
        self.orgs: set[str] = {"smallTechOrg"}
        self.repos: dict[str, dict] = {}         # full_name -> repo json (static part)
        self.tokens: dict[str, dict] = {token: {"org": None, "permissions": None}}   # PAT: everything
        self.protected: dict[str, set[str]] = {}  # full_name -> refs (explicit); seeded repos default
        self.pulls: dict[str, list[dict]] = {}
        self.patches: list[tuple[str, int, list[str]]] = []   # (repo, number, sorted body keys)
        self.checks: dict[tuple[str, str], list[dict]] = {}
        self.statuses: dict[tuple[str, str], list[dict]] = {}
        self.deployment_rows: dict[str, list[dict]] = {}
        self.sizes: dict[str, int] = {}
        self.requests: list[tuple[str, str, bool]] = []
        self.created: list[dict] = []
        self.seen_auth: list[str] = []
        self._fail: list[int] = []
        self._redirect: list[str] = []
        self._next_id = 1000
        self._lock = threading.Lock()
        self._log_path = self.root / "_pushlog.tsv"
        self._host, self._port = host, port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---- lifecycle ------------------------------------------------------------------------------------
    @property
    def url(self) -> str:
        assert self._server is not None, "start() first"
        return f"http://{self._host}:{self._server.server_address[1]}"

    def start(self) -> FakeGitHub:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):   # quiet
                pass

            def do_GET(self):
                fake._handle(self, "GET")

            def do_POST(self):
                fake._handle(self, "POST")

            def do_PUT(self):
                fake._handle(self, "PUT")

            def do_PATCH(self):
                fake._handle(self, "PATCH")

            def do_DELETE(self):
                fake._handle(self, "DELETE")

        self._server = ThreadingHTTPServer((self._host, self._port), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None

    # ---- tokens ---------------------------------------------------------------------------------------
    def grant(self, token: str, org: str | None, permissions: dict[str, str] | None = None) -> None:
        """Register ``token`` for one org with ``permissions`` (``None`` = everything)."""
        with self._lock:
            self.tokens[token] = {"org": org,
                                  "permissions": None if permissions is None else dict(permissions)}
            if org:
                self.orgs.add(org)

    def revoke(self, token: str) -> None:
        with self._lock:
            self.tokens.pop(token, None)

    # ---- knobs ----------------------------------------------------------------------------------------
    def fail_next(self, n: int = 1, status: int = 500) -> None:
        with self._lock:
            self._fail.extend([status] * n)

    def redirect_next(self, location: str) -> None:
        with self._lock:
            self._redirect.append(location)

    def take(self, full_name: str) -> dict:
        owner, name = full_name.split("/", 1)
        return self._create(owner, name, private=True, description="taken")

    def stub_repo(self, full_name: str, *, archived: bool = False, pushed_at: str | None = None,
                  private: bool = True, description: str = "") -> dict:
        """A repository that only exists for listing (no git repo behind it; ``size`` 0)."""
        owner, name = full_name.split("/", 1)
        return self._register(owner, name, private=private, description=description,
                              archived=archived, pushed_at=pushed_at)

    def seed_repo(self, full_name: str, source_dir: str | Path, default_branch: str = "main",
                  archived: bool = False) -> dict:
        """Create ``full_name`` with one commit by "fixture <f@x>" holding ``source_dir``'s files; its
        default branch is protected against pushes."""
        owner, name = full_name.split("/", 1)
        self.orgs.add(owner)
        repo = self._create(owner, name, private=True, description="", default_branch=default_branch,
                            archived=archived)
        work = Path(tempfile.mkdtemp(prefix="fake-github-seed-"))
        try:
            shutil.copytree(source_dir, work / "src", ignore=shutil.ignore_patterns(
                ".git", "__pycache__", ".venv", ".pytest_cache", "*.pyc"))
            src = work / "src"
            _git("init", "--quiet", "-b", default_branch, str(src))
            _git("add", "-A", cwd=src)
            _git("commit", "--quiet", "-m", "initial commit", cwd=src, env=FIXTURE_AUTHOR)
            _git("push", "--quiet", str(self.bare_path(full_name)),
                 f"{default_branch}:refs/heads/{default_branch}", cwd=src)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        with self._lock:
            repo["seeded"] = True
            repo["pushed_at"] = _now_iso()
        return repo

    def protect(self, full_name: str, *refs: str) -> None:
        """Protect these refs (``main`` or ``refs/heads/main``) in ``full_name`` (replaces the default)."""
        self.protected[full_name] = {r if r.startswith("refs/") else f"refs/heads/{r}" for r in refs}

    def set_size(self, full_name: str, kb: int) -> None:
        self.sizes[full_name] = kb

    def close_pull(self, full_name: str, number: int, *, merged: bool = False) -> None:
        for pr in self.pulls.get(full_name, []):
            if pr["number"] == number:
                pr["state"] = "closed"
                pr["merged"] = merged

    def add_check(self, repo: str, sha: str, name: str, status: str = "completed",
                  conclusion: str | None = "success") -> None:
        self.checks.setdefault((repo, sha), []).append(
            {"name": name, "status": status, "conclusion": conclusion})

    def add_status(self, repo: str, sha: str, context: str, state: str = "success",
                   target_url: str | None = None) -> None:
        self.statuses.setdefault((repo, sha), []).append(
            {"context": context, "state": state, "target_url": target_url})

    def add_deployment(self, repo: str, sha: str, environment: str, url: str | None,
                       state: str = "success", production: bool = False) -> int:
        with self._lock:
            self._next_id += 1
            dep = {"id": self._next_id, "sha": sha, "environment": environment,
                   "production_environment": production,
                   "statuses": [{"state": state, "environment_url": url, "target_url": url}]}
            self.deployment_rows.setdefault(repo, []).append(dep)
            return dep["id"]

    def bare_path(self, full_name: str) -> Path:
        owner, name = full_name.split("/", 1)
        return self.root / owner / f"{name}.git"

    def ref(self, full_name: str, ref: str) -> str | None:
        path = self.bare_path(full_name)
        if not path.exists():
            return None
        try:
            return _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=path) or None
        except subprocess.CalledProcessError:
            return None

    def git(self, full_name: str, *args: str) -> str:
        return _git(*args, cwd=self.bare_path(full_name))

    @property
    def pushes_full(self) -> list[tuple[str, str, str, str, str | None, bool]]:
        """``(repo, ref, old, new, token_org, accepted)`` for every ref update a push attempted."""
        if not self._log_path.exists():
            return []
        out = []
        for line in self._log_path.read_text().splitlines():
            parts = line.split("\t")
            if len(parts) == 6:
                out.append((parts[0], parts[1], parts[2], parts[3], parts[4] or None, parts[5] == "ok"))
        return out

    @property
    def pushes(self) -> list[tuple[str, str, str, str, str | None]]:
        """The push log: ``(repo, ref, old, new, token_org)`` per pushed ref update (refused ones too)."""
        return [p[:5] for p in self.pushes_full]

    # ---- internals ------------------------------------------------------------------------------------
    def _register(self, owner: str, name: str, *, private: bool, description: str,
                  default_branch: str = "main", archived: bool = False,
                  pushed_at: str | None = None) -> dict:
        with self._lock:
            self._next_id += 1
            repo = {"id": self._next_id, "full_name": f"{owner}/{name}", "name": name,
                    "private": private, "description": description, "archived": archived,
                    "pushed_at": pushed_at or _now_iso(), "default_branch": default_branch,
                    "seeded": False}
            self.repos[f"{owner}/{name}"] = repo
        return repo

    def _create(self, owner: str, name: str, *, private: bool, description: str,
                default_branch: str = "main", archived: bool = False) -> dict:
        path = self.root / owner / f"{name}.git"
        path.parent.mkdir(parents=True, exist_ok=True)
        _git("init", "--quiet", "--bare", "-b", default_branch, str(path))
        _git("config", "http.receivepack", "true", cwd=path)
        hook = path / "hooks" / "pre-receive"
        hook.write_text(_HOOK)
        hook.chmod(0o755)
        return self._register(owner, name, private=private, description=description,
                              default_branch=default_branch, archived=archived)

    def _has_commits(self, full_name: str) -> bool:
        path = self.bare_path(full_name)
        if not path.exists():
            return False
        try:
            return bool(_git("for-each-ref", "--count=1", "refs/heads", cwd=path))
        except subprocess.CalledProcessError:
            return False

    def _size_kb(self, full_name: str) -> int:
        if full_name in self.sizes:
            return self.sizes[full_name]
        if not self._has_commits(full_name):
            return 0
        total = sum(f.stat().st_size for f in (self.bare_path(full_name) / "objects").rglob("*")
                    if f.is_file())
        return max(1, -(-total // 1024))

    def _repo_view(self, full_name: str) -> dict:
        r = self.repos[full_name]
        owner, name = full_name.split("/", 1)
        return {"id": r["id"], "full_name": full_name, "name": name, "owner": {"login": owner},
                "private": r["private"], "description": r["description"], "archived": r["archived"],
                "size": self._size_kb(full_name), "pushed_at": r["pushed_at"],
                "html_url": f"{self.url}/{owner}/{name}", "clone_url": f"{self.url}/{owner}/{name}.git",
                "default_branch": r["default_branch"]}

    def _protected_refs(self, full_name: str) -> set[str]:
        if full_name in self.protected:
            return set(self.protected[full_name])
        r = self.repos.get(full_name)
        if r and r.get("seeded"):
            return {f"refs/heads/{r['default_branch']}"}
        return set()

    def _token_info(self, token: str | None) -> dict | None:
        return self.tokens.get(token) if token else None

    @staticmethod
    def _api_token(header: str | None) -> str | None:
        if header and header.startswith("Bearer "):
            return header[7:]
        if header and header.startswith("token "):
            return header[6:]
        return None

    @staticmethod
    def _git_token(header: str | None) -> str | None:
        if not header or not header.startswith("Basic "):
            return None
        try:
            user, _, token = base64.b64decode(header[6:]).decode().partition(":")
        except Exception:  # noqa: BLE001
            return None
        return token if user == "x-access-token" else None

    @staticmethod
    def _org_ok(info: dict, owner: str) -> bool:
        return info["org"] is None or info["org"].lower() == owner.lower()

    @staticmethod
    def _perm_ok(info: dict, perm: str, level: str) -> bool:
        perms = info["permissions"]
        if perms is None:
            return True
        have = perms.get(perm)
        return have == "write" or (level == "read" and have == "read")

    def _send(self, h: BaseHTTPRequestHandler, status: int, body: dict | list | bytes | None = None,
              headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else (body or b"")
        h.send_response(status)
        if isinstance(body, (dict, list)):
            h.send_header("Content-Type", "application/json; charset=utf-8")
        for k, v in (headers or {}).items():
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    def _read_body(self, h: BaseHTTPRequestHandler) -> bytes:
        if h.headers.get("Transfer-Encoding", "").lower() == "chunked":
            out = bytearray()
            while True:
                line = h.rfile.readline()
                size = int(line.split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while h.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return bytes(out)
                out += h.rfile.read(size)
                h.rfile.readline()
        n = int(h.headers.get("Content-Length") or 0)
        return h.rfile.read(n) if n else b""

    def _handle(self, h: BaseHTTPRequestHandler, method: str) -> None:
        parts = urlsplit(h.path)
        path, query = unquote(parts.path), parts.query
        auth = h.headers.get("Authorization")
        if auth is not None:
            with self._lock:
                self.seen_auth.append(auth)
        try:
            body = self._read_body(h)
            m = _GIT_PATH.match(path)
            if path == "/_fake/tokens":
                self._handle_admin(h, method, body)
            elif m:
                self._handle_git(h, method, m, query, body, auth)
            else:
                self._handle_api(h, method, path, query, body, auth)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _handle_admin(self, h, method: str, body: bytes) -> None:
        if method != "POST" or h.client_address[0] != "127.0.0.1":
            return self._send(h, 404, {"message": "Not Found"})
        try:
            data = json.loads(body or b"{}")
            token, org, perms = data["token"], data.get("org"), data.get("permissions")
            if not isinstance(token, str) or not token or (perms is not None and not isinstance(perms, dict)):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return self._send(h, 400, {"message": "bad request"})
        self.grant(token, org, perms)
        return self._send(h, 204)

    # ---- REST -----------------------------------------------------------------------------------------
    def _handle_api(self, h, method: str, path: str, query: str, body: bytes, auth: str | None) -> None:
        info = self._token_info(self._api_token(auth))
        with self._lock:
            self.requests.append((method, path, info is not None))
            fail = self._fail.pop(0) if self._fail else None
            redirect = self._redirect.pop(0) if self._redirect else None
        if redirect:
            return self._send(h, 307, {"message": "moved"}, {"Location": redirect})
        if fail:
            return self._send(h, fail, {"message": "fake failure"})
        if info is None:
            return self._send(h, 401, {"message": "Bad credentials"})
        seg = [s for s in path.split("/") if s]
        q = {k: v[0] for k, v in parse_qs(query).items()}
        try:
            data = json.loads(body) if body else {}
        except ValueError:
            return self._send(h, 400, {"message": "Problems parsing JSON"})

        def denied():
            return self._send(h, 403, {"message": "Resource not accessible by integration"})

        def not_found():
            return self._send(h, 404, {"message": "Not Found"})

        if method == "GET" and seg == ["installation", "repositories"]:
            if not self._perm_ok(info, "metadata", "read"):
                return denied()
            names = [n for n in self.repos if self._org_ok(info, n.split("/")[0])]
            per = max(1, min(100, int(q.get("per_page", "30") or 30)))
            page = max(1, int(q.get("page", "1") or 1))
            chunk = names[(page - 1) * per: page * per]
            return self._send(h, 200, {"total_count": len(names),
                                       "repositories": [self._repo_view(n) for n in chunk]})
        if method == "POST" and len(seg) == 3 and seg[0] == "orgs" and seg[2] == "repos":
            org = seg[1]
            if org not in self.orgs or not self._org_ok(info, org):
                return not_found()
            if not self._perm_ok(info, "administration", "write"):
                return denied()
            name = str(data.get("name") or "") if isinstance(data, dict) else ""
            if not _NAME.match(name):
                return self._send(h, 422, {"message": "Validation Failed"})
            with self._lock:
                self.created.append({"org": org, "name": name, "private": data.get("private"),
                                     "description": data.get("description")})
                exists = f"{org}/{name}" in self.repos
            if exists:
                return self._send(h, 422, {
                    "message": "Repository creation failed.",
                    "errors": [{"resource": "Repository", "code": "custom", "field": "name",
                                "message": "name already exists on this account"}]})
            self._create(org, name, private=bool(data.get("private")),
                         description=str(data.get("description") or ""))
            return self._send(h, 201, self._repo_view(f"{org}/{name}"))
        if len(seg) >= 3 and seg[0] == "repos":
            owner, name = seg[1], seg[2]
            full = f"{owner}/{name}"
            if not self._org_ok(info, owner) or full not in self.repos:
                return not_found()
            rest = seg[3:]
            if not rest:
                if method != "GET":
                    return not_found()
                return self._send(h, 200, self._repo_view(full)) if self._perm_ok(
                    info, "metadata", "read") else denied()
            return self._handle_repo(h, method, full, rest, q, data, info, denied, not_found)
        return not_found()

    def _pr_json(self, full: str, pr: dict) -> dict:
        owner, name = full.split("/", 1)
        return {"number": pr["number"], "html_url": f"{self.url}/{owner}/{name}/pull/{pr['number']}",
                "title": pr["title"], "body": pr["body"], "draft": pr["draft"], "state": pr["state"],
                "merged": pr["merged"], "merged_at": "2026-01-01T00:00:00Z" if pr["merged"] else None,
                "head": {"ref": pr["head"], "sha": pr["head_sha"], "label": f"{owner}:{pr['head']}"},
                "base": {"ref": pr["base"]}}

    def _handle_repo(self, h, method, full, rest, q, data, info, denied, not_found) -> None:
        if rest[0] == "pulls":
            level = "read" if method == "GET" else "write"
            if not self._perm_ok(info, "pull_requests", level):
                return denied()
            prs = self.pulls.setdefault(full, [])
            if len(rest) == 1 and method == "POST":
                head = str(data.get("head") or "").rpartition(":")[2]
                base = str(data.get("base") or "")
                errors = []
                head_sha = self.ref(full, f"refs/heads/{head}") if head else None
                if not head_sha:
                    errors.append({"resource": "PullRequest", "field": "head", "code": "invalid"})
                if not base or not self.ref(full, f"refs/heads/{base}"):
                    errors.append({"resource": "PullRequest", "field": "base", "code": "invalid"})
                if errors:
                    return self._send(h, 422, {"message": "Validation Failed", "errors": errors})
                if any(p["head"] == head and p["state"] == "open" for p in prs):
                    return self._send(h, 422, {"message": "Validation Failed", "errors": [{
                        "resource": "PullRequest", "code": "custom",
                        "message": f"A pull request already exists for {full.split('/')[0]}:{head}."}]})
                with self._lock:
                    pr = {"number": len(prs) + 1, "title": str(data.get("title") or ""),
                          "body": str(data.get("body") or ""), "draft": bool(data.get("draft")),
                          "state": "open", "merged": False, "head": head, "head_sha": head_sha,
                          "base": base, "maintainer_can_modify": data.get("maintainer_can_modify")}
                    prs.append(pr)
                return self._send(h, 201, self._pr_json(full, pr))
            if len(rest) == 1 and method == "GET":
                head = q.get("head", "")
                want = head.rpartition(":")[2] if head else None
                if head and ":" in head and head.partition(":")[0].lower() != full.split("/")[0].lower():
                    want = "\0nomatch"
                state = q.get("state", "open")
                rows = [p for p in prs if (want is None or p["head"] == want)
                        and (state == "all" or p["state"] == state)]
                return self._send(h, 200, [self._pr_json(full, p) for p in rows])
            if len(rest) == 2 and rest[1].isdigit():
                pr = next((p for p in prs if p["number"] == int(rest[1])), None)
                if pr is None:
                    return not_found()
                if method == "GET":
                    return self._send(h, 200, self._pr_json(full, pr))
                if method == "PATCH":
                    self.patches.append((full, pr["number"], sorted(data)))
                    for key in ("title", "body", "state", "draft", "base"):
                        if key in data:
                            pr[key] = data[key]
                    return self._send(h, 200, self._pr_json(full, pr))
            return not_found()
        if rest[0] == "commits" and len(rest) == 3 and method == "GET":
            sha = rest[1]
            if rest[2] == "check-runs":
                if not self._perm_ok(info, "checks", "read"):
                    return denied()
                runs = self.checks.get((full, sha), [])
                return self._send(h, 200, {"total_count": len(runs), "check_runs": runs})
            if rest[2] == "status":
                if not self._perm_ok(info, "statuses", "read"):
                    return denied()
                sts = self.statuses.get((full, sha), [])
                state = ("failure" if any(s["state"] in ("failure", "error") for s in sts)
                         else "pending" if not sts or any(s["state"] == "pending" for s in sts)
                         else "success")
                return self._send(h, 200, {"state": state, "sha": sha, "statuses": sts})
            return not_found()
        if rest[0] == "deployments" and method == "GET":
            if not self._perm_ok(info, "deployments", "read"):
                return denied()
            deps = self.deployment_rows.get(full, [])
            if len(rest) == 1:
                rows = [d for d in deps if not q.get("sha") or d["sha"] == q["sha"]]
                return self._send(h, 200, [{k: d[k] for k in ("id", "sha", "environment",
                                                              "production_environment")} for d in rows])
            if len(rest) == 3 and rest[1].isdigit() and rest[2] == "statuses":
                dep = next((d for d in deps if d["id"] == int(rest[1])), None)
                return self._send(h, 200, dep["statuses"]) if dep else not_found()
        return not_found()

    # ---- git ------------------------------------------------------------------------------------------
    def _handle_git(self, h, method: str, m: re.Match, query: str, body: bytes,
                    auth: str | None) -> None:
        owner, name, rest = m.group(1), m.group(2), m.group(3)
        full = f"{owner}/{name}"
        token = self._git_token(auth)
        info = self._token_info(token)
        with self._lock:
            self.requests.append((method, f"/{owner}/{name}.git{rest}", info is not None))
        if info is None:
            return self._send(h, 401, b"auth required\n",
                              {"WWW-Authenticate": 'Basic realm="GitHub"',
                               "Content-Type": "text/plain"})
        if full not in self.repos or not self._org_ok(info, owner):
            return self._send(h, 404, b"Repository not found.\n", {"Content-Type": "text/plain"})
        service = parse_qs(query).get("service", [""])[0] if rest.endswith("/info/refs") else \
            rest.rpartition("/")[2]
        pushing = service == "git-receive-pack"
        if pushing and (not self._perm_ok(info, "contents", "write") or self.repos[full]["archived"]):
            return self._send(h, 403, b"Permission denied.\n", {"Content-Type": "text/plain"})
        if not pushing and not self._perm_ok(info, "contents", "read"):
            return self._send(h, 403, b"Permission denied.\n", {"Content-Type": "text/plain"})
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **GIT_ENV_BASE,
               "GIT_PROJECT_ROOT": str(self.root), "GIT_HTTP_EXPORT_ALL": "1",
               "PATH_INFO": f"/{owner}/{name}.git{rest}", "QUERY_STRING": query,
               "REQUEST_METHOD": method, "REMOTE_USER": "x-access-token",
               "REMOTE_ADDR": "127.0.0.1", "CONTENT_TYPE": h.headers.get("Content-Type", ""),
               "CONTENT_LENGTH": str(len(body)), "SERVER_PROTOCOL": "HTTP/1.1",
               "GATEWAY_INTERFACE": "CGI/1.1", "FAKE_GH_REPO": full, "FAKE_GH_LOG": str(self._log_path),
               "FAKE_GH_ORG": info["org"] or "",
               "FAKE_GH_PROTECTED": ":".join(sorted(self._protected_refs(full)))}
        if h.headers.get("Content-Encoding"):
            env["HTTP_CONTENT_ENCODING"] = h.headers["Content-Encoding"]
        if h.headers.get("Git-Protocol"):
            env["GIT_PROTOCOL"] = h.headers["Git-Protocol"]
        proc = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True,
                              timeout=120, check=False)
        head, _, payload = proc.stdout.partition(b"\r\n\r\n")
        if not _:
            head, _, payload = proc.stdout.partition(b"\n\n")
        status, headers = 200, {}
        for line in head.decode("latin-1").splitlines():
            key, _, value = line.partition(":")
            if key.lower() == "status":
                status = int(value.strip().split()[0])
            elif key and key.strip().lower() not in ("content-length", "transfer-encoding"):
                headers[key.strip()] = value.strip()
        if pushing and method == "POST" and status == 200:
            with self._lock:
                self.repos[full]["pushed_at"] = _now_iso()
        return self._send(h, status, payload, headers)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="fake GitHub (REST + git smart HTTP) for code0 tests")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--token", default=os.environ.get("FAKE_GITHUB_TOKEN", "ghp_fake_token"))
    ap.add_argument("--root", default=None)
    ap.add_argument("--org", action="append", default=None)
    ap.add_argument("--seed", action="append", default=[], metavar="owner/name=DIR")
    args = ap.parse_args(argv)
    fake = FakeGitHub(token=args.token, root=args.root, port=args.port)
    if args.org:
        fake.orgs = set(args.org)
    fake.start()
    for spec in args.seed:
        full, _, src = spec.partition("=")
        fake.seed_repo(full, src)
    print(f"FAKE_GITHUB_URL={fake.url}", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        fake.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
