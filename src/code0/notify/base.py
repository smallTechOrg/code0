"""Notification value objects + the ``Notifier`` seam (spec/architecture.md → "Notifications").

``get_notifier()`` picks the notifier named by ``CODE0_NOTIFIER`` (``none`` → ``NullNotifier``,
``log`` → ``LogNotifier``, ``zer0`` → ``Zer0HubNotifier``) and caches it per settings;
``reset_notifier()`` is the test seam. Every ``Notifier.send`` never raises and returns a
``SendResult`` whose ``reason`` is a short code (``http_503``, ``no_slack_link``, …) — never a response
body, header or secret.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from code0.config import Settings, get_settings


@dataclass(frozen=True)
class Notification:
    tenant: str
    recipient_sub: str
    kind: str                  # needs_you | succeeded | failed
    build_id: str
    event_seq: int
    title: str
    text: str
    url: str
    demo_url: str | None
    deadline_at: datetime | None
    action: dict[str, Any] | None = None   # needs_you only: one of code0's own MCP tools Zer0 may offer as a button

    @property
    def dedupe_key(self) -> str:
        return f"code0:{self.build_id}:{self.event_seq}"


@dataclass(frozen=True)
class SendResult:
    ok: bool
    permanent: bool
    reason: str = ""


class Notifier(Protocol):
    name: str  # "none" | "log" | "zer0"

    def send(self, n: Notification) -> SendResult: ...


_lock = threading.Lock()
_cached: tuple[tuple[Any, ...], Notifier] | None = None


def _key(settings: Settings) -> tuple[Any, ...]:
    secret = settings.zer0_client_secret.get_secret_value() if settings.zer0_client_secret else None
    return (settings.notifier, settings.effective_zer0_notify_url, settings.zer0_client_id, secret)


def build_notifier(settings: Settings) -> Notifier:
    from .log import LogNotifier, NullNotifier

    if settings.notifier == "log":
        return LogNotifier()
    if settings.notifier == "zer0":
        from .zer0 import Zer0HubNotifier

        url = settings.effective_zer0_notify_url
        if not url or settings.zer0_client_secret is None:
            # config validation refuses this for the service; a worker/migrate process never sends
            raise RuntimeError("CODE0_NOTIFIER=zer0 needs CODE0_ZER0_CLIENT_SECRET and a notify URL")
        return Zer0HubNotifier(url, settings.zer0_client_id, settings.zer0_client_secret)
    return NullNotifier()


def get_notifier() -> Notifier:
    """The notifier for the current settings (rebuilt when the relevant settings change)."""
    global _cached
    settings = get_settings()
    key = _key(settings)
    with _lock:
        if _cached is None or _cached[0] != key:
            _cached = (key, build_notifier(settings))
        return _cached[1]


def reset_notifier() -> None:
    global _cached
    with _lock:
        _cached = None
