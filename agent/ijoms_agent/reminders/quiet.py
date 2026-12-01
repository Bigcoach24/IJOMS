"""Quiet hours: no unprompted message between quiet_hours[0] and quiet_hours[1] local time
(default 21:00 to 08:00, Africa/Lagos). A send that falls inside is moved to the end of the window."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TZ = "Africa/Lagos"


def zone(name: str | None) -> tzinfo:
    try:
        return ZoneInfo(name or DEFAULT_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TZ)


def _hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def in_quiet_hours(now: datetime, quiet: tuple[str, str], tz: str | None = DEFAULT_TZ) -> bool:
    start, end = _hhmm(quiet[0]), _hhmm(quiet[1])
    if start == end:
        return False
    t = now.astimezone(zone(tz)).time().replace(tzinfo=None)
    if start > end:  # wraps midnight (21:00 -> 08:00)
        return t >= start or t < end
    return start <= t < end


def next_allowed(now: datetime, quiet: tuple[str, str], tz: str | None = DEFAULT_TZ) -> datetime | None:
    """None when ``now`` is outside quiet hours; else the UTC time the quiet window ends."""
    if not in_quiet_hours(now, quiet, tz):
        return None
    local = now.astimezone(zone(tz))
    end = _hhmm(quiet[1])
    candidate = local.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    if candidate <= local:
        candidate = (local + timedelta(days=1)).replace(hour=end.hour, minute=end.minute, second=0,
                                                        microsecond=0)
    return candidate.astimezone(UTC)


__all__ = ["DEFAULT_TZ", "in_quiet_hours", "next_allowed", "zone"]
