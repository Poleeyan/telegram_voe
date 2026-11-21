"""Timezone-aware helpers.

The bot must not depend on the host timezone: a VPS usually runs in UTC while
the site and the users live in Europe/Kyiv.  All timestamps stored in SQLite
are naive ISO strings in the *configured* timezone (kept naive for backwards
compatibility with existing databases).
"""
from __future__ import annotations

import logging
from datetime import datetime

from config import TIMEZONE

_LOGGER = logging.getLogger(__name__)

try:  # zoneinfo needs the tzdata package on Windows
    from zoneinfo import ZoneInfo

    _TZ = ZoneInfo(TIMEZONE)
except Exception:  # pragma: no cover - falls back to host time
    _TZ = None
    _LOGGER.warning(
        "Timezone %s is unavailable (install tzdata on Windows); "
        "falling back to the host clock.",
        TIMEZONE,
    )


def local_now() -> datetime:
    """Current time in the configured timezone (naive)."""
    if _TZ is None:
        return datetime.now()
    return datetime.now(_TZ).replace(tzinfo=None)


def local_today() -> str:
    return local_now().strftime("%Y-%m-%d")


def iso_now() -> str:
    return local_now().isoformat(timespec="seconds")


def parse_ts(value: object) -> datetime | None:
    """Parse an ISO timestamp; accepts naive and aware values.

    Aware values are converted to the configured timezone and returned naive.
    """
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip())
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is not None:
        if _TZ is not None:
            dt = dt.astimezone(_TZ).replace(tzinfo=None)
        else:
            dt = dt.replace(tzinfo=None)
    return dt


def age_seconds(value: object, now: datetime | None = None) -> float | None:
    dt = parse_ts(value)
    if dt is None:
        return None
    return ((now or local_now()) - dt).total_seconds()


def human_age(value: object, now: datetime | None = None) -> str:
    """Return a short Ukrainian "N хв тому" label."""
    seconds = age_seconds(value, now)
    if seconds is None:
        return ""
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return "щойно"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} хв тому"
    hours = int(minutes // 60)
    if hours < 24:
        return f"{hours} год тому"
    return f"{hours // 24} дн. тому"


def format_dt(value: object, fmt: str = "%d.%m %H:%M") -> str:
    dt = parse_ts(value)
    return dt.strftime(fmt) if dt else ""


def minutes_of_day(hhmm: object) -> int | None:
    """'16:30' -> 990, '24:00' -> 1440."""
    text = str(hhmm or "").strip()
    if not text or ":" not in text:
        return None
    try:
        hours, minutes = text.split(":", 1)
        total = int(hours) * 60 + int(minutes)
    except (TypeError, ValueError):
        return None
    if total < 0 or total > 24 * 60:
        return None
    return total


__all__ = [
    "local_now",
    "local_today",
    "iso_now",
    "parse_ts",
    "age_seconds",
    "human_age",
    "format_dt",
    "minutes_of_day",
]
