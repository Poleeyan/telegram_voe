"""User-facing message formatting (Telegram HTML).

Every dynamic value coming from the site or from a user profile is escaped:
site labels (city/street names) can contain ``&`` or ``<`` which would break
``parse_mode=HTML`` and make the bot's "progress" message freeze.
"""
from __future__ import annotations

from datetime import datetime
from html import escape
from typing import Any

from parser import (
    OUTAGE_STATUSES,
    STATUS_OUTAGE_APPLIED,
    STATUS_OUTAGE_FINISHED,
    STATUS_OUTAGE_SCHEDULED,
    resolve_current_status,
    schedule_freshness,
    summarize_intervals,
)
from timeutil import human_age, local_now, minutes_of_day

STATUS_EMOJI = {
    "power_on": "🟢",
    STATUS_OUTAGE_SCHEDULED: "🟡",
    STATUS_OUTAGE_APPLIED: "🔴",
    STATUS_OUTAGE_FINISHED: "⚪",
}

STATUS_BADGE = {
    STATUS_OUTAGE_SCHEDULED: "🟡 Заплановано",
    STATUS_OUTAGE_APPLIED: "🔴 Застосовано",
    STATUS_OUTAGE_FINISHED: "⚪ Завершено",
}

_WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]


def esc(value: Any) -> str:
    return escape(str(value if value is not None else ""), quote=False)


def _queue_label(sched: dict[str, Any], profile: dict[str, Any] | None) -> str:
    queue = str(sched.get("queue") or "").strip()
    source = "з сайту" if sched.get("queue_detected") else ""
    if not queue and profile:
        queue = str(profile.get("queue") or "").strip()
        source = "з профілю" if queue else ""
    if not queue:
        return "не визначено"
    return f"{esc(queue)} <i>({source})</i>" if source else esc(queue)


def _date_label(sched: dict[str, Any], now: datetime) -> str:
    raw = str(sched.get("date") or "").strip()
    if not raw:
        return f"{_WEEKDAYS[now.weekday()]} {now.strftime('%d.%m')}"
    if any(raw.startswith(day) for day in _WEEKDAYS):
        return esc(raw)

    prefix = ""
    date_iso = str(sched.get("date_iso") or "").strip()
    if date_iso:
        try:
            prefix = _WEEKDAYS[datetime.strptime(date_iso, "%Y-%m-%d").weekday()]
        except ValueError:
            prefix = ""
    if not prefix:
        try:
            prefix = _WEEKDAYS[datetime.strptime(raw, "%d.%m").replace(year=now.year).weekday()]
        except ValueError:
            prefix = _WEEKDAYS[now.weekday()]
    return esc(f"{prefix} {raw}")


def _hours(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "0"
    return str(int(number)) if number.is_integer() else f"{number:g}"


def _interval_range(interval: dict[str, Any]) -> str:
    return f"{esc(interval.get('start'))} – {esc(interval.get('end'))}"


def _minutes_until(interval: dict[str, Any], now: datetime) -> int | None:
    start = interval.get("start_min")
    if start is None:
        start = minutes_of_day(interval.get("start"))
    if start is None:
        return None
    return int(start) - (now.hour * 60 + now.minute)


def format_schedule_message(
    sched: dict[str, Any],
    profile: dict[str, Any] | None = None,
    now: datetime | None = None,
    from_cache: bool = False,
) -> str:
    """Render the single compact schedule card used by /schedule and /update."""
    now = now or local_now()
    current = resolve_current_status(sched, now)
    summary = summarize_intervals(sched, now)
    freshness = schedule_freshness(sched, now)

    cur_hour = now.hour
    next_hour = cur_hour + 1 if cur_hour < 23 else 24
    hour_range = f"{cur_hour:02d}:00–{next_hour:02d}:00"
    if current.get("interval"):
        period = _interval_range(current["interval"])
    else:
        period = hour_range

    lines: list[str] = [
        "📊 <b>Графік відключень Вінниця ОблЕнерго</b>",
        f"🏢 Черга: {_queue_label(sched, profile)}",
        f"📅 <i>Дата: {_date_label(sched, now)}</i>",
        "",
        (
            f"{STATUS_EMOJI.get(current['code'], '🟢')} "
            f"<b>Поточний стан ({period}):</b> {esc(current['label'])}"
        ),
    ]

    total = summary["total_hours"]
    remaining = summary["remaining_hours"]
    if not summary["is_today"]:
        lines.append(f"⏳ <b>Без світла:</b> {_hours(total)} год.")
    elif remaining and remaining != total:
        lines.append(
            f"⏳ <b>Без світла сьогодні:</b> {_hours(total)} год. "
            f"<i>({_hours(remaining)} ще попереду)</i>"
        )
    else:
        lines.append(f"⏳ <b>Без світла сьогодні:</b> {_hours(total)} год.")

    next_interval = summary.get("next_interval")
    if summary["is_today"] and next_interval:
        until = _minutes_until(next_interval, now)
        if until is not None:
            if until <= 0:
                countdown = "зараз"
            elif until < 60:
                countdown = f"через {until} хв"
            else:
                hours, minutes = divmod(until, 60)
                countdown = f"через {hours} год {minutes} хв" if minutes else f"через {hours} год"
            lines.append(
                f"⏭ <b>Наступне:</b> {_interval_range(next_interval)} "
                f"<i>({countdown})</i>"
            )

    lines.extend([
        "",
        "ℹ️ <b>Позначення:</b>",
        "🟢 Світло є | 🟡 Заплановано | 🔴 Застосовано | ⚪ Завершено",
        "",
        "⚡ <b>Інтервали відключень:</b>",
    ])

    intervals = sched.get("outage_intervals") or []
    if intervals:
        for interval in intervals:
            badge = STATUS_BADGE.get(
                str(interval.get("status") or ""), "🔴 Застосовано"
            )
            lines.append(f"• {_interval_range(interval)}: {badge}")
    else:
        lines.append("• Відключень не заплановано")

    if not freshness["is_today"]:
        lines.append("")
        lines.append("⚠️ <b>Це графік не за сьогодні.</b> Натисніть «🔄 Оновити розклад».")

    updated_at = freshness["updated_at"]
    if updated_at:
        stamp = updated_at.strftime("%d.%m %H:%M")
        age = human_age(updated_at, now)
        suffix = f" ({age})" if age else ""
        if from_cache:
            suffix += " · з кешу"
        lines.append("")
        lines.append(f"🕒 <i>Оновлено: {stamp}{esc(suffix)}</i>")
        if freshness["age_seconds"] is not None and freshness["age_seconds"] > 3600:
            lines.append(
                "⚠️ <i>Дані можуть бути застарілі — оновіть розклад.</i>"
            )

    return "\n".join(lines)


def format_status_message(sched: dict[str, Any], now: datetime | None = None) -> str:
    """One-line current status (used for quick answers)."""
    now = now or local_now()
    current = resolve_current_status(sched, now)
    emoji = STATUS_EMOJI.get(current["code"], "🟢")
    return f"{emoji} <b>{esc(current['label'])}</b>"


def format_change_notification(
    sched: dict[str, Any],
    profile: dict[str, Any] | None = None,
    previous_status: str | None = None,
    now: datetime | None = None,
) -> str:
    """Notification sent by the scheduler when a queue's data changes."""
    now = now or local_now()
    current = resolve_current_status(sched, now)
    summary = summarize_intervals(sched, now)

    title = "🔄 <b>Оновився графік відключень</b>"
    if previous_status and previous_status != current["code"]:
        title = "⚡ <b>Зміна стану живлення</b>"

    lines = [
        title,
        f"🏢 Черга: {_queue_label(sched, profile)}",
        f"📅 <i>{_date_label(sched, now)}</i>",
        "",
        f"{STATUS_EMOJI.get(current['code'], '🟢')} Зараз: <b>{esc(current['label'])}</b>",
        f"⏳ Без світла: <b>{_hours(summary['total_hours'])} год.</b>",
    ]

    intervals = [iv for iv in sched.get("outage_intervals") or [] if iv.get("status") in OUTAGE_STATUSES]
    if intervals:
        parts = [
            f"{_interval_range(iv)} {STATUS_EMOJI.get(str(iv.get('status')), '')}".strip()
            for iv in intervals
        ]
        lines.append("⚡ " + " · ".join(parts))

    next_interval = summary.get("next_interval")
    if summary["is_today"] and next_interval:
        until = _minutes_until(next_interval, now)
        if until is not None and until > 0:
            lines.append(f"⏭ Наступне: {_interval_range(next_interval)} (через {until} хв)")

    lines.append("")
    lines.append("<i>Деталі: /schedule</i>")
    return "\n".join(lines)


__all__ = [
    "esc",
    "format_schedule_message",
    "format_status_message",
    "format_change_notification",
    "STATUS_EMOJI",
    "STATUS_BADGE",
]
