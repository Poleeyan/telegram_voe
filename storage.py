"""Persistent SQLite storage for the VOE bot.

Design notes
------------
* Every user (``chat_id``) is fully isolated: there is no "fallback to the
  last user" behaviour, because that leaked one user's address to any other.
* Schedules are cached by a key that is either ``q:<queue>`` (the site told us
  the queue) or an address/account key.  A schedule is never stored under a
  guessed queue number.
* Connections are always closed (``contextlib.closing``) and the database runs
  in WAL mode so the scheduler, the bot handlers and a CLI test can work
  concurrently.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import config
from config import (
    BASE_DIR,
    COOKIES_FILE,
    HTML_DUMP_FILE,
    IGNORE_SITE_ADDRESS_FILE,
    RAW_PACKETS_FILE,
    SCHEDULE_DATA_FILE,
    USER_PROFILE_FILE,
)
from timeutil import iso_now

_LOGGER = logging.getLogger(__name__)

SCHEMA_VERSION = 2

_db_path: Path = Path(getattr(config, "DB_FILE", BASE_DIR / "voe_bot.db"))
_initialized: set = set()


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------

def configure_db(path: str | Path, import_legacy: bool = False) -> None:
    """Point the storage at another SQLite file (used by tests).

    Legacy JSON import is disabled by default here: a temporary test database
    must never absorb the real ``user_profile.json`` of the machine.
    """
    global _db_path
    _db_path = Path(path)
    _initialized.discard(str(_db_path))
    init_db(import_legacy=import_legacy)


def get_db_path() -> Path:
    return _db_path


@contextlib.contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    """Open a connection, commit on success, rollback on error, always close."""
    conn = sqlite3.connect(str(_db_path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    chat_id INTEGER PRIMARY KEY,
    settlement TEXT DEFAULT '',
    street TEXT DEFAULT '',
    house TEXT DEFAULT '',
    city_id TEXT DEFAULT '',
    city_label TEXT DEFAULT '',
    street_id TEXT DEFAULT '',
    street_label TEXT DEFAULT '',
    house_id TEXT DEFAULT '',
    house_label TEXT DEFAULT '',
    account_number TEXT DEFAULT '',
    eic TEXT DEFAULT '',
    queue TEXT DEFAULT '',
    notifications INTEGER DEFAULT 1,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS schedule_cache (
    key TEXT PRIMARY KEY,
    queue TEXT DEFAULT '',
    date TEXT DEFAULT '',
    date_iso TEXT DEFAULT '',
    current_status_code TEXT DEFAULT 'power_on',
    current_status_ua TEXT DEFAULT 'Світло є',
    total_outage_hours REAL DEFAULT 0,
    data_json TEXT,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_schedule_queue ON schedule_cache(queue);

CREATE TABLE IF NOT EXISTS queue_state (
    key TEXT PRIMARY KEY,
    queue TEXT DEFAULT '',
    status_code TEXT DEFAULT '',
    schedule_hash TEXT DEFAULT '',
    updated_at TEXT
);
"""


def init_db(import_legacy: bool = True) -> None:
    """Create/upgrade the schema. Idempotent and safe to call per process."""
    key = str(_db_path)
    if key in _initialized:
        return
    _db_path.parent.mkdir(parents=True, exist_ok=True)
    with _db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version < 2:
            _migrate_schedules_v2(conn)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    _initialized.add(key)
    if import_legacy:
        _migrate_legacy_json()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    if not _table_exists(conn, table):
        return set()
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_schedules_v2(conn: sqlite3.Connection) -> None:
    """Move rows from the legacy ``schedules`` table into ``schedule_cache``."""
    columns = _table_columns(conn, "schedules")
    if not columns or "data_json" not in columns:
        return
    rows = conn.execute("SELECT * FROM schedules").fetchall()
    for row in rows:
        data = dict(row)
        queue = str(data.get("queue") or "").strip()
        key = f"q:{queue}" if queue else None
        if not key:
            continue
        conn.execute(
            """
            INSERT OR REPLACE INTO schedule_cache
                (key, queue, date, date_iso, current_status_code,
                 current_status_ua, total_outage_hours, data_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                key,
                queue,
                str(data.get("date") or ""),
                str(data.get("date_iso") or ""),
                str(data.get("current_status_code") or "power_on"),
                str(data.get("current_status_ua") or "Світло є"),
                float(data.get("total_outage_hours") or 0),
                data.get("data_json"),
                str(data.get("updated_at") or iso_now()),
            ),
        )
    conn.execute("DROP TABLE schedules")
    _LOGGER.info("Migrated %d cached schedules to the new schema.", len(rows))


def _migrate_legacy_json() -> None:
    """Import users.json / user_profile.json once on an empty database."""
    with _db() as conn:
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
            return

        users_file = BASE_DIR / "users.json"
        if users_file.exists():
            try:
                payload = json.loads(users_file.read_text(encoding="utf-8"))
            except Exception as err:
                _LOGGER.warning("Could not read users.json: %s", err)
                payload = {}
            if isinstance(payload, dict):
                for chat_id, profile in payload.items():
                    if str(chat_id).lstrip("-").isdigit() and isinstance(profile, dict):
                        _upsert_user(conn, int(chat_id), profile)
                if payload:
                    _LOGGER.info("Imported %d users from users.json.", len(payload))
                    return

        if USER_PROFILE_FILE.exists():
            try:
                profile = json.loads(USER_PROFILE_FILE.read_text(encoding="utf-8"))
            except Exception:
                profile = {}
            if isinstance(profile, dict):
                chat_id = profile.get("chat_id")
                if chat_id and (profile.get("queue") or profile.get("settlement")):
                    _upsert_user(conn, int(chat_id), profile)


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

def get_default_profile(chat_id: int | None = None) -> dict[str, Any]:
    return {
        "chat_id": chat_id,
        "settlement": "",
        "street": "",
        "house": "",
        "city_id": "",
        "city_label": "",
        "street_id": "",
        "street_label": "",
        "house_id": "",
        "house_label": "",
        "account_number": "",
        "eic": "",
        "queue": "",
        "notifications": True,
        "saved_at": None,
        "updated_at": None,
    }


def _upsert_user(conn: sqlite3.Connection, chat_id: int, profile: dict[str, Any]) -> None:
    now_iso = iso_now()
    conn.execute(
        """
        INSERT INTO users (
            chat_id, settlement, street, house, city_id, city_label,
            street_id, street_label, house_id, house_label,
            account_number, eic, queue, notifications, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            settlement = excluded.settlement,
            street = excluded.street,
            house = excluded.house,
            city_id = excluded.city_id,
            city_label = excluded.city_label,
            street_id = excluded.street_id,
            street_label = excluded.street_label,
            house_id = excluded.house_id,
            house_label = excluded.house_label,
            account_number = excluded.account_number,
            eic = excluded.eic,
            queue = excluded.queue,
            notifications = excluded.notifications,
            updated_at = excluded.updated_at
        """,
        (
            int(chat_id),
            str(profile.get("settlement") or ""),
            str(profile.get("street") or ""),
            str(profile.get("house") or ""),
            str(profile.get("city_id") or ""),
            str(profile.get("city_label") or ""),
            str(profile.get("street_id") or ""),
            str(profile.get("street_label") or ""),
            str(profile.get("house_id") or ""),
            str(profile.get("house_label") or ""),
            str(profile.get("account_number") or ""),
            str(profile.get("eic") or ""),
            str(profile.get("queue") or ""),
            1 if profile.get("notifications", True) else 0,
            str(profile.get("created_at") or now_iso),
            now_iso,
        ),
    )


def load_user_profile(chat_id: int | None = None) -> dict[str, Any]:
    """Load one chat's profile. Unknown chats get a clean empty profile."""
    init_db()
    if chat_id is None:
        return get_default_profile(None)
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
    except Exception as err:
        _LOGGER.error("Failed to load profile for %s: %s", chat_id, err)
        return get_default_profile(chat_id)
    if not row:
        return get_default_profile(chat_id)
    data = dict(row)
    data["notifications"] = bool(data.get("notifications", 1))
    return data


def load_cli_profile() -> dict[str, Any]:
    """Profile used by ``python main.py --test`` (there is no chat there)."""
    init_db()
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM users ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
    if not row:
        return get_default_profile(None)
    data = dict(row)
    data["notifications"] = bool(data.get("notifications", 1))
    return data


def save_user_profile(profile: dict[str, Any], chat_id: int | None = None) -> None:
    """Persist a profile. ``chat_id`` wins over ``profile['chat_id']``."""
    init_db()
    cid = chat_id if chat_id is not None else profile.get("chat_id")
    if cid is None:
        cid = 0
    try:
        with _db() as conn:
            _upsert_user(conn, int(cid), profile)
    except Exception as err:
        _LOGGER.error("Failed to save profile for %s: %s", cid, err)
        return

    profile["chat_id"] = int(cid)
    profile["updated_at"] = iso_now()
    # The global JSON file exists for CLI debugging only and must never be
    # written with a real user's data.
    if int(cid) == 0:
        try:
            USER_PROFILE_FILE.write_text(
                json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass


def clear_user_profile(chat_id: int | None = None) -> None:
    """Delete a single user's data (or everything for chat_id=None)."""
    init_db()
    try:
        with _db() as conn:
            if chat_id is None:
                conn.execute("DELETE FROM users")
            else:
                conn.execute("DELETE FROM users WHERE chat_id = ?", (int(chat_id),))
    except Exception as err:
        _LOGGER.error("Failed to clear profile %s: %s", chat_id, err)

    if chat_id is None:
        try:
            USER_PROFILE_FILE.write_text(
                json.dumps(get_default_profile(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
        ignore_site_address()


def load_all_users() -> dict[str, dict[str, Any]]:
    """Return ``{chat_id: profile}`` for every registered user."""
    init_db()
    result: dict[str, dict[str, Any]] = {}
    try:
        with _db() as conn:
            rows = conn.execute("SELECT * FROM users").fetchall()
    except Exception as err:
        _LOGGER.error("Failed to load users: %s", err)
        return result
    for row in rows:
        data = dict(row)
        data["notifications"] = bool(data.get("notifications", 1))
        result[str(data["chat_id"])] = data
    return result


# ---------------------------------------------------------------------------
# Site address marker (CLI only)
# ---------------------------------------------------------------------------

def ignore_site_address() -> None:
    try:
        IGNORE_SITE_ADDRESS_FILE.write_text("1", encoding="utf-8")
    except Exception as err:
        _LOGGER.debug("Could not write ignore marker: %s", err)


def allow_site_address() -> None:
    try:
        IGNORE_SITE_ADDRESS_FILE.unlink(missing_ok=True)
    except Exception as err:
        _LOGGER.debug("Could not remove ignore marker: %s", err)


def site_address_ignored() -> bool:
    return IGNORE_SITE_ADDRESS_FILE.exists()


# ---------------------------------------------------------------------------
# Schedule cache
# ---------------------------------------------------------------------------

def schedule_cache_key(profile: dict[str, Any]) -> str:
    """Stable cache key for a user: queue first, then address/account."""
    queue = str(profile.get("queue") or "").strip()
    if queue:
        return f"q:{queue}"

    account = str(profile.get("account_number") or profile.get("eic") or "").strip()
    if account:
        return f"acc:{account}"

    parts = [
        str(profile.get("city_id") or profile.get("settlement") or "").strip(),
        str(profile.get("street_id") or profile.get("street") or "").strip(),
        str(profile.get("house_id") or profile.get("house") or "").strip(),
    ]
    digest = hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]
    return f"a:{digest}"


def save_schedule(
    data: dict[str, Any],
    key: str | None = None,
    profile: dict[str, Any] | None = None,
) -> str | None:
    """Store a parsed schedule. Returns the cache key (or None when unknown)."""
    init_db()
    cache_key = key or (schedule_cache_key(profile) if profile else None)
    if not cache_key:
        return None

    now_iso = iso_now()
    data["saved_at"] = now_iso
    data["cache_key"] = cache_key
    queue = str(data.get("queue") or "").strip()

    try:
        with _db() as conn:
            conn.execute(
                """
                INSERT INTO schedule_cache (
                    key, queue, date, date_iso, current_status_code,
                    current_status_ua, total_outage_hours, data_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    queue = excluded.queue,
                    date = excluded.date,
                    date_iso = excluded.date_iso,
                    current_status_code = excluded.current_status_code,
                    current_status_ua = excluded.current_status_ua,
                    total_outage_hours = excluded.total_outage_hours,
                    data_json = excluded.data_json,
                    updated_at = excluded.updated_at
                """,
                (
                    cache_key,
                    queue,
                    str(data.get("date") or ""),
                    str(data.get("date_iso") or ""),
                    str(data.get("current_status_code") or "power_on"),
                    str(data.get("current_status_ua") or "Світло є"),
                    float(data.get("total_outage_hours") or 0),
                    json.dumps(data, ensure_ascii=False),
                    now_iso,
                ),
            )
    except Exception as err:
        _LOGGER.error("Failed to save schedule %s: %s", cache_key, err)
        return None

    try:
        SCHEDULE_DATA_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass
    return cache_key


def load_schedule(key: str) -> dict[str, Any] | None:
    """Load a cached schedule by exact key. No cross-queue fallback."""
    init_db()
    if not key:
        return None
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT data_json FROM schedule_cache WHERE key = ?", (str(key),)
            ).fetchone()
    except Exception as err:
        _LOGGER.warning("Could not read schedule %s: %s", key, err)
        return None
    return _decode_schedule(row["data_json"]) if row else None


def load_schedule_for_profile(profile: dict[str, Any]) -> dict[str, Any] | None:
    """Load the freshest schedule that actually belongs to this profile."""
    init_db()
    keys: list[str] = []
    queue = str(profile.get("queue") or "").strip()
    if queue:
        keys.append(f"q:{queue}")
    keys.append(schedule_cache_key(profile))
    account = str(profile.get("account_number") or profile.get("eic") or "").strip()
    if account:
        keys.append(f"acc:{account}")

    placeholders = ",".join("?" for _ in keys)
    try:
        with _db() as conn:
            rows = conn.execute(
                f"SELECT key, data_json FROM schedule_cache "
                f"WHERE key IN ({placeholders}) ORDER BY updated_at DESC",
                keys,
            ).fetchall()
    except Exception as err:
        _LOGGER.warning("Could not read schedule for profile: %s", err)
        return None

    by_key = {row["key"]: _decode_schedule(row["data_json"]) for row in rows}
    for candidate in keys:
        if by_key.get(candidate):
            return by_key[candidate]
    return None


def load_any_schedule() -> dict[str, Any] | None:
    """Newest schedule in the cache (diagnostics only)."""
    init_db()
    with _db() as conn:
        row = conn.execute(
            "SELECT data_json FROM schedule_cache ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
    return _decode_schedule(row["data_json"]) if row else None


def _decode_schedule(raw: Any) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def clear_dynamic_data() -> None:
    """Drop cached schedules and diagnostics."""
    init_db()
    try:
        with _db() as conn:
            conn.execute("DELETE FROM schedule_cache")
            conn.execute("DELETE FROM queue_state")
    except Exception:
        pass
    for path in (SCHEDULE_DATA_FILE, HTML_DUMP_FILE, RAW_PACKETS_FILE):
        try:
            Path(path).unlink(missing_ok=True)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Notification state
# ---------------------------------------------------------------------------

def get_queue_state(key: str) -> dict[str, Any] | None:
    init_db()
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT * FROM queue_state WHERE key = ?", (str(key),)
            ).fetchone()
    except Exception:
        return None
    return dict(row) if row else None


def save_queue_state(key: str, queue: str, status_code: str, schedule_hash: str) -> None:
    init_db()
    try:
        with _db() as conn:
            conn.execute(
                """
                INSERT INTO queue_state (key, queue, status_code, schedule_hash, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    queue = excluded.queue,
                    status_code = excluded.status_code,
                    schedule_hash = excluded.schedule_hash,
                    updated_at = excluded.updated_at
                """,
                (str(key), str(queue or ""), str(status_code or ""), str(schedule_hash or ""), iso_now()),
            )
    except Exception as err:
        _LOGGER.warning("Could not save queue state %s: %s", key, err)


# ---------------------------------------------------------------------------
# Cookies (diagnostics / session persistence)
# ---------------------------------------------------------------------------

def load_cookies() -> list[dict[str, Any]]:
    if not COOKIES_FILE.exists():
        return []
    try:
        data = json.loads(COOKIES_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception as err:
        _LOGGER.warning("Could not read cookies: %s", err)
        return []


def save_cookies(cookies: list[dict[str, Any]]) -> None:
    try:
        COOKIES_FILE.write_text(
            json.dumps(cookies, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as err:
        _LOGGER.warning("Could not save cookies: %s", err)


def clear_cookies() -> None:
    try:
        COOKIES_FILE.unlink(missing_ok=True)
    except Exception as err:
        _LOGGER.debug("Could not remove cookies: %s", err)


def has_cookies() -> bool:
    return COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 5


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------

def debug_snapshot() -> dict[str, Any]:
    """Small non-sensitive summary for the /debug admin command."""
    init_db()
    snapshot: dict[str, Any] = {
        "db": str(_db_path),
        "db_size_kb": round(_db_path.stat().st_size / 1024, 1) if _db_path.exists() else 0,
        "users": 0,
        "schedules": [],
        "queue_checks": [],
        "stale": [],
    }
    try:
        with _db() as conn:
            snapshot["users"] = int(
                conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            )
            rows = conn.execute(
                "SELECT key, queue, date_iso, current_status_code, updated_at "
                "FROM schedule_cache ORDER BY updated_at DESC"
            ).fetchall()
            checks = conn.execute(
                "SELECT key, queue, status_code, updated_at "
                "FROM queue_state ORDER BY updated_at DESC"
            ).fetchall()
    except Exception as err:
        snapshot["error"] = str(err)
        return snapshot
    for row in rows:
        item = dict(row)
        snapshot["schedules"].append(item)
    for row in checks:
        snapshot["queue_checks"].append(dict(row))
    return snapshot


# Initialize on import for backwards compatibility. Failures are fatal: a bot
# with a broken database would silently lose every user's settings.
init_db()


__all__ = [
    "configure_db",
    "get_db_path",
    "init_db",
    "get_default_profile",
    "load_user_profile",
    "load_cli_profile",
    "save_user_profile",
    "clear_user_profile",
    "load_all_users",
    "schedule_cache_key",
    "save_schedule",
    "load_schedule",
    "load_schedule_for_profile",
    "load_any_schedule",
    "clear_dynamic_data",
    "get_queue_state",
    "save_queue_state",
    "ignore_site_address",
    "allow_site_address",
    "site_address_ignored",
    "load_cookies",
    "save_cookies",
    "clear_cookies",
    "has_cookies",
    "debug_snapshot",
]
