"""``NullNotifier`` (``CODE0_NOTIFIER=none``: outbox rows end ``skipped``) and ``LogNotifier``
(``CODE0_NOTIFIER=log``: one JSON ``event=notify`` line per notification, row ends ``sent``)."""

from __future__ import annotations

from code0.logging import get_logger

from .base import Notification, SendResult

log = get_logger("code0.notify")


class NullNotifier:
    name = "none"

    def send(self, n: Notification) -> SendResult:
        # The outbox never calls this (it records ``skipped`` itself); harmless if it does.
        return SendResult(ok=False, permanent=True, reason="skipped")


class LogNotifier:
    name = "log"
    logs_itself = True  # the outbox does not add its own ``notify`` line for this notifier

    def send(self, n: Notification) -> SendResult:
        try:
            log.info("notify", extra={
                "notifier": self.name, "status": "sent", "kind": n.kind, "build_id": n.build_id,
                "event_seq": n.event_seq, "tenant": n.tenant, "recipient_sub": n.recipient_sub,
                "title": n.title, "text": n.text, "url": n.url, "demo_url": n.demo_url,
                "deadline_at": n.deadline_at.isoformat() if n.deadline_at else None,
                "dedupe_key": n.dedupe_key,
            })
        except Exception:  # noqa: BLE001 — a notifier never raises
            return SendResult(ok=False, permanent=False, reason="log_error")
        return SendResult(ok=True, permanent=False, reason="")
