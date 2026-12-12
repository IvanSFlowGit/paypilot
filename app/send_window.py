# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""Hold a weekend approval until Monday morning in the payer's timezone. Arithmetic only.

Weekends only: public holidays are not known here.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

SEND_HOUR = 9


def zone(name: str) -> ZoneInfo:
    """The named IANA zone, UTC when unset. An unknown name raises ``ValueError``."""
    key = (name or "").strip() or "UTC"
    try:
        return ZoneInfo(key)
    except (KeyError, ValueError, OSError):
        raise ValueError("send timezone: not an IANA timezone name, e.g. Europe/London") from None


def next_send_at(now: datetime, tz_name: str) -> datetime | None:
    """None on a weekday (send now). On a Saturday or Sunday, Monday 09:00 local, returned in UTC."""
    tz = zone(tz_name)
    local = now.astimezone(tz)
    if local.weekday() < 5:
        return None
    monday = local.date() + timedelta(days=7 - local.weekday())
    return datetime.combine(monday, time(SEND_HOUR), tzinfo=tz).astimezone(UTC)


def local_text(when: datetime, tz_name: str) -> str:
    """``Monday 14 December at 09:00 (Europe/London)``."""
    local = when.astimezone(zone(tz_name))
    name = (tz_name or "").strip() or "UTC"
    return f"{local.strftime('%A')} {local.day} {local.strftime('%B at %H:%M')} ({name})"
