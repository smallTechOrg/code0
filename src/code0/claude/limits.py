"""Usage-limit detection + reset-time parsing (spec/agent.md §7) and the ``claude_pool_status`` row.

``detect(event)`` and ``parse_reset(text, now, tz)`` are pure. Shapes, checked in order:
1. ``rate_limit_event`` (``rejected`` → limit, ``allowed_warning`` → near_limit)
2. legacy ``Claude AI usage limit reached|<epoch>``
3. human text "… limit … resets 3pm (Europe/London)"
4. limit text without a parsable time → resume attempt in 30 min (doubling, ≤ 5 h)
5. overload / 429 / 5xx → transient (not a usage limit)
Shapes 2–5 are only read from text the CLI itself produced: a ``result`` event with
``is_error`` (shape 2 also from any result) or a synthetic/API-error assistant message — never
from ordinary model prose.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from code0.db.models import ClaudePoolStatus, ClaudeState, utcnow
from code0.logging import get_logger

log = get_logger("code0.limits")

SignalKind = Literal["limit", "near_limit", "transient"]


@dataclass(frozen=True)
class LimitSignal:
    kind: SignalKind
    shape: int
    resets_at: datetime | None = None
    rate_limit_type: str | None = None
    message: str = ""


LEGACY_RE = re.compile(r"Claude AI usage limit reached\|(\d{9,11})")
HUMAN_RE = re.compile(
    # "hit your limit" and the current CLI wording "You've hit your 5-hour limit · resets 6:10pm (Asia/Calcutta)"
    # (also "weekly"/"Opus" limits): allow up to three qualifier words between "your" and "limit".
    r"(?i)(usage limit|hit your(?:\s+[\w-]+){0,3}\s+limit|limit reached|limit will reset).*?\bresets?\s*(?:at\s*)?"
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([A-Za-z_]+/[A-Za-z_]+)\))?",
    re.DOTALL,
)
NO_TIME_RE = re.compile(r"(?i)usage limit|hit your(?:\s+[\w-]+){0,3}\s+limit")
TRANSIENT_RE = re.compile(r"(?i)(overloaded|rate_limit_error|529|503|API Error: 5\d\d)")

FALLBACK_FIRST = timedelta(minutes=30)
FALLBACK_MAX = timedelta(hours=5)


def fallback_delay(attempt: int) -> timedelta:
    """Shape 4: 30 min, doubling per attempt (0-based), capped at 5 h."""
    return min(FALLBACK_FIRST * (2 ** max(attempt, 0)), FALLBACK_MAX)


def _zone(name: str | None) -> ZoneInfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def parse_reset(text: str, now: datetime | None = None, tz: str | None = None) -> datetime | None:
    """Next occurrence of the wall-clock reset time in ``text`` (shape 3), as aware UTC."""
    m = HUMAN_RE.search(text or "")
    if not m:
        return None
    hour = int(m.group(2))
    minute = int(m.group(3) or 0)
    ampm = (m.group(4) or "").lower()
    if minute > 59 or hour > 23 or (ampm and not 1 <= hour <= 12):
        return None
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    zone = _zone(m.group(5)) or _zone(tz)
    now = now or utcnow()
    local_now = now.astimezone(zone) if zone else now.astimezone()
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= local_now:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


def _cli_texts(event: dict[str, Any]) -> list[str]:
    """Texts the CLI itself produced (errors/synthetic messages), not model prose."""
    texts: list[str] = []
    etype = event.get("type")
    if etype == "result":
        if isinstance(event.get("result"), str):
            texts.append(event["result"])
        for err in event.get("errors") or []:
            if isinstance(err, str):
                texts.append(err)
    elif etype == "assistant":
        msg = event.get("message") or {}
        synthetic = msg.get("model") == "<synthetic>" or event.get("error") \
            or event.get("isApiErrorMessage")
        if synthetic:
            for block in msg.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    texts.append(block.get("text", ""))
    return texts


def detect(event: dict[str, Any], now: datetime | None = None, tz: str | None = None
           ) -> LimitSignal | None:
    if not isinstance(event, dict):
        return None
    # Shape 1
    if event.get("type") == "rate_limit_event":
        info = event.get("rate_limit_info") or {}
        status = info.get("status")
        resets = info.get("resetsAt")
        resets_at = datetime.fromtimestamp(resets, UTC) if isinstance(resets, (int, float)) else None
        rtype = info.get("rateLimitType")
        if status == "rejected":
            return LimitSignal("limit", 1, resets_at, rtype, "Usage limit hit")
        if status == "allowed_warning":
            return LimitSignal("near_limit", 1, resets_at, rtype, "Close to the usage limit")
        return None

    texts = _cli_texts(event)
    if not texts:
        return None
    is_error_result = event.get("type") == "result" and bool(event.get("is_error"))
    joined = "\n".join(texts)
    # Shape 2
    m = LEGACY_RE.search(joined)
    if m:
        return LimitSignal("limit", 2, datetime.fromtimestamp(int(m.group(1)), UTC),
                           message="Usage limit hit")
    if event.get("type") == "result" and not is_error_result:
        return None
    # Shape 3
    resets_at = parse_reset(joined, now, tz)
    if resets_at is not None:
        return LimitSignal("limit", 3, resets_at, message="Usage limit hit")
    # Shape 4
    if NO_TIME_RE.search(joined):
        return LimitSignal("limit", 4, None, message="Usage limit hit (reset time unknown)")
    # Shape 5
    if TRANSIENT_RE.search(joined):
        return LimitSignal("transient", 5, None, message="Claude service temporarily unavailable")
    return None


def format_resume(resets_at: datetime | None, tz: str | None = None) -> str:
    if resets_at is None:
        return "Usage limit hit"
    zone = _zone(tz)
    local = resets_at.astimezone(zone) if zone else resets_at.astimezone()
    return f"Usage limit hit, resumes ~{local:%H:%M}"


# ---- claude_pool_status row ----------------------------------------------------------------------


def apply_pool_signal(session: Session, pool: str, signal: LimitSignal, tz: str | None = None, *,
                      tenant: str | None = None) -> ClaudePoolStatus | None:
    """Update the pool's ``claude_pool_status`` row for a limit/near-limit signal (transient signals are
    ignored). ``tenant`` is only for the log line."""
    if signal.kind == "transient":
        return None
    row = session.get(ClaudePoolStatus, pool, with_for_update=True)
    if row is None:
        row = ClaudePoolStatus(pool=pool)
        session.add(row)
    if signal.kind == "limit":
        row.state = ClaudeState.limited.value
        row.message = format_resume(signal.resets_at, tz)
    else:
        row.state = ClaudeState.near_limit.value
        row.message = "Close to the Claude usage limit"
    row.resets_at = signal.resets_at
    row.updated_at = utcnow()
    session.flush()
    log.info("limit", extra={"tenant": tenant, "pool": pool, "status": row.state,
                             "resets_at": row.resets_at.isoformat() if row.resets_at else None,
                             "shape": signal.shape})
    return row


def set_pool_ok(session: Session, pool: str) -> ClaudePoolStatus:
    row = session.get(ClaudePoolStatus, pool, with_for_update=True)
    if row is None:
        row = ClaudePoolStatus(pool=pool)
        session.add(row)
    row.state, row.resets_at, row.message, row.updated_at = ClaudeState.ok.value, None, "", utcnow()
    session.flush()
    return row


def read_pool_status(session: Session, pool: str, now: datetime | None = None) -> dict[str, Any]:
    """``{state, resets_at, message}``; ``limited`` with a past ``resets_at`` reads as ``ok``."""
    row = session.get(ClaudePoolStatus, pool)
    now = now or utcnow()
    if row is None:
        return {"state": ClaudeState.ok.value, "resets_at": None, "message": ""}
    if row.state != ClaudeState.ok and row.resets_at is not None and row.resets_at <= now:
        return {"state": ClaudeState.ok.value, "resets_at": None, "message": ""}
    return {"state": row.state, "resets_at": row.resets_at.isoformat() if row.resets_at else None,
            "message": row.message}
