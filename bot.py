"""Telegram bot for VOE (Vinnytsiaoblenergo outage monitor)."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import (
    CACHE_TTL_SECONDS,
    TELEGRAM_BOT_TOKEN,
    get_admin_chats,
    is_chat_allowed,
)
from formatting import esc, format_schedule_message, format_status_message
from parser import schedule_freshness
from scraper import is_scraping, scrape_voe
from storage import (
    allow_site_address,
    clear_user_profile,
    debug_snapshot,
    load_schedule_for_profile,
    load_user_profile,
    save_user_profile,
)

_LOGGER = logging.getLogger(__name__)

# Reply keyboard labels (persistent bottom buttons)
BTN_SCHEDULE_MENU = "📊 Графік"
BTN_SETTINGS_MENU = "⚙️ Налаштування"

# Inline menu labels
BTN_SCHEDULE = "📊 Графік"
BTN_UPDATE = "🔄 Оновити розклад"
BTN_ADDRESS = "📍 Моя адреса / Черга"

UPDATE_COOLDOWN_SECONDS = 15

# Dedicated pool: Telegram handlers must not compete for the default executor.
_SCRAPE_EXECUTOR = None  # created lazily inside the running loop
_LAST_UPDATE: dict[int, float] = {}


def _executor():
    global _SCRAPE_EXECUTOR
    if _SCRAPE_EXECUTOR is None:
        from concurrent.futures import ThreadPoolExecutor

        _SCRAPE_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="voe-bot")
    return _SCRAPE_EXECUTOR


def _is_admin(chat_id: int) -> bool:
    return int(chat_id) in get_admin_chats()


def _is_profile_configured(profile: dict[str, Any]) -> bool:
    """Check if the user has configured an address or account."""
    if not profile:
        return False
    has_address = bool(
        str(profile.get("settlement") or "").strip()
        and str(profile.get("street") or "").strip()
    )
    has_account = bool(
        str(profile.get("account_number") or "").strip()
        or str(profile.get("eic") or "").strip()
    )
    has_site_ids = bool(
        str(profile.get("city_id") or "").strip()
        and str(profile.get("street_id") or "").strip()
    )
    return has_address or has_account or has_site_ids


def get_main_reply_keyboard() -> ReplyKeyboardMarkup:
    keyboard = [
        [KeyboardButton(BTN_SCHEDULE_MENU), KeyboardButton(BTN_SETTINGS_MENU)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


# ---------------------------------------------------------------------------
# Scrape with progress
# ---------------------------------------------------------------------------

async def _run_scrape_with_progress(
    status_msg,
    *,
    headless: bool,
    interactive: bool,
    profile: dict | None = None,
) -> dict:
    """Run the sync scraper in a worker thread and stream progress to Telegram."""
    loop = asyncio.get_running_loop()
    progress_queue: asyncio.Queue = asyncio.Queue()

    def report(text: str) -> None:
        loop.call_soon_threadsafe(progress_queue.put_nowait, text)

    async def consumer() -> None:
        last_text = None
        last_edit = 0.0
        while True:
            text = await progress_queue.get()
            if text is None:
                break
            if text == last_text:
                continue
            # Telegram allows roughly one edit per second per chat.
            wait_for = 1.1 - (time.monotonic() - last_edit)
            if wait_for > 0:
                await asyncio.sleep(wait_for)
            last_text = text
            last_edit = time.monotonic()
            try:
                await status_msg.edit_text(text, parse_mode=ParseMode.HTML)
            except RetryAfter as err:
                await asyncio.sleep(float(getattr(err, "retry_after", 1)) + 0.5)
            except Exception as err:  # noqa: BLE001 - progress is best-effort
                _LOGGER.debug("Could not update progress message: %s", err)

    consumer_task = asyncio.create_task(consumer())
    try:
        result = await loop.run_in_executor(
            _executor(),
            lambda: scrape_voe(
                headless=headless,
                interactive_solve=interactive,
                progress=report,
                profile=profile,
            ),
        )
    finally:
        try:
            loop.call_soon_threadsafe(progress_queue.put_nowait, None)
        except Exception:
            pass
        await consumer_task
    return result


# ---------------------------------------------------------------------------
# Keyboards
# ---------------------------------------------------------------------------

def _first_setup_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📍 Вказати адресу", callback_data="set_address")],
        [InlineKeyboardButton("🔢 Вказати особовий рахунок", callback_data="set_account")],
    ])


def _first_setup_text() -> str:
    return (
        "👋 <b>Вітаю у боті Вінницяобленерго!</b>\n\n"
        "Щоб показувати графік відключень, <b>першим ділом вкажіть вашу адресу або особовий рахунок</b>:\n\n"
        "📍 <b>Адреса</b> — населений пункт, вулиця, будинок (напр. <code>Вінниця, Тестова, 12</code>)\n"
        "🔢 <b>Особовий рахунок</b> — номер рахунку з квитанції\n\n"
        "<i>Сайт автоматично визначить вашу чергу при першому пошуку.</i>\n\n"
        "Оберіть зручний спосіб нижче:"
    )


def _display_city_label(value: str) -> str:
    text = str(value or "").strip()
    if text.endswith(")") and " (" in text:
        text = text.split(" (", 1)[0].strip()
    return text


def _parse_address_text(text: str) -> dict:
    """Parse 'Місто, Вулиця, Будинок' (also 'Вулиця 1' without a comma)."""
    raw = (text or "").replace(";", ",").strip()
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        return {}

    city = parts[0]
    if len(parts) == 1:
        return {"settlement": city, "street": "", "house": ""}

    if len(parts) == 2:
        street = parts[1]
        house = ""
        match = re.match(
            r"^(.*?)[\s,]+(\d+[0-9A-Za-zА-Яа-яІіЇїЄєҐґ/-]*)$",
            street,
        )
        if match and match.group(1).strip():
            street = match.group(1).strip()
            house = match.group(2).strip()
        return {"settlement": city, "street": street, "house": house}

    return {
        "settlement": city,
        "street": ", ".join(parts[1:-1]),
        "house": parts[-1],
    }


def _apply_address_to_profile(profile: dict, text: str, chat_id: int | None = None) -> tuple:
    """Store a parsed address in the profile. Returns (ok, reply_text)."""
    parsed = _parse_address_text(text)
    city = parsed.get("settlement", "")
    street = parsed.get("street", "")
    house = parsed.get("house", "")

    if not city or not street:
        return False, (
            "❌ <b>Не вдалося розпізнати адресу.</b>\n\n"
            "Надішліть у форматі:\n"
            "<code>Місто, Вулиця, Номер будинку</code>\n"
            "<i>Наприклад: Вінниця, Тестова, 12</i>"
        )

    profile["settlement"] = city
    profile["street"] = street
    profile["house"] = house
    for key in (
        "city_id", "city_label", "street_id", "street_label",
        "house_id", "house_label",
    ):
        profile[key] = ""
    profile["eic"] = ""
    profile["account_number"] = ""
    profile["queue"] = ""
    save_user_profile(profile, chat_id=chat_id)
    allow_site_address()

    house_line = esc(house) if house else "<i>не вказано</i>"
    return True, (
        "✅ <b>Адресу збережено:</b>\n"
        f"📍 {esc(city)}, {esc(street)}, {house_line}\n\n"
        "Тепер натисніть <b>🔄 Оновити розклад</b> (/update)."
    )


def _address_choice_keyboard(choices: list) -> InlineKeyboardMarkup:
    rows = []
    for index, item in enumerate(choices):
        label = str(item.get("label") or "—")
        if len(label) > 60:
            label = label[:57] + "…"
        rows.append([InlineKeyboardButton(label, callback_data=f"addr|{index}")])
    rows.append([InlineKeyboardButton("✖️ Скасувати", callback_data="addr|cancel")])
    return InlineKeyboardMarkup(rows)


def _main_menu_text(profile: dict[str, Any]) -> str:
    if profile.get("settlement") and profile.get("street"):
        addr = f"{profile.get('settlement')}, {profile.get('street')}"
        if profile.get("house"):
            addr += f", {profile.get('house')}"
    elif profile.get("account_number"):
        addr = f"рах. {profile.get('account_number')}"
    elif profile.get("queue"):
        addr = f"Черга {profile.get('queue')}"
    else:
        addr = "не налаштовано"

    notif = "🔔 Увімкнено" if profile.get("notifications", True) else "🔕 Вимкнено"

    return (
        "📊 <b>Головне меню ВОЕ</b>\n\n"
        f"📍 <b>Прив'язка:</b> {esc(addr)}\n"
        f"🔔 <b>Сповіщення:</b> {notif}\n\n"
        "Оберіть розділ:"
    )


def _main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(BTN_SCHEDULE_MENU, callback_data="menu_schedule")],
        [InlineKeyboardButton(BTN_SETTINGS_MENU, callback_data="menu_settings")],
    ])


def _schedule_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(BTN_SCHEDULE, callback_data="action_schedule")],
        [InlineKeyboardButton(BTN_UPDATE, callback_data="action_update")],
        [InlineKeyboardButton("⬅️ Головне меню", callback_data="menu_main")],
    ])


def _settings_menu_keyboard(profile: dict[str, Any]) -> InlineKeyboardMarkup:
    notif_text = (
        "🔔 Сповіщення: Увімкнено"
        if profile.get("notifications", True)
        else "🔕 Сповіщення: Вимкнено"
    )
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(BTN_ADDRESS, callback_data="action_address")],
        [InlineKeyboardButton(notif_text, callback_data="toggle_notifications")],
        [InlineKeyboardButton("🗑️ Очистити збережені дані", callback_data="action_clear")],
        [InlineKeyboardButton("⬅️ Головне меню", callback_data="menu_main")],
    ])


def _after_scrape_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(BTN_UPDATE, callback_data="action_update")],
        [InlineKeyboardButton("⬅️ Головне меню", callback_data="menu_main")],
    ])


def _cached_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Оновити примусово", callback_data="action_update_force")],
        [InlineKeyboardButton("⬅️ Головне меню", callback_data="menu_main")],
    ])


def _clear_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🗑️ Так, видалити", callback_data="clear|yes"),
            InlineKeyboardButton("✖️ Скасувати", callback_data="clear|no"),
        ],
    ])


async def _send_menu(update: Update, text: str, keyboard: InlineKeyboardMarkup) -> None:
    """Show a menu, editing the current callback message when possible."""
    message = update.effective_message
    if not message:
        return
    if update.callback_query:
        try:
            await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
            return
        except Exception as err:
            _LOGGER.debug("Could not edit menu message: %s", err)
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


async def _show_address_choice(status_msg, context, res: dict) -> None:
    """Ask the user to pick one of the exact site suggestions."""
    choices = res.get("choices") or []
    context.user_data["address_choice"] = {
        "stage": res.get("stage"),
        "query": res.get("query"),
        "choices": choices,
    }
    stage_name = {
        "city": "населений пункт",
        "street": "вулицю",
        "house": "будинок",
    }.get(res.get("stage"), "адресу")

    lines = [
        f"❓ <b>Уточніть {stage_name}</b>",
        f"За запитом «{esc(res.get('query', ''))}» на сайті є кілька варіантів:",
        "",
    ]
    for index, item in enumerate(choices, start=1):
        lines.append(f"{index}. {esc(item.get('label', '—'))}")
    lines.append("")
    lines.append("Оберіть правильний варіант кнопкою нижче.")

    await status_msg.edit_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=_address_choice_keyboard(choices),
    )


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start. Prompts for setup if the profile is not configured."""
    if not update.effective_chat or not is_chat_allowed(update.effective_chat.id):
        return
    message = update.effective_message
    if not message:
        return
    context.user_data.pop("input_state", None)

    chat_id = update.effective_chat.id
    profile = load_user_profile(chat_id=chat_id)

    if not _is_profile_configured(profile):
        await message.reply_text(
            _first_setup_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=_first_setup_keyboard(),
        )
        return

    await message.reply_text(
        _main_menu_text(profile),
        parse_mode=ParseMode.HTML,
        reply_markup=get_main_reply_keyboard(),
    )
    await message.reply_text(
        "Оберіть дію:",
        parse_mode=ParseMode.HTML,
        reply_markup=_main_menu_keyboard(),
    )


async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not is_chat_allowed(update.effective_chat.id):
        return
    context.user_data.pop("input_state", None)
    profile = load_user_profile(chat_id=update.effective_chat.id)
    await _send_menu(update, _main_menu_text(profile), _main_menu_keyboard())


async def _show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    profile = load_user_profile(chat_id=chat_id)
    await _send_menu(update, _main_menu_text(profile), _main_menu_keyboard())


async def cmd_schedule_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not is_chat_allowed(update.effective_chat.id):
        return
    await _send_menu(update, "📊 <b>Графік</b>\n\nОберіть дію:", _schedule_menu_keyboard())


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not is_chat_allowed(update.effective_chat.id):
        return
    profile = load_user_profile(chat_id=update.effective_chat.id)
    await _send_menu(
        update,
        "⚙️ <b>Налаштування</b>\n\nОберіть дію:",
        _settings_menu_keyboard(profile),
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not is_chat_allowed(update.effective_chat.id):
        return
    text = (
        "ℹ️ <b>Команди</b>\n\n"
        "/start — головне меню\n"
        "/schedule — графік на сьогодні\n"
        "/status — поточний стан\n"
        "/update — оновити розклад з сайту\n"
        "/address — адреса, черга, особовий рахунок\n"
        "/settings — сповіщення та дані\n"
        "/clear — видалити збережені дані\n"
        "/help — ця довідка\n\n"
        "Адресу також можна надіслати одним повідомленням:\n"
        "<code>Вінниця, Тестова, 12</code>"
    )
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=get_main_reply_keyboard()
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Quick current status."""
    if not update.effective_chat or not is_chat_allowed(update.effective_chat.id):
        return
    message = update.effective_message
    if not message:
        return
    profile = load_user_profile(chat_id=update.effective_chat.id)
    if not _is_profile_configured(profile):
        await message.reply_text(
            "📍 <b>Спочатку вкажіть вашу адресу або особовий рахунок.</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=_first_setup_keyboard(),
        )
        return
    sched = load_schedule_for_profile(profile)
    if not sched:
        await message.reply_text(
            "⚠️ <b>Графік ще не завантажено.</b>\n"
            "Натисніть <b>🔄 Оновити розклад</b> або /update.",
            parse_mode=ParseMode.HTML,
        )
        return
    await message.reply_text(
        format_status_message(sched),
        parse_mode=ParseMode.HTML,
        reply_markup=_schedule_menu_keyboard(),
    )


async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /schedule: the unified schedule card."""
    if not update.effective_chat or not is_chat_allowed(update.effective_chat.id):
        return
    message = update.effective_message
    if not message:
        return

    context.user_data.pop("input_state", None)
    chat_id = update.effective_chat.id
    profile = load_user_profile(chat_id=chat_id)

    if not _is_profile_configured(profile):
        await message.reply_text(
            "📍 <b>Спочатку вкажіть вашу адресу або особовий рахунок.</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=_first_setup_keyboard(),
        )
        return

    sched = load_schedule_for_profile(profile)
    if not sched:
        await message.reply_text(
            "⚠️ <b>Графік ще не завантажено.</b>\n"
            "Натисніть <b>🔄 Оновити розклад</b> або /update.",
            parse_mode=ParseMode.HTML,
            reply_markup=_schedule_menu_keyboard(),
        )
        return

    freshness = schedule_freshness(sched)
    text = format_schedule_message(
        sched, profile=profile, from_cache=freshness["age_seconds"] is not None
    )
    keyboard = _after_scrape_keyboard()
    if update.callback_query:
        try:
            await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
            return
        except Exception:
            pass
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


async def _run_update(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    force: bool = False,
) -> None:
    """Scrape the site (or serve a fresh cache) and show the result."""
    if not update.effective_chat or not is_chat_allowed(update.effective_chat.id):
        return
    message = update.effective_message
    if not message:
        return

    context.user_data.pop("input_state", None)
    chat_id = update.effective_chat.id
    profile = load_user_profile(chat_id=chat_id)

    if not _is_profile_configured(profile):
        await message.reply_text(
            "📍 <b>Спочатку вкажіть вашу адресу або особовий рахунок.</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=_first_setup_keyboard(),
        )
        return

    now_ts = time.monotonic()
    last = _LAST_UPDATE.get(chat_id, 0.0)
    if not force and now_ts - last < UPDATE_COOLDOWN_SECONDS:
        wait = int(UPDATE_COOLDOWN_SECONDS - (now_ts - last)) + 1
        await message.reply_text(
            f"⏳ Зачекайте {wait} с перед наступним оновленням.",
            parse_mode=ParseMode.HTML,
        )
        return
    _LAST_UPDATE[chat_id] = now_ts

    # Fresh cache for this exact profile: serve instantly.
    if not force:
        cached = load_schedule_for_profile(profile)
        freshness = schedule_freshness(cached) if cached else None
        if (
            cached
            and freshness
            and freshness["is_today"]
            and freshness["age_seconds"] is not None
            and freshness["age_seconds"] < CACHE_TTL_SECONDS
        ):
            await message.reply_text(
                format_schedule_message(cached, profile=profile, from_cache=True),
                parse_mode=ParseMode.HTML,
                reply_markup=_cached_keyboard(),
            )
            return

    wait_msg = (
        "⏳ <i>Зараз виконується інше оновлення. Очікую черги…</i>"
        if is_scraping()
        else "⏳ <i>Запитую сайт Вінницяобленерго та забираю графік…</i>"
    )
    status_msg = await message.reply_text(wait_msg, parse_mode=ParseMode.HTML)

    res = await _run_scrape_with_progress(
        status_msg, headless=True, interactive=False, profile=profile
    )

    if res.get("need_captcha"):
        try:
            await status_msg.edit_text(
                "🛡️ <b>Cloudflare не пропустив фоновий браузер.</b>\n"
                "<i>Пробую ще раз…</i>",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
        res = await _run_scrape_with_progress(
            status_msg, headless=True, interactive=False, profile=profile
        )

    if res.get("need_profile"):
        await status_msg.edit_text(
            _first_setup_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=_first_setup_keyboard(),
        )
        return

    if res.get("need_address_choice"):
        await _show_address_choice(status_msg, context, res)
        return

    if res.get("need_captcha"):
        await status_msg.edit_text(
            "⚠️ <b>Не вдалося пройти перевірку Cloudflare.</b>\n\n"
            "<i>Спробуйте ще раз через кілька хвилин.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    if not res.get("success"):
        await status_msg.edit_text(
            f"❌ <b>Помилка отримання даних:</b> {esc(res.get('error', 'Невідома помилка'))}",
            parse_mode=ParseMode.HTML,
        )
        return

    data = res.get("data", {})
    # The queue may only be adopted when the site actually reported it.
    if data.get("queue_detected") and data.get("queue") and not profile.get("queue"):
        profile["queue"] = data["queue"]
        save_user_profile(profile, chat_id=chat_id)

    await status_msg.edit_text(
        format_schedule_message(data, profile=profile),
        parse_mode=ParseMode.HTML,
        reply_markup=_after_scrape_keyboard(),
    )


async def cmd_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _run_update(update, context)


async def cmd_address(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """View and update address configuration."""
    if not update.effective_chat or not is_chat_allowed(update.effective_chat.id):
        return
    message = update.effective_message
    if not message:
        return

    chat_id = update.effective_chat.id
    profile = load_user_profile(chat_id=chat_id)

    args_text = " ".join(context.args or []).strip()
    if args_text:
        ok, reply = _apply_address_to_profile(profile, args_text, chat_id=chat_id)
        await message.reply_text(
            reply,
            parse_mode=ParseMode.HTML,
            reply_markup=get_main_reply_keyboard() if ok else _first_setup_keyboard(),
        )
        if ok:
            await _run_update(update, context)
        return

    has_cached_ids = bool(
        str(profile.get("city_id") or "").strip()
        and str(profile.get("street_id") or "").strip()
    )
    city = (
        esc(_display_city_label(profile.get("settlement") or ""))
        or ("<i>з сайту</i>" if has_cached_ids else "<i>не вказано</i>")
    )
    street = esc(profile.get("street")) or ("<i>з сайту</i>" if has_cached_ids else "<i>не вказано</i>")
    house = esc(profile.get("house")) or ("<i>з сайту</i>" if has_cached_ids else "<i>не вказано</i>")
    acc = esc(profile.get("account_number")) or "<i>не вказано</i>"
    queue = esc(profile.get("queue")) or "<i>не вказано</i>"

    text = (
        "📍 <b>Налаштування адреси:</b>\n\n"
        f"• <b>Населений пункт:</b> {city}\n"
        f"• <b>Вулиця:</b> {street}\n"
        f"• <b>Будинок:</b> {house}\n"
        f"• <b>Особовий рахунок:</b> {acc}\n"
        f"• <b>Визначена черга:</b> {queue}\n\n"
        "<i>Надішліть адресу одним повідомленням:</i>\n"
        "<code>Вінниця, Тестова, 12</code>\n"
        "<i>Або скористайтесь кнопками нижче:</i>"
    )

    context.user_data["input_state"] = "waiting_for_address"

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📍 Ввести адресу", callback_data="set_address"),
            InlineKeyboardButton("🔢 Особовий рахунок", callback_data="set_account"),
        ],
        [
            InlineKeyboardButton("🗑️ Очистити збережені дані", callback_data="action_clear"),
        ],
        [InlineKeyboardButton("⬅️ Головне меню", callback_data="menu_main")],
    ])
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ask for confirmation before wiping the user's data."""
    if not update.effective_chat or not is_chat_allowed(update.effective_chat.id):
        return
    message = update.effective_message
    if not message:
        return
    context.user_data.pop("input_state", None)
    await message.reply_text(
        "🗑️ <b>Видалити збережені дані?</b>\n\n"
        "Буде видалено адресу, особовий рахунок і номер черги. "
        "Кеш графіка залишиться спільним.",
        parse_mode=ParseMode.HTML,
        reply_markup=_clear_confirm_keyboard(),
    )


async def cmd_debug(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only diagnostics."""
    if not update.effective_chat or not is_chat_allowed(update.effective_chat.id):
        return
    chat_id = update.effective_chat.id
    if not _is_admin(chat_id):
        await update.effective_message.reply_text("⛔ Команда доступна лише адміністратору.")
        return

    snapshot = debug_snapshot()
    lines = [
        "🛠️ <b>Діагностика</b>",
        "",
        f"• Користувачів: {snapshot.get('users', 0)}",
        f"• БД: <code>{esc(snapshot.get('db'))}</code> ({snapshot.get('db_size_kb', 0)} КБ)",
        f"• Скрапер зайнятий: {'так' if is_scraping() else 'ні'}",
        "",
        "📦 <b>Кеш розкладів:</b>",
    ]
    schedules = snapshot.get("schedules") or []
    if not schedules:
        lines.append("• порожній")
    for item in schedules[:12]:
        lines.append(
            f"• <code>{esc(item.get('key'))}</code> · "
            f"{esc(item.get('date_iso') or '—')} · "
            f"{esc(item.get('current_status_code') or '—')} · "
            f"{esc(item.get('updated_at') or '—')}"
        )

    lines.append("")
    lines.append("🔄 <b>Фонові перевірки (авторефреш):</b>")
    checks = snapshot.get("queue_checks") or []
    if not checks:
        lines.append("• ще не було успішного циклу")
    for item in checks[:12]:
        lines.append(
            f"• <code>{esc(item.get('key'))}</code> · "
            f"{esc(item.get('status_code') or '—')} · "
            f"{esc(item.get('updated_at') or '—')}"
        )

    if snapshot.get("error"):
        lines.append(f"\n⚠️ Помилка БД: {esc(snapshot['error'])}")

    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


# ---------------------------------------------------------------------------
# Callback & text handlers
# ---------------------------------------------------------------------------

async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button clicks."""
    query = update.callback_query
    if query is None:
        return
    try:
        await query.answer()
    except Exception as err:
        _LOGGER.debug("Could not answer callback query: %s", err)

    data = query.data or ""
    if query.message is None:
        return
    chat_id = query.message.chat_id
    if not is_chat_allowed(chat_id):
        return

    # Any navigation cancels a pending text input, except the explicit
    # "set address/account" buttons handled below.
    if data not in ("set_address", "set_account"):
        context.user_data.pop("input_state", None)

    if data == "toggle_notifications":
        profile = load_user_profile(chat_id=chat_id)
        profile["notifications"] = not bool(profile.get("notifications", True))
        save_user_profile(profile, chat_id=chat_id)
        status_str = "увімкнено 🔔" if profile["notifications"] else "вимкнено 🔕"
        await query.message.edit_text(
            f"⚙️ <b>Налаштування</b>\n\nСповіщення {status_str}.",
            parse_mode=ParseMode.HTML,
            reply_markup=_settings_menu_keyboard(profile),
        )
        return

    if data == "action_update_force":
        await _run_update(update, context, force=True)
        return

    if data.startswith("clear|"):
        action = data.split("|", 1)[1]
        if action == "yes":
            clear_user_profile(chat_id=chat_id)
            await query.message.edit_text(
                "🗑️ <b>Ваші збережені дані очищено.</b>\n"
                "Щоб задати нову адресу, надішліть /start або /address.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await _show_main_menu(update, context)
        return

    menu_actions = {
        "menu_main": _show_main_menu,
        "menu_schedule": cmd_schedule_menu,
        "menu_settings": cmd_settings,
        "action_status": cmd_status,
        "action_schedule": cmd_schedule,
        "action_update": cmd_update,
        "action_address": cmd_address,
        "action_clear": cmd_clear,
    }
    if data in menu_actions:
        await menu_actions[data](update, context)
        return

    if data.startswith("addr|"):
        pending = context.user_data.get("address_choice")
        action = data.split("|", 1)[1]
        if not pending:
            await query.message.reply_text(
                "Вибір застарів. Надішліть /address ще раз.",
                reply_markup=get_main_reply_keyboard(),
            )
            return

        if action == "cancel":
            context.user_data.pop("address_choice", None)
            await query.message.edit_text("Скасовано. Надішліть /address Місто, Вулиця, Будинок.")
            return

        try:
            choice = pending["choices"][int(action)]
        except Exception:
            await query.message.reply_text(
                "Некоректний вибір. Надішліть /address ще раз.",
                reply_markup=get_main_reply_keyboard(),
            )
            return

        stage = pending.get("stage")
        identifier = str(choice.get("id") or "")
        label = str(choice.get("label") or "")
        profile = load_user_profile(chat_id=chat_id)

        if stage == "city":
            profile.update({
                "city_id": identifier,
                "city_label": label,
                "settlement": label,
                "street_id": "",
                "street_label": "",
                "house_id": "",
                "house_label": "",
            })
        elif stage == "street":
            profile.update({
                "street_id": identifier,
                "street_label": label,
                "street": label,
                "house_id": "",
                "house_label": "",
            })
        elif stage == "house":
            profile.update({"house_id": identifier, "house_label": label, "house": label})
        else:
            await query.message.reply_text("Невідомий етап вибору. Надішліть /address.")
            return

        profile["queue"] = ""
        save_user_profile(profile, chat_id=chat_id)
        allow_site_address()
        context.user_data.pop("address_choice", None)

        await query.message.edit_text(
            f"✅ <b>Обрано:</b> {esc(label)}\n\nПродовжую пошук графіка…",
            parse_mode=ParseMode.HTML,
        )
        await _run_update(update, context, force=True)
        return

    if data == "set_account":
        context.user_data["input_state"] = "waiting_for_account"
        await query.message.reply_text(
            "📝 <b>Введіть ваш особовий рахунок ВОЕ</b> (цифри):",
            parse_mode=ParseMode.HTML,
        )
        return

    if data == "set_address":
        context.user_data["input_state"] = "waiting_for_address"
        await query.message.reply_text(
            "📝 <b>Введіть адресу через кому</b> у форматі:\n"
            "<code>Місто, Вулиця, Номер будинку</code>\n"
            "<i>Приклад: Вінниця, Тестова, 12</i>",
            parse_mode=ParseMode.HTML,
        )


async def handle_text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle plain text and reply-keyboard messages."""
    if not update.effective_chat or not update.message:
        return
    chat_id = update.effective_chat.id
    if not is_chat_allowed(chat_id):
        return

    text = (update.message.text or "").strip()
    if not text:
        return

    menu_actions = {
        BTN_SCHEDULE_MENU: cmd_schedule_menu,
        BTN_SETTINGS_MENU: cmd_settings,
        "🚀 Головне меню": cmd_start,
        "🚀 Старт": cmd_start,
    }
    if text in menu_actions:
        context.user_data.pop("input_state", None)
        await menu_actions[text](update, context)
        return

    profile = load_user_profile(chat_id=chat_id)
    state = context.user_data.pop("input_state", None)

    if state == "waiting_for_account":
        profile["account_number"] = text
        profile["eic"] = ""
        profile["queue"] = ""
        save_user_profile(profile, chat_id=chat_id)
        allow_site_address()
        await update.message.reply_text(
            f"✅ <b>Особовий рахунок збережено:</b> <code>{esc(text)}</code>\n\n"
            "Завантажую графік...",
            parse_mode=ParseMode.HTML,
            reply_markup=get_main_reply_keyboard(),
        )
        await _run_update(update, context, force=True)
        return

    if state == "waiting_for_address":
        ok, reply = _apply_address_to_profile(profile, text, chat_id=chat_id)
        if not ok:
            context.user_data["input_state"] = "waiting_for_address"
            await update.message.reply_text(reply, parse_mode=ParseMode.HTML)
        else:
            await update.message.reply_text(
                reply, parse_mode=ParseMode.HTML, reply_markup=get_main_reply_keyboard()
            )
            await _run_update(update, context, force=True)
        return

    if not _is_profile_configured(profile) and "," in text:
        ok, reply = _apply_address_to_profile(profile, text, chat_id=chat_id)
        if ok:
            await update.message.reply_text(
                reply, parse_mode=ParseMode.HTML, reply_markup=get_main_reply_keyboard()
            )
            await _run_update(update, context, force=True)
            return

    await update.message.reply_text(
        "Будь ласка, скористайтесь кнопками меню нижче або командами "
        "/schedule, /status, /update, /address, /help.",
        reply_markup=get_main_reply_keyboard(),
    )


# ---------------------------------------------------------------------------
# Application builder
# ---------------------------------------------------------------------------

def build_telegram_app() -> Application | None:
    """Build and configure the Telegram application."""
    if not TELEGRAM_BOT_TOKEN:
        _LOGGER.warning(
            "TELEGRAM_BOT_TOKEN is empty. Set it in .env to start the bot."
        )
        return None

    app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        # Without this every user waits for the previous update to finish,
        # which froze the bot for everyone during a 30-60 s scrape.
        .concurrent_updates(True)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("schedule", cmd_schedule))
    app.add_handler(CommandHandler("update", cmd_update))
    app.add_handler(CommandHandler("address", cmd_address))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("debug", cmd_debug))

    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_messages))

    return app
