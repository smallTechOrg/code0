"""A tiny in-process Secret Manager REST (v1) server for tests.

The real ``google-cloud-secret-manager`` client with ``transport="rest"`` talks to it over HTTP via
``client_options={"api_endpoint": url}`` + ``AnonymousCredentials``, so ``SecretManagerStore`` runs the
genuine client code paths (request building, JSON (de)serialisation, error mapping to
``google.api_core.exceptions``).

Implemented (what the store uses, with Secret Manager's real semantics):
- ``GET  /v1/projects/<p>/secrets/<s>`` — the secret (404 when not provisioned);
- ``POST /v1/projects/<p>/secrets?secretId=<s>`` — create the secret (409 ``ALREADY_EXISTS`` when present;
  403 ``PERMISSION_DENIED`` with ``deny_create``); recorded in ``create_requests``;
- ``POST /v1/projects/<p>/secrets/<s>:addVersion`` — new ENABLED version ``n+1`` (404 without the secret;
  a ``dataCrc32c`` that doesn't match the data → 400);
- ``GET  /v1/projects/<p>/secrets/<s>/versions/<v|latest>:access`` — ``latest`` is the newest version
  whatever its state; a non-ENABLED version → 400 ``FAILED_PRECONDITION``; no versions → 404;
- ``GET  /v1/projects/<p>/secrets/<s>/versions`` (``filter=state:ENABLED``, ``pageSize``, ``pageToken``);
- ``POST /v1/projects/<p>/secrets/<s>/versions/<v>:disable`` (and ``:enable``).

Knobs: ``create_secret(project, secret_id)`` (what ``deploy.sh`` provisions), ``deny_create``, ``deny_all_for_unknown`` (addVersion on a missing secret → 403, as the real API
without the create grant),
``create_requests`` (``[{project, secret_id, labels, replication}]``), ``fail_next(n, status)``,
``page_size``, ``requests`` — recorded ``(method, path)`` (never bodies), ``versions(project, secret)``
→ ``[(number, state, payload_bytes)]`` for assertions.
"""

from __future__ import annotations

import base64
import json
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import google_crc32c

_STATE_INT = {"STATE_UNSPECIFIED": 0, "ENABLED": 1, "DISABLED": 2, "DESTROYED": 3}
_STATUS = {400: "INVALID_ARGUMENT", 403: "PERMISSION_DENIED", 404: "NOT_FOUND", 409: "ALREADY_EXISTS", 500: "INTERNAL",
           503: "UNAVAILABLE"}


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class FakeSecretManager:
    def __init__(self) -> None:
        # (project, secret) → {"created": str, "versions": [{"n", "state", "data", "created"}]}
        self.secrets: dict[tuple[str, str], dict] = {}
        self.requests: list[tuple[str, str]] = []
        self.page_size = 1000
        self.deny_create = False
        self.deny_all_for_unknown = False
        self.create_requests: list[dict] = []
        self._fail: list[int] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---- lifecycle ------------------------------------------------------------------------------------
    def start(self) -> "FakeSecretManager":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # quiet
                pass

            def _handle(self):
                fake._dispatch(self)

            do_GET = do_POST = do_PATCH = do_DELETE = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        return self

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)

    # ---- knobs ----------------------------------------------------------------------------------------
    def create_secret(self, project: str, secret_id: str) -> None:
        with self._lock:
            self.secrets.setdefault((project, secret_id), {"created": _now(), "versions": []})

    def fail_next(self, n: int, status: int = 503) -> None:
        with self._lock:
            self._fail.extend([status] * n)

    def versions(self, project: str, secret_id: str) -> list[tuple[int, str, bytes]]:
        with self._lock:
            sec = self.secrets.get((project, secret_id))
            return [(v["n"], v["state"], v["data"]) for v in (sec or {}).get("versions", [])]

    # ---- HTTP -----------------------------------------------------------------------------------------
    def _dispatch(self, h: BaseHTTPRequestHandler) -> None:
        parsed = urlparse(h.path)
        path = unquote(parsed.path)
        q = {k: v[-1] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
        length = int(h.headers.get("Content-Length") or 0)
        body_raw = h.rfile.read(length) if length else b""
        with self._lock:
            self.requests.append((h.command, path))
            fail = self._fail.pop(0) if self._fail else None
        if fail is not None:
            return self._error(h, fail, "injected failure")
        ints = "enum-encoding=int" in (q.get("$alt") or "")
        try:
            body = json.loads(body_raw) if body_raw else {}
        except ValueError:
            return self._error(h, 400, "bad JSON")
        if not path.startswith("/v1/projects/"):
            return self._error(h, 404, "unknown path")
        rest = path[len("/v1/projects/"):]
        parts = rest.split("/")
        # projects/<p>/secrets/<s>[/versions[/<v>]][:verb]
        if len(parts) == 2 and parts[1] == "secrets" and h.command == "POST":
            return self._create(h, parts[0], q.get("secretId") or "", body)
        if len(parts) < 3 or parts[1] != "secrets":
            return self._error(h, 404, "unknown path")
        project = parts[0]
        tail = "/".join(parts[2:])
        verb = None
        if ":" in tail:
            tail, verb = tail.rsplit(":", 1)
        segs = tail.split("/")
        secret_id = segs[0]
        with self._lock:
            sec = self.secrets.get((project, secret_id))
            if sec is None and self.deny_all_for_unknown and verb == "addVersion":
                return self._error(h, 403, "Permission 'secretmanager.versions.add' denied (or the "
                                           "resource may not exist).")
            if sec is None:
                return self._error(h, 404, f"Secret [projects/{project}/secrets/{secret_id}] not found.")
            name = f"projects/{project}/secrets/{secret_id}"
            if len(segs) == 1 and verb is None and h.command == "GET":
                return self._json(h, {"name": name, "createTime": sec["created"],
                                      "replication": {"automatic": {}}})
            if len(segs) == 1 and verb == "addVersion" and h.command == "POST":
                payload = body.get("payload") or {}
                try:
                    data = base64.b64decode(payload.get("data") or "")
                except ValueError:
                    return self._error(h, 400, "payload.data is not base64")
                crc = payload.get("dataCrc32c")
                if crc is not None and int(crc) != google_crc32c.value(data):
                    return self._error(h, 400, "Checksum mismatch")
                n = len(sec["versions"]) + 1
                v = {"n": n, "state": "ENABLED", "data": data, "created": _now()}
                sec["versions"].append(v)
                return self._json(h, self._version(name, v, ints))
            if len(segs) == 2 and segs[1] == "versions" and verb is None and h.command == "GET":
                flt = (q.get("filter") or "").replace(" ", "")
                vs = list(reversed(sec["versions"]))        # newest first, like the API
                if flt:
                    if not flt.startswith("state:"):
                        return self._error(h, 400, "unsupported filter")
                    want = flt.split(":", 1)[1]
                    vs = [v for v in vs if v["state"] == want]
                size = min(int(q.get("pageSize") or self.page_size), self.page_size)
                start = int(q.get("pageToken") or 0)
                page = vs[start:start + size]
                out: dict = {"versions": [self._version(name, v, ints) for v in page],
                             "totalSize": len(vs)}
                if start + size < len(vs):
                    out["nextPageToken"] = str(start + size)
                return self._json(h, out)
            if len(segs) == 3 and segs[1] == "versions":
                ref = segs[2]
                if not sec["versions"]:
                    return self._error(h, 404, f"Secret Version [{name}/versions/{ref}] not found.")
                if ref == "latest":
                    v = sec["versions"][-1]
                else:
                    try:
                        v = sec["versions"][int(ref) - 1]
                    except (ValueError, IndexError):
                        return self._error(h, 404, f"Secret Version [{name}/versions/{ref}] not found.")
                if verb == "access" and h.command == "GET":
                    if v["state"] != "ENABLED":
                        return self._error(h, 400, f"Secret Version [{name}/versions/{v['n']}] is in "
                                                   f"{v['state']} state.", status_name="FAILED_PRECONDITION")
                    return self._json(h, {"name": f"{name}/versions/{v['n']}",
                                          "payload": {"data": base64.b64encode(v["data"]).decode(),
                                                      "dataCrc32c": str(google_crc32c.value(v["data"]))}})
                if verb in ("disable", "enable") and h.command == "POST":
                    if v["state"] == "DESTROYED":
                        return self._error(h, 400, "destroyed", status_name="FAILED_PRECONDITION")
                    v["state"] = "DISABLED" if verb == "disable" else "ENABLED"
                    return self._json(h, self._version(name, v, ints))
                if verb is None and h.command == "GET":
                    return self._json(h, self._version(name, v, ints))
        return self._error(h, 404, "unknown path")

    def _create(self, h: BaseHTTPRequestHandler, project: str, secret_id: str, body: dict) -> None:
        with self._lock:
            if self.deny_create:
                return self._error(h, 403, "Permission 'secretmanager.secrets.create' denied.")
            if not secret_id:
                return self._error(h, 400, "secretId is required")
            self.create_requests.append({"project": project, "secret_id": secret_id,
                                         "labels": dict(body.get("labels") or {}),
                                         "replication": body.get("replication")})
            if (project, secret_id) in self.secrets:
                return self._error(h, 409, f"Secret [projects/{project}/secrets/{secret_id}] "
                                           "already exists.")
            self.secrets[(project, secret_id)] = {"created": _now(), "versions": []}
            return self._json(h, {"name": f"projects/{project}/secrets/{secret_id}",
                                  "replication": body.get("replication") or {},
                                  "labels": dict(body.get("labels") or {})})

    @staticmethod
    def _version(name: str, v: dict, ints: bool) -> dict:
        return {"name": f"{name}/versions/{v['n']}", "createTime": v["created"],
                "state": _STATE_INT[v["state"]] if ints else v["state"]}

    @staticmethod
    def _json(h: BaseHTTPRequestHandler, obj: dict, status: int = 200) -> None:
        data = json.dumps(obj).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json; charset=UTF-8")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    def _error(self, h: BaseHTTPRequestHandler, status: int, message: str,
               status_name: str | None = None) -> None:
        self._json(h, {"error": {"code": status, "message": message,
                                 "status": status_name or _STATUS.get(status, "UNKNOWN")}}, status)
