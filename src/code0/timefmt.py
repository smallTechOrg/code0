"""Time formatting shared by the server and the build worker (DB-free; spec/architecture.md → M10)."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def iso(dt: datetime | None) -> str | None:
    """A timestamp as UTC ISO-8601 (``None`` stays ``None``; a naive value is taken as UTC)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def resume_label(paused_until: datetime, tz: str | None) -> str:
    """``HH:MM`` of ``paused_until`` in ``tz`` (the server's local zone when ``tz`` is unset/unknown)."""
    try:
        zone = ZoneInfo(tz) if tz else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    local = paused_until.astimezone(zone) if zone else paused_until.astimezone()
    return f"{local:%H:%M}"
