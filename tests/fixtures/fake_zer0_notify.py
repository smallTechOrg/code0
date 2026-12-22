"""A fake Zer0 notify endpoint (spec/api.md → "Outbound: Zer0 notify") for tests — real HTTP on
127.0.0.1 (random port), no network beyond loopback.

- Records every POST to ``/api/agents/notify`` (``requests``: path, headers, decoded Basic credentials,
  JSON body) — including refused ones.
- Checks ``client_secret_basic`` like Zer0 (``urlenc(id):urlenc(secret)``): wrong/missing → 401
  ``{"error": "invalid_client"}``; ``agent`` ≠ client id or a malformed body → 400.
- Scripted answers: ``script([(503, {...}), (202, {"delivered": True})])`` are consumed in order;
  afterwards the default ``202 {"delivered": true}``. ``delay_s`` sleeps before answering (timeouts).
- ``delivered()`` → the bodies that were answered 2xx ``delivered: true``.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote

CLIENT_ID = "code0"
CLIENT_SECRET = "fake-zer0-notify-secret-" + "s" * 16
PATH = "/api/agents/notify"
REQUIRED = ("v", "agent", "tenant", "recipient_sub", "kind", "title", "text", "url", "demo_url",
            "deadline_at", "dedupe_key")


class FakeZer0Notify:
    def __init__(self, client_id: str = CLIENT_ID, client_secret: str = CLIENT_SECRET) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.requests: list[dict[str, Any]] = []
        self.responses: list[tuple[int, Any]] = []
        self._script: deque[tuple[int, Any]] = deque()
        self.delay_s = 0.0
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # ---- lifecycle -------------------------------------------------------------------------
    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def url(self) -> str:
        return self.base_url + PATH

    def start(self) -> "FakeZer0Notify":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> "FakeZer0Notify":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # ---- knobs / inspection ----------------------------------------------------------------
    def script(self, answers: list[tuple[int, Any]]) -> None:
        with self._lock:
            self._script.extend(answers)

    def bodies(self) -> list[dict[str, Any]]:
        with self._lock:
            return [r["body"] for r in self.requests if isinstance(r.get("body"), dict)]

    def delivered(self) -> list[dict[str, Any]]:
        with self._lock:
            return [r["body"] for r, (st, ans) in zip(self.requests, self.responses, strict=False)
                    if 200 <= st < 300 and isinstance(ans, dict) and ans.get("delivered") is True]

    # ---- server ----------------------------------------------------------------------------
    def _decide(self, record: dict[str, Any]) -> tuple[int, Any]:
        creds = record.get("basic")
        if creds != (self.client_id, self.client_secret):
            return 401, {"error": "invalid_client"}
        body = record.get("body")
        if not isinstance(body, dict) or any(k not in body for k in REQUIRED) \
                or body.get("agent") != self.client_id or body.get("v") != 1:
            return 400, {"error": "bad_request"}
        with self._lock:
            if self._script:
                return self._script.popleft()
        return 202, {"delivered": True}

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output quiet
                pass

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode() or "null")
                except ValueError:
                    body = None
                record: dict[str, Any] = {"path": self.path, "headers": dict(self.headers.items()),
                                          "body": body, "basic": _basic(self.headers.get("Authorization")),
                                          "at": time.time()}
                if self.path != PATH:
                    status, answer = 404, {"error": "not_found"}
                else:
                    status, answer = fake._decide(record)
                if fake.delay_s:
                    time.sleep(fake.delay_s)
                with fake._lock:
                    fake.requests.append(record)
                    fake.responses.append((status, answer))
                data = b"" if answer is None else (answer if isinstance(answer, bytes)
                                                   else json.dumps(answer).encode())
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        return Handler


def _basic(header: str | None) -> tuple[str, str] | None:
    scheme, _, value = (header or "").partition(" ")
    if scheme.lower() != "basic" or not value:
        return None
    try:
        raw = base64.b64decode(value.strip()).decode()
    except ValueError:
        return None
    user, sep, pw = raw.partition(":")
    return (unquote(user), unquote(pw)) if sep else None
