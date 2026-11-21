"""Main entry point for the VOE Telegram bot & outage scraper."""
from __future__ import annotations

import asyncio
import logging
import sys

from bot import build_telegram_app
from config import (
    DEBUG_DUMPS,
    HTML_DUMP_FILE,
    RAW_PACKETS_FILE,
    TELEGRAM_BOT_TOKEN,
    VOE_URL,
    create_default_env_if_missing,
    setup_logging,
)
from scheduler import BackgroundScheduler
from scraper import scrape_voe
from storage import has_cookies, load_cookies

_LOGGER = logging.getLogger("VOE-Bot")


def run_cli_test(solve: bool = False) -> None:
    """Run the scraper directly from the command line without Telegram."""
    print("=" * 65)
    print("   ТЕСТОВИЙ ЗАПУСК СКРАПЕРА DISCONNECTION.VOE.COM.UA")
    print("=" * 65)
    print(f"Цільовий URL: {VOE_URL}")
    print(f"Режим: {'Інтерактивний з вікном (--solve)' if solve else 'Тихий фоновий (--test)'}")
    print(f"Куки в наявності: {'Так (' + str(len(load_cookies())) + ' шт.)' if has_cookies() else 'Ні'}")
    print("=" * 65)

    def cli_progress(text: str) -> None:
        clean = (
            text.replace("<b>", "")
            .replace("</b>", "")
            .replace("<i>", "")
            .replace("</i>", "")
        )
        for line in clean.splitlines():
            if line.strip():
                print(f"  {line.strip()}")

    res = scrape_voe(
        headless=not solve,
        interactive_solve=solve,
        progress=cli_progress,
    )

    if res.get("need_profile"):
        print("\n[!] НЕ НАЛАШТОВАНО АДРЕСУ")
        print(f"  {res.get('message', '')}")
        print("  Запустіть бота та надішліть /address, або створіть user_profile.json.")
        print("=" * 65)
        return

    if res.get("need_captcha"):
        print("\n[!] СПРАЦЮВАВ ЗАХИСТ CLOUDFLARE (КАПЧА)")
        print("  Сайт вимагає проходження перевірки у видимому вікні.")
        print("  Будь ласка, запустіть команду:")
        print("     python main.py --solve")
        print("  Відкриється вікно Chrome, де потрібно пройти капчу.")
        print(f"  Деталі: {res.get('message', '')}")
        print("=" * 65)
        return

    if res.get("success"):
        data = res.get("data", {})
        print("\n[+] ПАКЕТ ДАНИХ УСПІШНО ОТРИМАНО ТА РОЗПАРСЕНО!")
        print(f"• Черга: {data.get('queue') or 'не визначено'} (основна: {data.get('main_queue')})")
        print(f"• Дата: {data.get('date')}")
        print(f"• Поточний стан: {data.get('current_status_ua')} (код: {data.get('current_status_code')})")
        print(f"• Текст статусного блоку: {data.get('status_box_text')}")
        print(f"• Загалом годин відключень: {data.get('total_outage_hours')} год.")
        print("• Інтервали відключень:")
        for item in data.get("outage_intervals", []):
            print(f"    - {item.get('start')} – {item.get('end')}: {item.get('label')}")
        print(f"• Ключ кешу: {data.get('cache_key')}")

        if DEBUG_DUMPS:
            if RAW_PACKETS_FILE.exists():
                print(f"• Збережено перехоплені мережеві JSON-пакети: {RAW_PACKETS_FILE.name}")
            if HTML_DUMP_FILE.exists():
                print(f"• Збережено дамп HTML-сторінки: {HTML_DUMP_FILE.name}")
        else:
            print("• Діагностичні дампи вимкнено (DEBUG_DUMPS=false).")
        print("=" * 65)
    else:
        print(f"\n[-] Помилка отримання даних: {res.get('error')}")
        print("=" * 65)


async def post_init_callback(application) -> None:
    """Start the background scheduler and register bot commands."""
    try:
        from telegram import BotCommand

        await application.bot.set_my_commands([
            BotCommand("start", "🚀 Меню / Старт"),
            BotCommand("schedule", "📊 Графік на сьогодні"),
            BotCommand("status", "⚡ Поточний стан"),
            BotCommand("update", "🔄 Оновити розклад"),
            BotCommand("address", "📍 Адреса / Черга"),
            BotCommand("settings", "⚙️ Налаштування та сповіщення"),
            BotCommand("help", "ℹ️ Довідка"),
        ])
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not set bot commands: %s", err)

    scheduler = BackgroundScheduler(application.bot)
    task = asyncio.create_task(scheduler.start(), name="voe-scheduler")
    application.bot_data["scheduler"] = scheduler
    application.bot_data["scheduler_task"] = task

    def _log_crash(done: asyncio.Task) -> None:
        if done.cancelled():
            return
        error = done.exception()
        if error:
            _LOGGER.error("Scheduler crashed: %s", error)

    task.add_done_callback(_log_crash)


async def post_shutdown_callback(application) -> None:
    """Stop the scheduler and its worker thread on shutdown."""
    scheduler = application.bot_data.get("scheduler")
    if scheduler is not None:
        await scheduler.shutdown()
    task = application.bot_data.get("scheduler_task")
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


def main() -> None:
    """Main execution function."""
    setup_logging()
    create_default_env_if_missing()

    if "--solve" in sys.argv:
        run_cli_test(solve=True)
        return
    if "--scrape" in sys.argv or "--test" in sys.argv:
        run_cli_test(solve=False)
        return

    if not TELEGRAM_BOT_TOKEN:
        print("=" * 65)
        print("   АВТОНОМНИЙ ЗАПУСК ТА ТЕСТУВАННЯ ПАРСЕРА VOE")
        print("=" * 65)
        print("1. Щоб протестувати парсер прямо зараз БЕЗ Telegram:")
        print("     python main.py --solve   (відкрити вікно для проходження капчі)")
        print("     python main.py --test    (тихий фоновий парсинг і перевірка пакету даних)")
        print()
        print("2. Щоб запустити Telegram-бота:")
        print("     Відкрийте файл .env та вкажіть ваш TELEGRAM_BOT_TOKEN від @BotFather")
        print("=" * 65)
        return

    _LOGGER.info("Starting VOE Telegram Bot...")
    app = build_telegram_app()
    if app:
        app.post_init = post_init_callback
        app.post_shutdown = post_shutdown_callback
        # Telegram may be temporarily unreachable (VPN, firewall, or DNS).
        app.run_polling(bootstrap_retries=5)


if __name__ == "__main__":
    main()
