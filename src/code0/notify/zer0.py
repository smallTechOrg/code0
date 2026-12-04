"""``Zer0HubNotifier`` — ``POST {CODE0_ZER0_NOTIFY_URL}`` (spec/api.md → "Outbound: Zer0 notify").

HTTP Basic with code0's OIDC client credentials, encoded exactly as at Zer0's token endpoint
(``base64(urlenc(client_id) ":" urlenc(client_secret))``), JSON body ``v=1``, 10 s timeout.

Outcomes: 2xx ``{"delivered": true}`` → ok; 2xx ``{"delivered": false, "reason"}`` → permanent with that
reason; 400/401/403/404 (and any other 4xx except 408/429) → permanent ``http_<code>`` (401 is logged at
ERROR: misconfiguration); 408/429/5xx, timeouts, connection errors and an unreadable 2xx body →
transient. Never raises; never logs or returns a body, header or the secret.
"""

from __future__ import annotations

import base64
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import SecretStr

from code0.logging import get_logger

from .base import Notification, SendResult

log = get_logger("code0.notify")

TIMEOUT_S = 10.0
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
    }


class Zer0HubNotifier:
    name = "zer0"

    def __init__(self, url: str, client_id: str, client_secret: SecretStr | str, *,
                 timeout_s: float = TIMEOUT_S, transport: httpx.BaseTransport | None = None) -> None:
        self.url = url
        self.client_id = client_id
        self._secret = client_secret if isinstance(client_secret, SecretStr) else SecretStr(client_secret)
        self.timeout_s = timeout_s
        self._transport = transport

    def __repr__(self) -> str:  # never shows the secret
        return f"Zer0HubNotifier(url={self.url!r}, client_id={self.client_id!r})"

    def send(self, n: Notification) -> SendResult:
        try:
            return self._send(n)
        except Exception as exc:  # noqa: BLE001 — a notifier never raises
            log.warning("notify_error", extra={"build_id": n.build_id, "event_seq": n.event_seq,
                                               "error_type": type(exc).__name__})
            return SendResult(ok=False, permanent=False, reason="error")

    def _send(self, n: Notification) -> SendResult:
        headers = {"Authorization": basic_auth(self.client_id, self._secret.get_secret_value()),
                   "Content-Type": "application/json", "Accept": "application/json"}
        try:
            with httpx.Client(timeout=self.timeout_s, transport=self._transport,
                              follow_redirects=False) as client:
                resp = client.post(self.url, json=payload(n, self.client_id), headers=headers)
        except httpx.TimeoutException:
            return SendResult(ok=False, permanent=False, reason="timeout")
        except httpx.HTTPError:
            return SendResult(ok=False, permanent=False, reason="connect_error")
        status = resp.status_code
        if 200 <= status < 300:
            try:
                body = resp.json()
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
