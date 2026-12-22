"""``Zer0HubNotifier`` — ``POST {CODE0_ZER0_NOTIFY_URL}`` (spec/api.md → "Outbound: Zer0 notify").

HTTP Basic with code0's OIDC client credentials, encoded exactly as at Zer0's token endpoint
(``base64(urlenc(client_id) ":" urlenc(client_secret))``), JSON body ``v=1``, 10 s timeout per phase
and a TOTAL wall-clock cap per send (``TOTAL_S``, below the outbox lease ``LEASE_S``): httpx's timeouts
are per read/write, so a server that drips one byte every few seconds could otherwise hold a send (and
its outbox lease) open indefinitely. The cap is enforced inside the network stream: every connect,
read and write gets ``min(phase timeout, time left)`` and raises a timeout once the deadline has
passed, so an overrun is a transient ``timeout``. Redirects are never followed (a 3xx is a permanent
``http_3xx``; the Authorization header never reaches the redirect target). The body read is capped at
``MAX_BODY``.

Outcomes: 2xx ``{"delivered": true}`` → ok; 2xx ``{"delivered": false, "reason"}`` → permanent with that
reason; 400/401/403/404 (and any other 4xx except 408/429) → permanent ``http_<code>`` (401 is logged at
ERROR: misconfiguration); 408/429/5xx, timeouts, connection errors and an unreadable 2xx body →
transient. Never raises; never logs or returns a body, header or the secret.
"""

from __future__ import annotations

import base64
import json
import re
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpcore
import httpx
from pydantic import SecretStr

from code0.logging import get_logger

from .base import Notification, SendResult

log = get_logger("code0.notify")

TIMEOUT_S = 10.0
TOTAL_S = 20.0          # whole send, wall clock; must stay < outbox.LEASE_S (60 s)
MAX_BODY = 64 * 1024
_REASON_RE = re.compile(r"^[a-z0-9_]{1,40}$")
TRANSIENT_STATUSES = frozenset({408, 429})


def basic_auth(client_id: str, client_secret: str) -> str:
    raw = f"{quote(client_id, safe='')}:{quote(client_secret, safe='')}".encode()
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _iso_z(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def payload(n: Notification, agent: str) -> dict[str, Any]:
    return {
        "v": 1,
        "agent": agent,
        "tenant": n.tenant,
        "recipient_sub": n.recipient_sub,
        "kind": n.kind,
        "title": n.title,
        "text": n.text,
        "url": n.url,
        "demo_url": n.demo_url,
        "deadline_at": _iso_z(n.deadline_at),
        "dedupe_key": n.dedupe_key,
        "ref": n.build_id,     # lets Zer0 answer in the Slack thread the change was started from
        **({"action": n.action} if n.action else {}),
    }


# ---- total wall-clock cap ---------------------------------------------------------------------------


class _DeadlineStream(httpcore.NetworkStream):
    """Clamps every socket operation's timeout to the time left before ``deadline``."""

    def __init__(self, inner: httpcore.NetworkStream, deadline: float) -> None:
        self._inner = inner
        self._deadline = deadline

    def _left(self, timeout: float | None, exc: type[Exception]) -> float:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise exc("total send time exceeded")
        return left if timeout is None else min(timeout, left)

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, self._left(timeout, httpcore.ReadTimeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._inner.write(buffer, self._left(timeout, httpcore.WriteTimeout))

    def close(self) -> None:
        self._inner.close()

    def start_tls(self, ssl_context, server_hostname: str | None = None,
                  timeout: float | None = None) -> httpcore.NetworkStream:
        inner = self._inner.start_tls(ssl_context, server_hostname,
                                      self._left(timeout, httpcore.ConnectTimeout))
        return _DeadlineStream(inner, self._deadline)

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _DeadlineBackend(httpcore.NetworkBackend):
    def __init__(self, deadline: float) -> None:
        self._inner = httpcore.SyncBackend()
        self._deadline = deadline

    def _left(self, timeout: float | None) -> float:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise httpcore.ConnectTimeout("total send time exceeded")
        return left if timeout is None else min(timeout, left)

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        stream = self._inner.connect_tcp(host, port, self._left(timeout), local_address, socket_options)
        return _DeadlineStream(stream, self._deadline)

    def connect_unix_socket(self, path, timeout=None, socket_options=None):  # pragma: no cover
        stream = self._inner.connect_unix_socket(path, self._left(timeout), socket_options)
        return _DeadlineStream(stream, self._deadline)

    def sleep(self, seconds: float) -> None:  # pragma: no cover — retries=0, never called
        self._inner.sleep(seconds)


def deadline_transport(deadline: float) -> httpx.HTTPTransport:
    """An ``HTTPTransport`` whose connection pool runs on ``_DeadlineBackend`` (no env proxies)."""
    transport = httpx.HTTPTransport(retries=0)
    # httpx has no public hook for the network backend; the pool is rebuilt with the same TLS
    # defaults (tests/unit/notify/test_zer0_notifier.py proves the cap end to end).
    transport._pool = httpcore.ConnectionPool(  # noqa: SLF001
        ssl_context=httpx.create_ssl_context(), max_connections=1, retries=0,
        network_backend=_DeadlineBackend(deadline))
    return transport


class Zer0HubNotifier:
    name = "zer0"
    accepts_max_s = True     # outbox.send_due may pass ``max_s`` = the sweep budget left

    def __init__(self, url: str, client_id: str, client_secret: SecretStr | str, *,
                 timeout_s: float = TIMEOUT_S, total_s: float = TOTAL_S,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.url = url
        self.client_id = client_id
        self._secret = client_secret if isinstance(client_secret, SecretStr) else SecretStr(client_secret)
        self.timeout_s = timeout_s
        self.total_s = total_s
        self._transport = transport

    def __repr__(self) -> str:  # never shows the secret
        return f"Zer0HubNotifier(url={self.url!r}, client_id={self.client_id!r})"

    def send(self, n: Notification, *, max_s: float | None = None) -> SendResult:
        """One POST, never longer than ``min(total_s, max_s)`` wall-clock seconds."""
        cap = self.total_s if max_s is None else max(0.0, min(self.total_s, max_s))
        try:
            return self._send(n, time.monotonic() + cap)
        except Exception as exc:  # noqa: BLE001 — a notifier never raises
            log.warning("notify_error", extra={"build_id": n.build_id, "event_seq": n.event_seq,
                                               "error_type": type(exc).__name__})
            return SendResult(ok=False, permanent=False, reason="error")

    def _send(self, n: Notification, deadline: float) -> SendResult:
        headers = {"Authorization": basic_auth(self.client_id, self._secret.get_secret_value()),
                   "Content-Type": "application/json", "Accept": "application/json"}
        transport = self._transport or deadline_transport(deadline)
        raw = b""
        try:
            with httpx.Client(timeout=self.timeout_s, transport=transport, follow_redirects=False,
                              trust_env=False) as client:
                with client.stream("POST", self.url, json=payload(n, self.client_id),
                                   headers=headers) as resp:
                    status = resp.status_code
                    if 200 <= status < 300:
                        for chunk in resp.iter_bytes():
                            if time.monotonic() > deadline:   # also covers injected transports
                                raise httpx.ReadTimeout("total send time exceeded")
                            raw += chunk
                            if len(raw) > MAX_BODY:
                                break
        except httpx.TimeoutException:
            return SendResult(ok=False, permanent=False, reason="timeout")
        except httpx.HTTPError:
            return SendResult(ok=False, permanent=False, reason="connect_error")
        if 200 <= status < 300:
            try:
                body = json.loads(raw) if len(raw) <= MAX_BODY else None
            except ValueError:
                body = None
            if not isinstance(body, dict) or not isinstance(body.get("delivered"), bool):
                return SendResult(ok=False, permanent=False, reason="bad_response")
            if body["delivered"]:
                return SendResult(ok=True, permanent=False, reason="")
            reason = body.get("reason")
            reason = reason if isinstance(reason, str) and _REASON_RE.match(reason) else "not_delivered"
            return SendResult(ok=False, permanent=True, reason=reason)
        if status == 401:
            log.error("notify_unauthorized", extra={
                "build_id": n.build_id, "status": status,
                "hint": "Zer0 refused code0's client credentials (CODE0_ZER0_CLIENT_ID / _SECRET)"})
            return SendResult(ok=False, permanent=True, reason="http_401")
        if status in TRANSIENT_STATUSES or status >= 500:
            return SendResult(ok=False, permanent=False, reason=f"http_{status}")
        return SendResult(ok=False, permanent=True, reason=f"http_{status}")
