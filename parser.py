"""Parser for the JSON API of disconnection.voe.com.ua.

The site returns one table per queue with 24 hour cells; each cell contains
``segments`` with ``start``/``size`` percentages and a ``level``:

    2 = заплановано, 3 = застосовано, 4 = завершено

This module is intentionally pure (no I/O) so it can be unit-tested with the
saved ``latest_raw_packets.json`` fixture.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from typing import Any

from timeutil import local_now, minutes_of_day, parse_ts

_LOGGER = logging.getLogger(__name__)

STATUS_POWER_ON = "power_on"                    # Світло є
STATUS_OUTAGE_SCHEDULED = "outage_scheduled"    # Заплановано
STATUS_OUTAGE_APPLIED = "outage_applied"        # Застосовано
STATUS_OUTAGE_FINISHED = "outage_finished"      # Завершено

OUTAGE_STATUSES = (
    STATUS_OUTAGE_SCHEDULED,
    STATUS_OUTAGE_APPLIED,
    STATUS_OUTAGE_FINISHED,
)

_STATUS_LABELS = {
    STATUS_POWER_ON: "Світло є",
    STATUS_OUTAGE_SCHEDULED: "Заплановано",
    STATUS_OUTAGE_APPLIED: "Застосовано",
    STATUS_OUTAGE_FINISHED: "Завершено",
}

_STATUS_NAMES_UA = {
    STATUS_POWER_ON: "Світло є",
    STATUS_OUTAGE_SCHEDULED: "Заплановано (відключення)",
    STATUS_OUTAGE_APPLIED: "Застосовано (відключено)",
    STATUS_OUTAGE_FINISHED: "Завершено (світло увімкнено)",
}

_STATUS_RANK = {
    STATUS_POWER_ON: 0,
    STATUS_OUTAGE_FINISHED: 1,
    STATUS_OUTAGE_SCHEDULED: 2,
    STATUS_OUTAGE_APPLIED: 3,
}


def parse_queue(text: str) -> tuple[str, int]:
    """Extract queue and main queue from text (e.g. 'Черга 3.2' -> ('3.2', 3))."""
    if not text:
        return "", 0
    match = re.search(r"Черга\s*([0-9]+(?:\.[0-9]+)?)", str(text), re.IGNORECASE)
    if not match:
        match = re.search(r"([1-6](?:\.[0-9]+)?)", str(text))
    if not match:
        return "", 0
    full = match.group(1).strip()
    try:
        main = int(full.split(".")[0])
    except ValueError:
        main = 0
    return full, main


def _segment_status(seg: dict[str, Any]) -> str:
    level = seg.get("level")
    try:
        level_num = int(level) if level is not None else None
    except (TypeError, ValueError):
        level_num = None

    if level_num == 4:
        return STATUS_OUTAGE_FINISHED
    if level_num == 3:
        return STATUS_OUTAGE_APPLIED
    if level_num in (1, 2):
        return STATUS_OUTAGE_SCHEDULED

    seg_type = str(seg.get("type") or "").lower()
    for number, status in (
        ("4", STATUS_OUTAGE_FINISHED),
        ("3", STATUS_OUTAGE_APPLIED),
        ("2", STATUS_OUTAGE_SCHEDULED),
    ):
        if number in seg_type and ("confirm" in seg_type or seg_type.startswith("l")):
            return status

    label = str(seg.get("label") or "").lower()
    if "застосовано" in label:
        return STATUS_OUTAGE_APPLIED
    if "завершено" in label:
        return STATUS_OUTAGE_FINISHED
    return STATUS_OUTAGE_SCHEDULED


def _segment_minutes(seg: dict[str, Any], hour_idx: int) -> tuple[int, int]:
    """Convert percentage based ``start``/``size`` into absolute day minutes."""
    hour_start = hour_idx * 60
    hour_end = hour_start + 60

    try:
        start_pct = float(seg.get("start") or 0)
    except (TypeError, ValueError):
        start_pct = 0.0
    try:
        size_pct = float(seg.get("size") or 100)
    except (TypeError, ValueError):
        size_pct = 100.0

    start_pct = min(max(start_pct, 0.0), 100.0)
    size_pct = min(max(size_pct, 0.0), 100.0)

    start_min = hour_start + int(round(start_pct / 100.0 * 60))
    end_min = start_min + int(round(size_pct / 100.0 * 60))
    return (
        max(hour_start, min(start_min, hour_end)),
        max(hour_start, min(end_min, hour_end)),
    )


def _hour_index(hour_text: Any, default: int) -> int | None:
    if isinstance(hour_text, str):
        match = re.match(r"\s*(\d{1,2})", hour_text)
        if match:
            value = int(match.group(1))
            if 0 <= value <= 23:
                return value
    if 0 <= default <= 23:
        return default
    return None


def _select_api_table(tables: list[Any], now: datetime) -> dict[str, Any] | None:
    today = now.strftime("%Y-%m-%d")

    def score(table: Any) -> int:
        if not isinstance(table, dict):
            return -1
        rows = table.get("rows") or []
        has_today = any(
            isinstance(row, dict)
            and (str(row.get("date") or "") == today or row.get("class") == "current_day")
            for row in rows
        )
        has_segments = any(
            isinstance(row, dict)
            and any(
                isinstance(cell, dict) and bool(cell.get("segments"))
                for cell in (row.get("cells") or [])
            )
            for row in rows
        )
        value = 0
        if has_today:
            value += 4
        if has_segments:
            value += 2
        if table.get("listnum"):
            value += 1
        return value

    tables = [table for table in tables if isinstance(table, dict)]
    if not tables:
        return None
    return max(tables, key=score)


def _select_api_row(rows: list[Any], now: datetime) -> dict[str, Any]:
    today = now.strftime("%Y-%m-%d")
    for row in rows:
        if isinstance(row, dict) and (
            str(row.get("date") or "") == today or row.get("class") == "current_day"
        ):
            return row
    for row in rows:
        if isinstance(row, dict):
            return row
    return {}


def _format_minutes(minutes: int, is_end: bool = False) -> str:
    if minutes >= 24 * 60:
        return "24:00"
    minutes = max(0, min(int(minutes), 24 * 60 - 1))
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _merge_minute_intervals(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve overlapping segments and merge adjacent ones of the same status.

    A cell can legitimately contain a planned segment (level 2) and an applied
    one (level 3) covering the same minutes.  Simple concatenation double
    counted the outage duration and printed two overlapping lines, so the
    timeline is rebuilt with a sweep over all boundary points; the "strongest"
    status wins on overlaps (applied > planned > finished).
    """
    if not raw:
        return []

    normalized: list[dict[str, Any]] = []
    for item in raw:
        try:
            start = int(item.get("start_min"))
            end = int(item.get("end_min"))
        except (TypeError, ValueError):
            continue
        start = max(0, min(start, 24 * 60))
        end = max(0, min(end, 24 * 60))
        if end <= start:
            continue
        normalized.append({
            "start_min": start,
            "end_min": end,
            "status": item.get("status") or STATUS_OUTAGE_SCHEDULED,
        })
    if not normalized:
        return []

    points = sorted({p for item in normalized for p in (item["start_min"], item["end_min"])})
    merged: list[dict[str, Any]] = []
    for start, end in zip(points, points[1:], strict=False):
        if end <= start:
            continue
        active = [
            item
            for item in normalized
            if item["start_min"] <= start and end <= item["end_min"]
        ]
        if not active:
            continue
        status = max(active, key=lambda item: _STATUS_RANK.get(item["status"], 0))["status"]
        if (
            merged
            and merged[-1]["status"] == status
            and merged[-1]["end_min"] == start
        ):
            merged[-1]["end_min"] = end
        else:
            merged.append({"start_min": start, "end_min": end, "status": status})

    result: list[dict[str, Any]] = []
    for item in merged:
        if item["status"] == STATUS_POWER_ON:
            continue
        result.append({
            **item,
            "start": _format_minutes(item["start_min"]),
            "end": _format_minutes(item["end_min"], is_end=True),
            "label": _STATUS_LABELS.get(item["status"], "Відключення"),
        })
    return result


def parse_voe_api_response(
    data: dict[str, Any],
    fallback_queue: str = "",
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Parse the JSON returned by ``/api/search.php``."""
    if not isinstance(data, dict) or data.get("ok") is False:
        return None

    tables = data.get("tables")
    if not isinstance(tables, list) or not tables:
        return None

    now = now or local_now()
    table = _select_api_table(tables, now)
    if table is None:
        return None

    message = table.get("message") if isinstance(table.get("message"), dict) else {}
    queue_raw = table.get("listnum") or message.get("queue")
    queue_detected = bool(queue_raw)
    effective_q = str(queue_raw).strip() if queue_raw else str(fallback_queue or "").strip()
    queue_str, main_queue_num = parse_queue(
        f"Черга {effective_q}" if effective_q else ""
    )

    rows = table.get("rows") if isinstance(table.get("rows"), list) else []
    row = _select_api_row(rows, now)
    row_is_today = bool(
        str(row.get("date") or "") == now.strftime("%Y-%m-%d")
        or row.get("class") == "current_day"
    )

    hourly_states: list[str] = [STATUS_POWER_ON] * 24
    raw_intervals: list[dict[str, Any]] = []

    cells = row.get("cells") if isinstance(row.get("cells"), list) else []
    for idx, cell in enumerate(cells[:24]):
        if not isinstance(cell, dict):
            continue
        hour_idx = _hour_index(cell.get("hour"), default=idx)
        if hour_idx is None:
            continue

        best_status = STATUS_POWER_ON
        for seg in cell.get("segments") or []:
            if not isinstance(seg, dict):
                continue
            status = _segment_status(seg)
            start_min, end_min = _segment_minutes(seg, hour_idx)
            if end_min <= start_min:
                continue
            raw_intervals.append({
                "start_min": start_min,
                "end_min": end_min,
                "status": status,
            })
            if _STATUS_RANK.get(status, 0) > _STATUS_RANK.get(best_status, 0):
                best_status = status
        hourly_states[hour_idx] = best_status

    intervals = _merge_minute_intervals(raw_intervals)

    # "Без світла сьогодні" must include outages that are already finished.
    total_minutes = sum(iv["end_min"] - iv["start_min"] for iv in intervals)
    total_outage_hours: Any = round(total_minutes / 60, 1)
    if float(total_outage_hours).is_integer():
        total_outage_hours = int(total_outage_hours)

    current = resolve_current_status({"date_iso": row.get("date"), "outage_intervals": intervals}, now)

    status_box_text = str(message.get("title") or "").strip()
    if not status_box_text:
        status_box_text = (
            "Активних відключень не знайдено" if not intervals
            else _STATUS_LABELS.get(current["code"], "Невідомо")
        )

    date_label = str(row.get("label") or "").strip()
    if not date_label:
        raw_date = str(row.get("date") or "").strip()
        if raw_date:
            try:
                date_label = datetime.strptime(raw_date, "%Y-%m-%d").strftime("%d.%m")
            except ValueError:
                date_label = raw_date
        else:
            date_label = now.strftime("%d.%m")

    return {
        "queue": queue_str,
        "main_queue": main_queue_num,
        "queue_detected": queue_detected,
        "date": date_label,
        "date_iso": str(row.get("date") or (now.strftime("%Y-%m-%d") if row_is_today else "")),
        "is_today": row_is_today,
        "current_status_code": current["code"],
        "current_status_ua": _STATUS_NAMES_UA.get(current["code"], "Невідомо"),
        "status_box_text": status_box_text,
        "status_message": {
            "title": message.get("title"),
            "text": message.get("text"),
            "type": message.get("type"),
            "from": message.get("from"),
            "to": message.get("to"),
        },
        "is_power_on": current["code"] in (STATUS_POWER_ON, STATUS_OUTAGE_FINISHED),
        "hourly_states": hourly_states,
        "outage_intervals": intervals,
        "total_outage_hours": total_outage_hours,
        "reserve": bool(table.get("reserve")),
        "available_dates": [
            r.get("date") for r in rows if isinstance(r, dict) and r.get("date")
        ],
        "source": "api",
        "updated_at": now.isoformat(timespec="seconds"),
    }


# ---------------------------------------------------------------------------
# Derived, time-dependent helpers (used by the bot formatter)
# ---------------------------------------------------------------------------

def resolve_current_status(
    sched: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Recompute the current status for the *display* moment.

    The value stored at scrape time goes stale within minutes, so the card must
    be rendered against ``now`` instead of trusting ``current_status_code``.
    """
    now = now or local_now()
    date_iso = str(sched.get("date_iso") or "").strip()
    is_today = (date_iso == now.strftime("%Y-%m-%d")) if date_iso else True

    code = STATUS_POWER_ON
    current: dict[str, Any] | None = None
    now_min = now.hour * 60 + now.minute

    if is_today:
        for interval in sched.get("outage_intervals") or []:
            start = interval.get("start_min")
            end = interval.get("end_min")
            if start is None:
                start = minutes_of_day(interval.get("start"))
            if end is None:
                end = minutes_of_day(interval.get("end"))
            if start is None or end is None:
                continue
            if start <= now_min < end:
                status = interval.get("status") or STATUS_OUTAGE_SCHEDULED
                if _STATUS_RANK.get(status, 0) > _STATUS_RANK.get(code, 0):
                    code = status
                    current = interval

    return {
        "code": code,
        "label": _STATUS_LABELS.get(code, "Невідомо"),
        "name": _STATUS_NAMES_UA.get(code, "Невідомо"),
        "is_today": is_today,
        "interval": current,
    }


def summarize_intervals(
    sched: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return ``total_hours``, ``remaining_hours`` and the next upcoming interval."""
    now = now or local_now()
    now_min = now.hour * 60 + now.minute
    is_today = resolve_current_status(sched, now)["is_today"]

    total_minutes = 0
    remaining_minutes = 0
    next_interval: dict[str, Any] | None = None

    for interval in sched.get("outage_intervals") or []:
        start = interval.get("start_min")
        end = interval.get("end_min")
        if start is None:
            start = minutes_of_day(interval.get("start"))
        if end is None:
            end = minutes_of_day(interval.get("end"))
        if start is None or end is None or end <= start:
            continue

        total_minutes += end - start
        if not is_today:
            remaining_minutes += end - start
            continue
        if end <= now_min:
            continue
        remaining_minutes += end - start
        status = interval.get("status") or STATUS_OUTAGE_SCHEDULED
        if status in (STATUS_OUTAGE_SCHEDULED, STATUS_OUTAGE_APPLIED) and (
            next_interval is None or start < (next_interval.get("start_min") or 0)
        ):
            next_interval = interval

    return {
        "total_hours": _as_hours(total_minutes),
        "remaining_hours": _as_hours(remaining_minutes),
        "next_interval": next_interval,
        "is_today": is_today,
    }


def _as_hours(minutes: int) -> float | int:
    hours = round(minutes / 60, 1)
    return int(hours) if float(hours).is_integer() else hours


def schedule_hash(sched: dict[str, Any]) -> str:
    """Stable fingerprint of a schedule for change notifications."""
    payload = {
        "date": sched.get("date_iso") or sched.get("date"),
        "queue": sched.get("queue"),
        "intervals": [
            [iv.get("start"), iv.get("end"), iv.get("status")]
            for iv in sched.get("outage_intervals") or []
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def schedule_freshness(sched: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Is the cached schedule for today and how old is it?"""
    now = now or local_now()
    parsed = parse_ts(sched.get("updated_at"))
    age = (now - parsed).total_seconds() if parsed else None
    date_iso = str(sched.get("date_iso") or "")
    return {
        "age_seconds": age,
        "is_today": date_iso == now.strftime("%Y-%m-%d") if date_iso else True,
        "updated_at": parsed,
    }


__all__ = [
    "STATUS_POWER_ON",
    "STATUS_OUTAGE_SCHEDULED",
    "STATUS_OUTAGE_APPLIED",
    "STATUS_OUTAGE_FINISHED",
    "OUTAGE_STATUSES",
    "parse_queue",
    "parse_voe_api_response",
    "resolve_current_status",
    "summarize_intervals",
    "schedule_hash",
    "schedule_freshness",
]
