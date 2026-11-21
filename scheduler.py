"""Background scheduler: silent polling + change notifications."""
from __future__ import annotations

import asyncio
import functools
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from telegram import Bot
from telegram.constants import ParseMode

from config import (
    SCRAPE_VISIBLE_RETRY,
    UPDATE_INTERVAL_MINUTES,
    get_admin_chats,
    is_chat_allowed,
)
from formatting import format_change_notification
from parser import schedule_hash
from scraper import scrape_voe
from storage import (
    get_queue_state,
    load_all_users,
    save_queue_state,
    schedule_cache_key,
)

_LOGGER = logging.getLogger(__name__)

_CAPTCHA_ALERT_COOLDOWN = 3600  # seconds
CAPTCHA_RETRY_DELAY = 10.0      # seconds before one silent retry


class BackgroundScheduler:
    """Periodically refresh every subscribed queue and notify on changes."""

    def __init__(self, bot: Bot | None = None):
        self.bot = bot
        self.interval_seconds = max(UPDATE_INTERVAL_MINUTES * 60, 300)
        self._stop = asyncio.Event()
        # Scrapes are serialised inside the scraper anyway; one worker keeps
        # them out of the default executor used by Telegram handlers.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voe-sched")
        self._captcha_alert_at = 0.0
        self._failure_alert_at = 0.0

    async def start(self) -> None:
        """Start the monitoring loop."""
        _LOGGER.info(
            "Background scheduler started (every %d min).", self.interval_seconds // 60
        )
        # Give the bot a moment to finish start-up.
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=10)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop.is_set():
            try:
                await self._run_tick()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - keep the loop alive
                _LOGGER.exception("Error in scheduler tick: %s", err)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()

    async def shutdown(self) -> None:
        """Stop the loop and release the worker thread."""
        self.stop()
        self._executor.shutdown(wait=False, cancel_futures=True)

    async def _run_tick(self) -> None:
        """Single tick: refresh one representative profile per cache key."""
        _LOGGER.info("Scheduler: running background check...")

        targets: dict[str, dict[str, Any]] = {}
        for chat_id, profile in load_all_users().items():
            try:
                if not is_chat_allowed(int(chat_id)):
                    continue
            except (TypeError, ValueError):
                continue
            if not (
                str(profile.get("queue") or "").strip()
                or str(profile.get("settlement") or "").strip()
                or str(profile.get("account_number") or "").strip()
                or str(profile.get("eic") or "").strip()
            ):
                continue
            targets.setdefault(schedule_cache_key(profile), profile)

        if not targets:
            _LOGGER.debug("Scheduler: no configured users, skipping tick.")
            return

        for cache_key, profile in targets.items():
            if self._stop.is_set():
                return
            try:
                await self._check_profile(cache_key, profile)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("Scheduler: failed for %s: %s", cache_key, err)

    async def _check_profile(self, cache_key: str, profile: dict[str, Any]) -> None:
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            self._executor,
            functools.partial(
                scrape_voe, headless=True, interactive_solve=False, profile=profile
            ),
        )

        # A freshly launched Chrome or a slow Cloudflare check can fail the
        # first attempt.  One retry avoids a missed auto-refresh (and a false
        # admin alert) right after the bot starts.
        retry_timeout = not result.get("success") and "ліміт часу" in str(
            result.get("error") or ""
        )
        if (result.get("need_captcha") or retry_timeout) and not self._stop.is_set():
            if result.get("need_captcha") and SCRAPE_VISIBLE_RETRY:
                _LOGGER.info("Scheduler: captcha needed, retrying with a visible window.")
                result = await loop.run_in_executor(
                    self._executor,
                    functools.partial(
                        scrape_voe, headless=False, interactive_solve=True, profile=profile
                    ),
                )
            else:
                _LOGGER.info("Scheduler: captcha/timeout, retrying silently in 10 s.")
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=CAPTCHA_RETRY_DELAY
                    )
                except TimeoutError:
                    pass
                if not self._stop.is_set():
                    result = await loop.run_in_executor(
                        self._executor,
                        functools.partial(
                            scrape_voe, headless=True, interactive_solve=False,
                            profile=profile,
                        ),
                    )

        if not result.get("success"):
            self._handle_failure(cache_key, result)
            return

        data = result.get("data") or {}
        status = str(data.get("current_status_code") or "")
        digest = schedule_hash(data)
        queue = str(data.get("queue") or profile.get("queue") or "")
        key = str(result.get("cache_key") or cache_key)

        previous = get_queue_state(key)
        changed = bool(
            previous
            and (
                str(previous.get("schedule_hash") or "") != digest
                or str(previous.get("status_code") or "") != status
            )
        )
        save_queue_state(key, queue, status, digest)

        if changed:
            _LOGGER.info("Scheduler: schedule changed for %s, notifying users.", key)
            await self._broadcast(
                data,
                previous_status=str(previous.get("status_code") or "") if previous else None,
            )

    def _handle_failure(self, cache_key: str, result: dict[str, Any]) -> None:
        if result.get("need_profile"):
            return
        now = time.monotonic()
        if result.get("need_captcha"):
            if now - self._captcha_alert_at < _CAPTCHA_ALERT_COOLDOWN:
                return
            self._captcha_alert_at = now
            message = (
                "⚠️ <b>Cloudflare не пропустив фоновий браузер.</b>\n\n"
                "Фонове оновлення графіка тимчасово неможливе. "
                "Якщо бот працює на ПК — запустіть <code>python main.py --solve</code> "
                "і пройдіть перевірку у вікні Chrome."
            )
        else:
            if now - self._failure_alert_at < _CAPTCHA_ALERT_COOLDOWN:
                return
            self._failure_alert_at = now
            message = (
                "⚠️ <b>Не вдалося оновити графік.</b>\n"
                f"Черга: {cache_key}\n"
                f"Причина: {result.get('error') or 'невідома'}"
            )
        _LOGGER.warning("Scheduler failure for %s: %s", cache_key, result.get("error"))
        asyncio.create_task(self._notify_admin(message))

    async def _broadcast(self, data: dict[str, Any], previous_status: str | None = None) -> None:
        """Notify every user subscribed to the changed queue."""
        if not self.bot:
            return

        target_key = str(data.get("cache_key") or "")
        target_queue = str(data.get("queue") or "").strip()

        users = load_all_users()
        notified = set()
        for chat_id_str, profile in users.items():
            if not profile.get("notifications", True):
                continue
            try:
                chat_id = int(chat_id_str)
            except (TypeError, ValueError):
                continue
            if not is_chat_allowed(chat_id):
                continue

            same_target = target_key and schedule_cache_key(profile) == target_key
            user_queue = str(profile.get("queue") or "").strip()
            # 2.1 and 2.2 are different subqueues: only an exact match (or a
            # deliberately broad "2") may receive the notification.
            same_queue = bool(
                user_queue
                and target_queue
                and (
                    user_queue == target_queue
                    or user_queue == target_queue.split(".")[0]
                    or target_queue == user_queue.split(".")[0]
                )
            )
            if not (same_target or same_queue):
                continue

            try:
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=format_change_notification(
                        data, profile=profile, previous_status=previous_status
                    ),
                    parse_mode=ParseMode.HTML,
                )
                notified.add(chat_id)
            except Exception as err:  # noqa: BLE001 - one bad chat must not stop others
                _LOGGER.warning("Could not notify %s: %s", chat_id, err)

        for admin_id in get_admin_chats():
            if admin_id in notified or not is_chat_allowed(admin_id):
                continue
            try:
                await self.bot.send_message(
                    chat_id=admin_id,
                    text=format_change_notification(data, previous_status=previous_status),
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

    async def _notify_admin(self, message: str) -> None:
        if not self.bot:
            return
        for chat_id in get_admin_chats():
            try:
                await self.bot.send_message(
                    chat_id=chat_id, text=message, parse_mode=ParseMode.HTML
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Could not send admin notification to %s: %s", chat_id, err)
