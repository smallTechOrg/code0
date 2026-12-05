"""A local fake GitHub for tests (slice 4E): the REST calls the export uses plus a real git smart-HTTP
push target, on one ``127.0.0.1`` port. Never talks to the network.

REST (``Authorization: Bearer <token>`` or ``token <token>``, else 401):
- ``POST /orgs/<org>/repos`` ``{name, private, description}`` → 201 repo JSON; an existing name → 422
  with GitHub's "name already exists on this account" error; an unknown org → 404.
- ``GET /repos/<owner>/<name>`` → 200 repo JSON / 404.

git (``Authorization: Basic base64("x-access-token:<token>")``, else 401 + ``WWW-Authenticate``):
- ``GET /<owner>/<name>.git/info/refs?service=git-receive-pack|git-upload-pack``,
  ``POST /<owner>/<name>.git/git-receive-pack|git-upload-pack`` — served by the real
  ``git http-backend`` (CGI) over bare repos under ``root/<owner>/<name>.git``, so pushes get git's
  real semantics (non-fast-forward refused, tags, …). Chunked request bodies are de-chunked.

Repo JSON: ``{full_name, name, private, description, html_url: <url>/<owner>/<name>,
clone_url: <url>/<owner>/<name>.git, default_branch: "main"}``.

Knobs/assertions: ``orgs`` (known orgs; default ``{"smallTechOrg"}``), ``take(full_name)`` (pre-create a
repo so the name is taken), ``fail_next(n, status)`` (next n REST calls answer ``status``),
``redirect_next(location)`` (next REST call answers 307), ``requests`` — ``(method, path, auth_ok)``
for REST and git (never header values or bodies), ``created`` — the create bodies (name, private,
description), ``seen_auth`` — every Authorization header value received (for the test to check the
token arrived only where expected), ``ref(full_name, ref)`` → sha or None, ``bare_path(full_name)``.

Command line (for the e2e, 4G): ``python tests/fixtures/fake_github.py --port 0 --token T --root DIR``
prints ``FAKE_GITHUB_URL=http://127.0.0.1:<port>`` and serves until killed; point
``CODE0_GITHUB_API_URL`` at that URL and set ``CODE0_GITHUB_TOKEN=T``.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

_GIT_PATH = re.compile(r"^/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)\.git(/.*)$")
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
GIT_ENV_BASE = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


def _git(*args: str, cwd: str | Path | None = None) -> str:
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **GIT_ENV_BASE}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True,
                          text=True, timeout=60).stdout.strip()


class FakeGitHub:
    def __init__(self, token: str = "ghp_fake_token", root: str | Path | None = None,
                 host: str = "127.0.0.1", port: int = 0) -> None:
        self.token = token
        self._tmp = None if root else tempfile.TemporaryDirectory(prefix="fake-github-")
        self.root = Path(root or self._tmp.name)
        self.root.mkdir(parents=True, exist_ok=True)
        self.orgs: set[str] = {"smallTechOrg"}
        self.repos: dict[str, dict] = {}         # full_name → repo json
        self.requests: list[tuple[str, str, bool]] = []
        self.created: list[dict] = []
        self.seen_auth: list[str] = []
        self._fail: list[int] = []
        self._redirect: list[str] = []
        self._lock = threading.Lock()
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

    # ---- internals ------------------------------------------------------------------------------------
    def _repo_json(self, owner: str, name: str, private: bool, description: str) -> dict:
        return {"full_name": f"{owner}/{name}", "name": name, "private": private,
                "description": description, "html_url": f"{self.url}/{owner}/{name}",
                "clone_url": f"{self.url}/{owner}/{name}.git", "default_branch": "main"}

    def _create(self, owner: str, name: str, *, private: bool, description: str) -> dict:
        path = self.root / owner / f"{name}.git"
        path.parent.mkdir(parents=True, exist_ok=True)
        _git("init", "--quiet", "--bare", "-b", "main", str(path))
        _git("config", "http.receivepack", "true", cwd=path)
        repo = self._repo_json(owner, name, private, description)
        with self._lock:
            self.repos[f"{owner}/{name}"] = repo
        return repo

    def _api_auth_ok(self, header: str | None) -> bool:
        return header in (f"Bearer {self.token}", f"token {self.token}")

    def _git_auth_ok(self, header: str | None) -> bool:
        good = base64.b64encode(f"x-access-token:{self.token}".encode()).decode("ascii")
        return header == f"Basic {good}"

    def _send(self, h: BaseHTTPRequestHandler, status: int, body: dict | bytes | None = None,
              headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode() if isinstance(body, dict) else (body or b"")
        h.send_response(status)
        if isinstance(body, dict):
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
            if m:
                self._handle_git(h, method, m, query, body, auth)
            else:
                self._handle_api(h, method, path, body, auth)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _handle_api(self, h, method: str, path: str, body: bytes, auth: str | None) -> None:
        ok = self._api_auth_ok(auth)
        with self._lock:
            self.requests.append((method, path, ok))
            fail = self._fail.pop(0) if self._fail else None
            redirect = self._redirect.pop(0) if self._redirect else None
        if redirect:
            return self._send(h, 307, {"message": "moved"}, {"Location": redirect})
        if fail:
            return self._send(h, fail, {"message": "fake failure"})
        if not ok:
            return self._send(h, 401, {"message": "Bad credentials"})
        seg = [s for s in path.split("/") if s]
        if method == "POST" and len(seg) == 3 and seg[0] == "orgs" and seg[2] == "repos":
            org = seg[1]
            if org not in self.orgs:
                return self._send(h, 404, {"message": "Not Found"})
            try:
                data = json.loads(body or b"{}")
            except ValueError:
                return self._send(h, 400, {"message": "Problems parsing JSON"})
            name = str(data.get("name") or "")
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
            repo = self._create(org, name, private=bool(data.get("private")),
                                description=str(data.get("description") or ""))
            return self._send(h, 201, repo)
        if method == "GET" and len(seg) == 3 and seg[0] == "repos":
            repo = self.repos.get(f"{seg[1]}/{seg[2]}")
            return self._send(h, 200, repo) if repo else self._send(h, 404, {"message": "Not Found"})
        return self._send(h, 404, {"message": "Not Found"})

    def _handle_git(self, h, method: str, m: re.Match, query: str, body: bytes,
                    auth: str | None) -> None:
        owner, name, rest = m.group(1), m.group(2), m.group(3)
        ok = self._git_auth_ok(auth)
        with self._lock:
            self.requests.append((method, f"/{owner}/{name}.git{rest}", ok))
        if not ok:
            return self._send(h, 401, b"auth required\n",
                              {"WWW-Authenticate": 'Basic realm="GitHub"',
                               "Content-Type": "text/plain"})
        if f"{owner}/{name}" not in self.repos:
            return self._send(h, 404, b"Repository not found.\n", {"Content-Type": "text/plain"})
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **GIT_ENV_BASE,
               "GIT_PROJECT_ROOT": str(self.root), "GIT_HTTP_EXPORT_ALL": "1",
               "PATH_INFO": f"/{owner}/{name}.git{rest}", "QUERY_STRING": query,
               "REQUEST_METHOD": method, "REMOTE_USER": "x-access-token",
               "REMOTE_ADDR": "127.0.0.1", "CONTENT_TYPE": h.headers.get("Content-Type", ""),
               "CONTENT_LENGTH": str(len(body)), "SERVER_PROTOCOL": "HTTP/1.1",
               "GATEWAY_INTERFACE": "CGI/1.1"}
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
        return self._send(h, status, payload, headers)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="fake GitHub (REST + git smart HTTP) for code0 tests")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--token", default=os.environ.get("FAKE_GITHUB_TOKEN", "ghp_fake_token"))
    ap.add_argument("--root", default=None)
    ap.add_argument("--org", action="append", default=None)
    args = ap.parse_args(argv)
    fake = FakeGitHub(token=args.token, root=args.root, port=args.port)
    if args.org:
        fake.orgs = set(args.org)
    fake.start()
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
