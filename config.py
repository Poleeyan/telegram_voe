"""Configuration module for the VOE Telegram bot and scraper.

All values are read from environment variables first, then from the local
``.env`` file, then from the defaults below.
"""
from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
ENV_FILE = BASE_DIR / ".env"
COOKIES_FILE = BASE_DIR / "voe_cookies.json"
USER_PROFILE_FILE = BASE_DIR / "user_profile.json"
SCHEDULE_DATA_FILE = BASE_DIR / "latest_schedule.json"
HTML_DUMP_FILE = BASE_DIR / "latest_page_dump.html"
RAW_PACKETS_FILE = BASE_DIR / "latest_raw_packets.json"
IGNORE_SITE_ADDRESS_FILE = BASE_DIR / ".ignore_site_address"

DEFAULT_VOE_URL = "https://disconnection.voe.com.ua/"
DEFAULT_UPDATE_INTERVAL = 30  # minutes
DEFAULT_TIMEZONE = "Europe/Kyiv"
DEFAULT_CACHE_TTL = 120  # seconds


def _load_env_file() -> dict:
    """Very small ``.env`` parser (no external dependencies)."""
    env_vars: dict = {}
    if not ENV_FILE.exists():
        return env_vars
    try:
        with open(ENV_FILE, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[len("export "):]
                key, value = line.split("=", 1)
                env_vars[key.strip()] = value.strip().strip("'\"")
    except Exception:  # pragma: no cover - unreadable .env is not fatal
        pass
    return env_vars


_ENV = _load_env_file()


def _get_val(key: str, default: str = "") -> str:
    """Get value from os.environ, .env file, or default."""
    return os.environ.get(key, _ENV.get(key, default))


def _get_int(key: str, default: int) -> int:
    raw = _get_val(key, str(default))
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _get_bool(key: str, default: bool = False) -> bool:
    raw = _get_val(key, "true" if default else "false").strip().lower()
    return raw in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# Bot parameters
# ---------------------------------------------------------------------------
TELEGRAM_BOT_TOKEN: str = _get_val("TELEGRAM_BOT_TOKEN", "")
ADMIN_CHAT_ID: str = _get_val("ADMIN_CHAT_ID", "")

# Multi-user mode is active by default. Set WHITELIST_ENABLED=true to restrict.
WHITELIST_ENABLED: bool = _get_bool("WHITELIST_ENABLED", False)
WHITELIST_CHATS: str = _get_val("WHITELIST_CHATS", "")

VOE_URL: str = _get_val("VOE_URL", DEFAULT_VOE_URL)
UPDATE_INTERVAL_MINUTES: int = max(_get_int("UPDATE_INTERVAL_MINUTES", DEFAULT_UPDATE_INTERVAL), 5)

# Real Chrome is started with remote debugging and controlled over CDP.
CHROME_DEBUG_PORT: int = _get_int("CHROME_DEBUG_PORT", 9222)

# IANA timezone used for "current time" logic.  Keeps the bot correct even
# when the host runs in UTC (e.g. a VPS or a container).
TIMEZONE: str = _get_val("TIMEZONE", DEFAULT_TIMEZONE)

# Serving a cached schedule for an explicit /update press is limited to this
# window; afterwards the site is actually queried again.
CACHE_TTL_SECONDS: int = max(_get_int("CACHE_TTL_SECONDS", DEFAULT_CACHE_TTL), 0)

# Diagnostic dumps (HTML page + raw API packets) are opt-in: they contain the
# user's address and a CSRF token.
DEBUG_DUMPS: bool = _get_bool("DEBUG_DUMPS", False)

# Hard limits for one scrape.
SCRAPE_TIMEOUT_SECONDS: int = max(_get_int("SCRAPE_TIMEOUT_SECONDS", 90), 30)
SCRAPE_INTERACTIVE_TIMEOUT_SECONDS: int = max(
    _get_int("SCRAPE_INTERACTIVE_TIMEOUT_SECONDS", 330), 60
)

# Background worker may retry a failed Cloudflare check in a visible window.
# Useful on a desktop, pointless on a headless server.
SCRAPE_VISIBLE_RETRY: bool = _get_bool("SCRAPE_VISIBLE_RETRY", False)

# SQLite file (overridable for tests).
DB_FILE = Path(_get_val("VOE_DB_FILE", str(BASE_DIR / "voe_bot.db")))

LOG_LEVEL: str = _get_val("LOG_LEVEL", "INFO")

# A rotating file log makes it possible to diagnose background failures
# (Cloudflare, deadlines) after the console window is gone.
LOG_FILE: Path = Path(_get_val("LOG_FILE", str(BASE_DIR / "voe_bot.log")))

_LOGGER = logging.getLogger(__name__)


def get_admin_chats() -> list[int]:
    """Return admin chat IDs for system alerts."""
    return _parse_chat_ids(ADMIN_CHAT_ID)


def get_allowed_chats() -> list[int]:
    """Return whitelisted chat IDs (empty when whitelisting is disabled)."""
    if not WHITELIST_ENABLED:
        return []
    return _parse_chat_ids(WHITELIST_CHATS or ADMIN_CHAT_ID)


def _parse_chat_ids(raw: str) -> list[int]:
    result: list[int] = []
    for chunk in str(raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            result.append(int(chunk))
        except ValueError:
            continue
    return result


def is_chat_allowed(chat_id: int) -> bool:
    """Fail-closed access check.

    With ``WHITELIST_ENABLED=true`` and an empty list nobody is allowed:
    a misconfigured whitelist must not silently open the bot to everyone.
    """
    if not WHITELIST_ENABLED:
        return True
    allowed = get_allowed_chats()
    if not allowed:
        _LOGGER.error(
            "WHITELIST_ENABLED=true, but WHITELIST_CHATS/ADMIN_CHAT_ID is empty: "
            "denying all chats."
        )
        return False
    return int(chat_id) in allowed


def setup_logging(level: str | None = None) -> None:
    """Configure console + rotating file logging once (idempotent)."""
    resolved = getattr(logging, (level or LOG_LEVEL).upper(), logging.INFO)
    log_format = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    fmt = logging.Formatter(log_format)

    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=resolved, format=log_format)
    root.setLevel(resolved)

    has_file = any(isinstance(h, RotatingFileHandler) for h in root.handlers)
    if LOG_FILE and not has_file:
        try:
            file_handler = RotatingFileHandler(
                LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
            )
            file_handler.setFormatter(fmt)
            root.addHandler(file_handler)
        except OSError as err:  # unwritable path is not fatal
            root.warning("Could not open log file %s: %s", LOG_FILE, err)

    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def create_default_env_if_missing() -> None:
    """Create a sample .env file if it does not exist."""
    if ENV_FILE.exists():
        return
    content = """# Telegram Bot Token від @BotFather
TELEGRAM_BOT_TOKEN=

# Telegram Chat ID адміністратора (для технічних сповіщень)
ADMIN_CHAT_ID=

# Багатокористувацький режим: за замовчуванням бот відкритий для всіх.
# Якщо хочете обмежити доступ лише певним ID, встановіть true:
WHITELIST_ENABLED=false
WHITELIST_CHATS=

# URL сторінки відключень Вінницяобленерго
VOE_URL=https://disconnection.voe.com.ua/

# Інтервал тихого фонового опитування (у хвилинах)
UPDATE_INTERVAL_MINUTES=30

# Порт відлагодження реального Chrome (для обходу Cloudflare)
CHROME_DEBUG_PORT=9222

# Часовий пояс для "поточного стану" (IANA)
TIMEZONE=Europe/Kyiv

# Скільки секунд віддавати кеш при явному /update
CACHE_TTL_SECONDS=120

# Зберігати HTML-дамп і сирі JSON-пакети (містять адресу користувача)
DEBUG_DUMPS=false

# Максимальна тривалість одного скрапу (секунди)
SCRAPE_TIMEOUT_SECONDS=90
SCRAPE_INTERACTIVE_TIMEOUT_SECONDS=330

# Дозволити повтор у видимому вікні при Cloudflare-капчі (для десктопа)
SCRAPE_VISIBLE_RETRY=false

# Рівень логування: DEBUG / INFO / WARNING / ERROR
LOG_LEVEL=INFO

# Файл журналу (ротація: 1 МБ × 3)
LOG_FILE=voe_bot.log
"""
    try:
        with open(ENV_FILE, "w", encoding="utf-8") as handle:
            handle.write(content)
    except OSError as err:  # pragma: no cover
        _LOGGER.warning("Could not create default .env: %s", err)
