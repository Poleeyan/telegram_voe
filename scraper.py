"""Scraper for VOE outages (disconnection.voe.com.ua).

Cloudflare's managed challenge blocks Playwright-launched Chromium even in
headed mode.  The reliable approach is to start a *real* Chrome with
``--remote-debugging-port`` and drive it over CDP: such a browser has
``navigator.webdriver === false`` and keeps ``cf_clearance`` in its persistent
profile.

Performance/robustness notes
----------------------------
* One Chrome instance is kept alive between scrapes inside a dedicated worker
  thread (the Playwright sync API is thread-affine).  A scrape therefore only
  navigates + calls the site API instead of booting a browser every time.
* A cross-process file lock prevents ``python main.py --test`` from killing
  the bot's browser in the middle of a scrape.
* Every scrape has a hard deadline: the worker thread checks it between steps
  instead of leaving a runaway thread that holds the lock forever.

The site API used here:
    POST /api/search.php        - queue + 24-hour schedule
    GET  /api/autocomplete.php  - resolves city/street/house ids
"""
from __future__ import annotations

import atexit
import contextlib
import dataclasses
import json
import logging
import os
import queue
import re
import socket
import subprocess
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from config import (
    BASE_DIR,
    CHROME_DEBUG_PORT,
    DEBUG_DUMPS,
    HTML_DUMP_FILE,
    RAW_PACKETS_FILE,
    SCRAPE_INTERACTIVE_TIMEOUT_SECONDS,
    SCRAPE_TIMEOUT_SECONDS,
    VOE_URL,
)
from parser import parse_voe_api_response
from storage import (
    load_cli_profile,
    load_cookies,
    save_cookies,
    save_schedule,
    save_user_profile,
    schedule_cache_key,
    site_address_ignored,
)

_LOGGER = logging.getLogger(__name__)

BROWSER_PROFILE_DIR = BASE_DIR / "browser_profile"
CHROME_PID_FILE = BASE_DIR / ".chrome_browser.pid"
CHROME_INFO_FILE = BASE_DIR / ".chrome_browser.json"
PROCESS_LOCK_FILE = BASE_DIR / ".scrape.lock"

# Only one browser/scrape at a time inside this process.  The runner thread
# serialises jobs, but the lock is also used by the bot to render "waiting for
# another request".
_SCRAPE_LOCK = threading.Lock()

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

ProgressCallback = Callable[[str], None] | None


class ProfileIncomplete(RuntimeError):
    """Raised when the stored address/account is missing or cannot be found."""


class AddressChoiceRequired(RuntimeError):
    """Raised when several site suggestions match the user's input."""

    def __init__(
        self,
        stage: str,
        query: str,
        choices: list[dict[str, Any]],
        context: dict[str, Any] | None = None,
    ):
        self.stage = stage
        self.query = query
        self.choices = choices
        self.context = context or {}
        super().__init__(f"Ambiguous {stage}: {query}")


class _BrowserLost(RuntimeError):
    """The Chrome instance died mid-scrape; a fresh one is needed."""


class _DeadlineExceeded(RuntimeError):
    """The scrape exceeded its hard deadline."""


def _deadline_left(deadline: float) -> float:
    return deadline - time.monotonic()


def _remaining_ms(deadline: float, cap_ms: int = 20000) -> int:
    left = _deadline_left(deadline)
    if left <= 0:
        raise _DeadlineExceeded("Перевищено ліміт часу на відкриття сайту.")
    return max(1000, min(cap_ms, int(left * 1000)))


# ---------------------------------------------------------------------------
# Chrome / CDP helpers
# ---------------------------------------------------------------------------

def get_chrome_executable() -> str | None:
    """Return a path to real Google Chrome (preferred) or Microsoft Edge."""
    configured = os.environ.get("CHROME_EXECUTABLE", "").strip()
    if configured and Path(configured).exists():
        return configured

    in_app = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    in_app_x86 = Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe")
    local_app = Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"))
    for path in (in_app, in_app_x86, local_app):
        if path.exists():
            return str(path)

    for path in (
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ):
        if path.exists():
            return str(path)

    for path in (
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
        "/usr/bin/microsoft-edge",
        "/usr/bin/microsoft-edge-stable",
    ):
        if Path(path).exists():
            return path

    return None


def _cdp_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/version", timeout=1
        ) as response:
            return getattr(response, "status", 200) == 200
    except Exception:
        return False


def _is_pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except Exception:
            return False
    try:
        output = subprocess.check_output(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            stderr=subprocess.DEVNULL,
            timeout=10,
            text=True,
            errors="ignore",
            creationflags=_NO_WINDOW,
        )
        return str(pid) in output
    except Exception:
        return False


def _kill_pid(pid: int) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=_NO_WINDOW,
            )
        else:
            os.kill(pid, 15)
    except Exception as err:
        _LOGGER.debug("Could not kill Chrome pid %s: %s", pid, err)


def _kill_stale_browser() -> None:
    """Clean up a browser left behind by an earlier crashed run.

    Must only be called while holding the cross-process scrape lock.
    """
    if CHROME_INFO_FILE.exists():
        try:
            info = json.loads(CHROME_INFO_FILE.read_text(encoding="utf-8"))
            pid = int(info.get("pid") or 0)
            if pid and _is_pid_alive(pid):
                _LOGGER.info("Stopping stale Chrome process pid=%s", pid)
                _kill_pid(pid)
        except Exception:
            pass

    if CHROME_PID_FILE.exists():
        try:
            pid = int(CHROME_PID_FILE.read_text(encoding="utf-8").strip())
            if pid and _is_pid_alive(pid):
                _kill_pid(pid)
        except Exception:
            pass

    for path in (CHROME_PID_FILE, CHROME_INFO_FILE):
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass

    # A crashed Chrome may still hold the profile without a pid file.
    if os.name == "nt":
        script = (
            "$profile = '" + str(BROWSER_PROFILE_DIR) + "'; "
            "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" "
            "-ErrorAction SilentlyContinue | "
            "Where-Object { $_.CommandLine -and $_.CommandLine.Contains($profile) } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                creationflags=_NO_WINDOW,
            )
        except Exception as err:
            _LOGGER.debug("Could not clean up profile Chrome processes: %s", err)

    time.sleep(0.3)


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _pick_port(preferred: int) -> int:
    if _port_is_free(preferred):
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def _process_lock(timeout: float = 120.0) -> Iterator[bool]:
    """Cross-process exclusive lock for the shared Chrome profile."""
    lock_file = open(PROCESS_LOCK_FILE, "a+b")  # noqa: SIM115 - kept open while locked
    acquired = False
    try:
        lock_file.seek(0)
        if lock_file.read(1) == b"":
            lock_file.write(b"0")
            lock_file.flush()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                lock_file.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                time.sleep(0.4)
        yield acquired
    finally:
        if acquired:
            try:
                lock_file.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        lock_file.close()


def _launch_chrome(port: int, visible: bool = False) -> tuple[subprocess.Popen, int]:
    """Start a real Chrome with remote debugging enabled."""
    executable = get_chrome_executable()
    if not executable:
        raise RuntimeError(
            "Не знайдено Google Chrome або Microsoft Edge. "
            "Встановіть Chrome або задайте CHROME_EXECUTABLE у .env."
        )

    _kill_stale_browser()
    BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    port = _pick_port(port)

    args = [
        executable,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={BROWSER_PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-infobars",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--disable-blink-features=AutomationControlled",
        "--disable-features=Translate,OptimizationHints,MediaRouter",
        "--window-size=1280,900",
    ]
    if visible:
        args.append("--start-maximized")
    else:
        # Headful Chrome is required: Cloudflare rejects HeadlessChrome.
        # Keep the window off-screen so background updates stay quiet.
        args.extend(["--window-position=-32000,-32000"])
    args.append("about:blank")

    _LOGGER.info("Starting Chrome (port=%s, profile=%s)", port, BROWSER_PROFILE_DIR)
    process = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )

    try:
        CHROME_PID_FILE.write_text(str(process.pid), encoding="utf-8")
        CHROME_INFO_FILE.write_text(
            json.dumps({"pid": process.pid, "port": port}), encoding="utf-8"
        )
    except Exception as err:
        _LOGGER.debug("Could not write Chrome pid file: %s", err)

    deadline = time.time() + 30
    while time.time() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                "Chrome завершився одразу після запуску. "
                "Можливо, профіль browser_profile зайнятий іншим процесом."
            )
        if _cdp_alive(port):
            _LOGGER.info("Chrome remote debugging is ready on port %s", port)
            return process, port
        time.sleep(0.25)

    _stop_chrome(process)
    raise RuntimeError("Chrome не відкрив порт відлагодження за 30 секунд.")


def _stop_chrome(process: subprocess.Popen | None) -> None:
    if process is not None and process.poll() is None:
        try:
            process.terminate()
            process.wait(timeout=5)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    for path in (CHROME_PID_FILE, CHROME_INFO_FILE):
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Page helpers
# ---------------------------------------------------------------------------

def _page_has_portal(page) -> bool:
    try:
        form = page.locator("#gpvForm")
        if form.count() > 0 and form.first.is_visible():
            return True
    except Exception:
        pass
    return False


def _is_cloudflare_challenge(page) -> bool:
    """Return True while the Cloudflare security-check page is displayed."""
    if _page_has_portal(page):
        return False

    try:
        title = (page.title() or "").lower()
        for marker in (
            "just a moment",
            "трохи зачекайте",
            "перевірка безпеки",
            "перевірка вашого браузера",
            "checking your browser",
            "attention required",
        ):
            if marker in title:
                return True

        try:
            body_text = (page.inner_text("body") or "").lower()
        except Exception:
            body_text = ""
        for marker in (
            "триває перевірка безпеки",
            "перевірка безпеки",
            "на цьому вебсайті використовується сервіс безпеки",
            "just a moment",
            "checking your browser",
            "verify you are human",
            "підтвердьте, що ви людина",
            "enable javascript and cookies to continue",
        ):
            if marker in body_text:
                return True

        for selector in (
            "#challenge-stage",
            "#cf-challenge-running",
            "#challenge-error-text",
            "iframe[src*='challenges.cloudflare.com']",
        ):
            try:
                locator = page.locator(selector)
                if locator.count() > 0 and locator.first.is_visible():
                    return True
            except Exception:
                continue
    except Exception as err:
        _LOGGER.debug("Challenge check failed: %s", err)

    return False


def _wait_for_portal(
    page,
    timeout_seconds: int,
    *,
    interactive: bool,
    progress: ProgressCallback,
    deadline: float | None = None,
) -> bool:
    """Wait until the real portal form (or the challenge) is gone."""
    started = time.time()
    last_report = 0.0
    challenge_seen = False
    hard_deadline = deadline if deadline is not None else time.monotonic() + timeout_seconds

    while time.time() - started < timeout_seconds and _deadline_left(hard_deadline) > 0:
        try:
            if page.is_closed():
                _LOGGER.warning("Chrome page was closed by the user.")
                return False
        except Exception:
            return False

        if _page_has_portal(page):
            return True

        if _is_cloudflare_challenge(page):
            challenge_seen = True

        elapsed = time.time() - started
        if interactive and challenge_seen and elapsed - last_report >= 20:
            try:
                page.bring_to_front()
            except Exception:
                pass
            remaining = max(0, int(min(timeout_seconds - elapsed, _deadline_left(hard_deadline))))
            _report(
                progress,
                "🛡️ <b>Очікую проходження капчі.</b>\n"
                "Перейдіть до вікна Chrome. Якщо бачите кнопку "
                "«Підтвердіть, що ви людина» — натисніть її.\n"
                f"<i>Залишилось ~{remaining} с.</i>",
            )
            last_report = elapsed

        time.sleep(0.5)

    return _page_has_portal(page)


def _page_csrf(page) -> str:
    try:
        return page.evaluate(
            """() => {
                const el = document.querySelector('#gpvForm input[name="csrf"]');
                return el ? el.value : '';
            }"""
        ) or ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Site API helpers
# ---------------------------------------------------------------------------

_AUTOCOMPLETE_JS = """
async ({type, q, ref}) => {
    const url = '/api/autocomplete.php?type=' + encodeURIComponent(type) +
                '&q=' + encodeURIComponent(q) +
                '&ref=' + encodeURIComponent(ref || '');
    const response = await fetch(url, {
        headers: {'X-Requested-With': 'XMLHttpRequest'}
    });
    if (!response.ok) throw new Error('autocomplete HTTP ' + response.status);
    return await response.json();
}
"""

_FILL_AND_SUBMIT_JS = """
(payload) => {
    const form = document.getElementById('gpvForm');
    if (!form) throw new Error('gpvForm not found');

    const setValue = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.value = value == null ? '' : String(value);
    };

    const radio = form.querySelector(
        'input[name="type"][value="' + payload.type + '"]'
    );
    if (radio) {
        radio.checked = true;
        radio.dispatchEvent(new Event('change', {bubbles: true}));
    }

    if (payload.type === 'address') {
        setValue('cityId', payload.city_id);
        setValue('cityInput', payload.city_label);
        setValue('streetId', payload.street_id);
        setValue('streetInput', payload.street_label);
        setValue('houseId', payload.house_id);
        setValue('houseInput', payload.house_label);
        setValue('selectedEic', '');
    } else {
        setValue('gpvValue', payload.value);
    }

    const result = document.getElementById('gpvResult');
    if (result) {
        result.innerHTML = '<div class="loading">Завантаження даних...</div>';
    }

    form.dispatchEvent(new Event('submit', {cancelable: true, bubbles: true}));
    return true;
}
"""

_DIRECT_SEARCH_JS = """
async ({payload, selectedEic}) => {
    const form = document.getElementById('gpvForm');
    const csrfEl = form ? form.querySelector('input[name="csrf"]') : null;
    const csrf = csrfEl ? csrfEl.value : '';

    const fd = new FormData();
    fd.set('csrf', csrf);
    fd.set('selected_eic', selectedEic || '');
    fd.set('website', '');
    fd.set('type', payload.type);

    if (payload.type === 'address') {
        fd.set('value', payload.house_id || '');
        fd.set('city_id', payload.city_id || '');
        fd.set('city_label', payload.city_label || '');
        fd.set('street_id', payload.street_id || '');
        fd.set('street_label', payload.street_label || '');
        fd.set('house_id', payload.house_id || '');
        fd.set('house_label', payload.house_label || '');
    } else {
        fd.set('value', payload.value || '');
    }

    const response = await fetch('/api/search.php', {
        method: 'POST',
        body: fd,
        headers: {'X-Requested-With': 'XMLHttpRequest'}
    });

    const text = await response.text();
    let json = null;
    try { json = JSON.parse(text); } catch (e) {}

    return {
        status: response.status,
        json: json,
        text: json ? null : text.slice(0, 2000)
    };
}
"""


def _autocomplete(page, item_type: str, query: str, ref: str = "") -> list[dict[str, Any]]:
    result = page.evaluate(
        _AUTOCOMPLETE_JS,
        {"type": item_type, "q": query, "ref": ref},
    )
    items = (result or {}).get("items") or []
    return [item for item in items if isinstance(item, dict)]


_CITY_PREFIXES = (
    "місто", "м.", "м ", "смт.", "смт ", "селище", "с.", "с ", "село",
)
_STREET_PREFIXES = (
    "вулиця", "вул.", "вул ", "проспект", "просп.", "просп ", "провулок",
    "пров.", "пров ", "бульвар", "б-р ", "площа", "пл.", "пл ", "набережна",
    "наб.", "наб ", "шосе", "проїзд", "тупик",
)


def _strip_address_prefix(value: str, prefixes: tuple) -> str:
    text = (value or "").strip()
    lowered = text.lower()
    for prefix in prefixes:
        marker = prefix.strip().lower()
        if not marker or not lowered.startswith(marker):
            continue
        # Do not cut real names: "Провідна" must not become "ідна".
        tail = lowered[len(marker):len(marker) + 1]
        if tail and tail not in (" ", ".") and not marker.endswith("."):
            continue
        rest = text[len(marker):].lstrip(" .")
        if rest:
            return rest
    return text


_CYRILLIC_FOLD = str.maketrans({
    "і": "и", "ї": "и", "ы": "и",
    "є": "е", "э": "е", "ё": "е",
    "ґ": "г",
    "ъ": "",
    "я": "а", "ю": "у", "й": "и",
})


def _normalize_house_text(value: str) -> str:
    """Turn "12 к1", "12-1" and "12 1" into the canonical "12/1"."""
    text = (value or "").strip().lower()
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"(?<=\d)\s*(?:корпус|корп|к)\.?\s*(?=\d)", "/", text)
    text = re.sub(r"(?<=\d)\s+(?=\d)", "/", text)
    text = re.sub(r"(?<=\d)\s+(?=[а-яa-z])", "", text)
    text = text.replace("\\", "/").replace("-", "/")
    text = re.sub(r"/+", "/", text)
    return text


def _normalize_address_text(value: str, kind: str = "") -> str:
    """Lowercase and remove punctuation / type words used for comparisons."""
    text = (value or "").strip().lower()
    text = text.replace("’", "'").replace("`", "'").replace("ʼ", "'")
    if kind == "city" and "(" in text:
        text = text.split("(", 1)[0].strip()
    text = re.sub(r"[.,;:()\[\]{}\"'«»]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()

    if kind == "city":
        text = _strip_address_prefix(text, _CITY_PREFIXES)
    elif kind == "street":
        text = _strip_address_prefix(text, _STREET_PREFIXES)

    text = text.translate(_CYRILLIC_FOLD)
    if kind == "house":
        text = _normalize_house_text(text)
    return text


def _score_candidate(query: str, label: str, kind: str = "") -> float:
    """Fuzzy similarity between the user's input and a site label."""
    query_norm = _normalize_address_text(query, kind)
    label_norm = _normalize_address_text(label, kind)
    if not query_norm or not label_norm:
        return 0.0
    if query_norm == label_norm:
        return 1.0

    if kind == "house":
        # "12/1" and "12" are different buildings.
        if ("/" in query_norm) != ("/" in label_norm):
            return 0.5
        return SequenceMatcher(None, query_norm, label_norm).ratio()

    if query_norm in label_norm or label_norm in query_norm:
        shorter = min(len(query_norm), len(label_norm))
        longer = max(len(query_norm), len(label_norm))
        return 0.9 + 0.1 * (shorter / longer)

    ratio = SequenceMatcher(None, query_norm, label_norm).ratio()
    query_tokens = set(query_norm.split())
    label_tokens = set(label_norm.split())
    if query_tokens and label_tokens:
        overlap = len(query_tokens & label_tokens) / max(len(query_tokens), len(label_tokens))
        ratio = max(ratio, 0.6 * ratio + 0.4 * overlap)
    return ratio


def _rank_autocomplete_items(
    items: list[dict[str, Any]], query: str, kind: str = ""
) -> list[dict[str, Any]]:
    ranked: list[dict[str, Any]] = []
    seen = set()
    for item in items:
        identifier = str(item.get("id") or "")
        label = str(item.get("label") or "")
        if not identifier or not label or identifier in seen:
            continue
        seen.add(identifier)
        ranked.append({
            "id": identifier,
            "label": label,
            "score": round(_score_candidate(query, label, kind), 4),
        })
    ranked.sort(key=lambda entry: entry["score"], reverse=True)
    return ranked


def _query_variants(value: str, kind: str) -> list[str]:
    """Try the user's spelling first, then common abbreviations."""
    value = (value or "").strip()
    if not value:
        return []

    variants = [value]
    compact = re.sub(r"\s+", " ", value.replace(".", " ")).strip()

    if kind in ("city", "street"):
        prefixes = _CITY_PREFIXES if kind == "city" else _STREET_PREFIXES
        stripped = _strip_address_prefix(compact, prefixes)
        variants.append(stripped)
        if "(" in stripped:
            variants.append(stripped.split("(", 1)[0].strip())
    elif kind == "house":
        variants.append(value.replace(" ", ""))
        for separator in ("/", "\\", "-", "к", "К", "корпус", "корп."):
            if separator in value:
                prefix = value.split(separator, 1)[0].strip()
                if prefix:
                    variants.append(prefix)
        numeric = re.match(r"^(\d+[A-Za-zА-Яа-яІіЇїЄєҐґ]?)", value)
        if numeric:
            variants.append(numeric.group(1))
        digits = re.match(r"^(\d+)", value)
        if digits:
            variants.append(digits.group(1))

    result: list[str] = []
    for variant in variants:
        variant = variant.strip()
        if variant and variant not in result:
            result.append(variant)
    return result


def _resolve_autocomplete_ranked(
    page,
    kind: str,
    value: str,
    ref: str = "",
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    seen_queries = set()
    for query in _query_variants(value, kind):
        if query in seen_queries:
            continue
        seen_queries.add(query)
        try:
            collected.extend(_autocomplete(page, kind, query, ref))
        except Exception as err:
            _LOGGER.debug("Autocomplete %s/%s failed: %s", kind, query, err)
    return _rank_autocomplete_items(collected, value, kind)


def _resolve_autocomplete_options(
    page,
    kind: str,
    value: str,
    ref: str = "",
    limit: int = 6,
) -> list[dict[str, Any]]:
    ranked = _resolve_autocomplete_ranked(page, kind, value, ref)
    if not ranked:
        return []
    best = ranked[0]["score"]
    if best < 0.55:
        return []
    threshold = max(0.55, best - 0.18)
    return [item for item in ranked if item["score"] >= threshold][:limit]


def _pick_clear_option(options: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick an option only when it is clearly the best one."""
    if not options:
        return None
    best = options[0]
    if best["score"] >= 0.999:
        return best
    if best["score"] < 0.72:
        return None
    if len(options) == 1 or best["score"] - options[1]["score"] >= 0.06:
        return best
    return None


def _resolve_autocomplete(
    page,
    kind: str,
    value: str,
    ref: str = "",
) -> dict[str, Any] | None:
    options = _resolve_autocomplete_options(page, kind, value, ref)
    return _pick_clear_option(options)


def _remember_resolved_stage(
    profile: dict[str, Any], kind: str, item: dict[str, Any]
) -> None:
    identifier = str(item.get("id") or "")
    label = str(item.get("label") or "")
    if kind == "city":
        profile["city_id"] = identifier
        if label:
            profile["city_label"] = label
            profile["settlement"] = label
    elif kind == "street":
        profile["street_id"] = identifier
        if label:
            profile["street_label"] = label
            profile["street"] = label
    elif kind == "house":
        profile["house_id"] = identifier
        if label:
            profile["house_label"] = label
            profile["house"] = label


def _resolve_search_payload(page, profile: dict[str, Any]) -> dict[str, Any]:
    """Build the payload for /api/search.php from the saved profile."""
    eic = str(profile.get("eic") or "").strip()
    if eic:
        return {"type": "eic", "value": eic}

    account = str(profile.get("account_number") or "").strip()
    if account:
        return {"type": "account", "value": account}

    city = str(profile.get("settlement") or "").strip()
    street = str(profile.get("street") or "").strip()
    house = str(profile.get("house") or "").strip()

    city_id = str(profile.get("city_id") or "").strip()
    street_id = str(profile.get("street_id") or "").strip()
    house_id = str(profile.get("house_id") or "").strip()
    if city_id and street_id and (house_id or not house):
        return {
            "type": "address",
            "city_id": city_id,
            "city_label": str(profile.get("city_label") or city),
            "street_id": street_id,
            "street_label": str(profile.get("street_label") or street),
            "house_id": house_id,
            "house_label": str(profile.get("house_label") or house),
        }

    if not city or not street:
        raise ProfileIncomplete(
            "Не задано адресу. Вкажіть населений пункт, вулицю та будинок "
            "у розділі /address."
        )

    if city_id:
        city_item: dict[str, Any] | None = {
            "id": city_id,
            "label": str(profile.get("city_label") or city),
        }
    else:
        city_options = _resolve_autocomplete_options(page, "city", city)
        city_item = _pick_clear_option(city_options)
        if not city_item:
            if city_options:
                raise AddressChoiceRequired("city", city, city_options, profile)
            raise ProfileIncomplete(
                f"Не вдалося знайти населений пункт «{city}» на сайті. "
                "Перевірте адресу в /address."
            )
        _remember_resolved_stage(profile, "city", city_item)

    house_item: dict[str, Any] | None = None
    if street_id:
        street_item: dict[str, Any] | None = {
            "id": street_id,
            "label": str(profile.get("street_label") or street),
        }
    else:
        street_options = _resolve_autocomplete_options(
            page, "street", street, str(city_item.get("id") or "")
        )
        street_item = _pick_clear_option(street_options)

        # Streets may differ only by type; the house number disambiguates them.
        if not street_item and house and street_options:
            matches = []
            for candidate in street_options[:5]:
                candidate_house = _resolve_autocomplete(
                    page, "house", house, str(candidate.get("id") or "")
                )
                if candidate_house:
                    matches.append((candidate, candidate_house))
            if len(matches) == 1:
                street_item, house_item = matches[0]

        if not street_item:
            if street_options:
                raise AddressChoiceRequired("street", street, street_options, profile)
            raise ProfileIncomplete(
                f"Не вдалося знайти вулицю «{street}» у "
                f"{city_item.get('label') or city}. Перевірте адресу в /address."
            )
        _remember_resolved_stage(profile, "street", street_item)
        if house_item:
            _remember_resolved_stage(profile, "house", house_item)

    if house and not house_item and not house_id:
        house_options = _resolve_autocomplete_options(
            page, "house", house, str(street_item.get("id") or "")
        )
        house_item = _pick_clear_option(house_options)
        if not house_item:
            if house_options:
                raise AddressChoiceRequired("house", house, house_options, profile)
            raise ProfileIncomplete(
                f"Не вдалося знайти будинок «{house}» на вулиці "
                f"{street_item.get('label') or street}. Перевірте адресу в /address."
            )
        _remember_resolved_stage(profile, "house", house_item)

    return {
        "type": "address",
        "city_id": str(city_item.get("id") or ""),
        "city_label": str(city_item.get("label") or city),
        "street_id": str(street_item.get("id") or ""),
        "street_label": str(street_item.get("label") or street),
        "house_id": str(house_item.get("id") or "") if house_item else house_id,
        "house_label": (
            str(house_item.get("label") or house)
            if house_item
            else str(profile.get("house_label") or house)
        ),
    }


_READ_SITE_ADDRESS_JS = """
() => {
    const result = {};
    try {
        const raw = localStorage.getItem('gpvSearchHistory');
        if (raw) {
            const history = JSON.parse(raw);
            const a = history && history.addressData;
            if (a) {
                result.city_id = a.cityId || '';
                result.city_label = a.cityLabel || '';
                result.street_id = a.streetId || '';
                result.street_label = a.streetLabel || '';
                result.house_id = a.houseId || a.value || '';
                result.house_label = a.houseLabel || '';
            }
        }
    } catch (e) {}

    const val = (id) => {
        const el = document.getElementById(id);
        return el ? String(el.value || '') : '';
    };
    if (!result.city_id) result.city_id = val('cityId');
    if (!result.city_label) result.city_label = val('cityInput');
    if (!result.street_id) result.street_id = val('streetId');
    if (!result.street_label) result.street_label = val('streetInput');
    if (!result.house_id) result.house_id = val('houseId');
    if (!result.house_label) result.house_label = val('houseInput');
    return result;
}
"""


def _read_site_address(page) -> dict[str, Any] | None:
    try:
        data = page.evaluate(_READ_SITE_ADDRESS_JS) or {}
    except Exception as err:
        _LOGGER.debug("Could not read the site-stored address: %s", err)
        return None
    if data.get("city_id") and data.get("street_id"):
        return data
    return None


def _remember_site_address(profile: dict[str, Any], address: dict[str, Any]) -> None:
    """Persist address ids/labels read from the site into the profile."""
    changed = False
    for key in ("city_id", "city_label", "street_id", "street_label", "house_id", "house_label"):
        value = str(address.get(key) or "").strip()
        if value and str(profile.get(key) or "") != value:
            profile[key] = value
            changed = True

    for address_key, profile_key in (
        ("city_label", "settlement"),
        ("street_label", "street"),
        ("house_label", "house"),
    ):
        value = str(address.get(address_key) or "").strip()
        if value and str(profile.get(profile_key) or "") != value:
            profile[profile_key] = value
            changed = True

    if changed:
        save_user_profile(profile)
        _LOGGER.info(
            "Remembered site address: %s, %s, %s (chat=%s)",
            profile.get("settlement"),
            profile.get("street"),
            profile.get("house"),
            profile.get("chat_id"),
        )


def _wait_for_site_address(
    page,
    timeout_seconds: int,
    progress: ProgressCallback,
    deadline: float | None = None,
) -> dict[str, Any] | None:
    started = time.time()
    last_report = -20.0
    hard_deadline = deadline if deadline is not None else time.monotonic() + timeout_seconds
    while time.time() - started < timeout_seconds and _deadline_left(hard_deadline) > 0:
        try:
            if page.is_closed():
                return None
        except Exception:
            return None

        address = _read_site_address(page)
        if address:
            return address

        elapsed = time.time() - started
        if elapsed - last_report >= 20:
            _report(
                progress,
                "📍 <b>Введіть адресу у вікні Chrome.</b>\n"
                "Оберіть населений пункт, вулицю та будинок, після чого "
                "натисніть «Перевірити адресу».\n"
                "<i>Бот підхопить введені дані та збереже їх автоматично.</i>",
            )
            last_report = elapsed

        time.sleep(1)

    return None


def _search_direct(
    page,
    payload: dict[str, Any],
    selected_eic: str = "",
) -> dict[str, Any]:
    result = page.evaluate(
        _DIRECT_SEARCH_JS,
        {"payload": payload, "selectedEic": selected_eic},
    ) or {}

    status = int(result.get("status") or 0)
    data = result.get("json")

    if status == 403:
        raise RuntimeError("Cloudflare знову заблокував запит (HTTP 403).")
    if status >= 400:
        raise RuntimeError(f"Сайт повернув HTTP {status}.")
    if not isinstance(data, dict):
        raise RuntimeError(
            "Сайт повернув не JSON. Можливо, знову з'явилася капча. "
            f"Фрагмент відповіді: {str(result.get('text') or '')[:300]}"
        )
    return data


def _tables_have_data(data: dict[str, Any]) -> bool:
    for table in data.get("tables") or []:
        if not isinstance(table, dict) or table.get("empty"):
            continue
        for row in table.get("rows") or []:
            if not isinstance(row, dict):
                continue
            for cell in row.get("cells") or []:
                if isinstance(cell, dict) and cell.get("segments"):
                    return True
    return False


def _pick_address_eic(data: dict[str, Any]) -> str | None:
    """Choose the EIC when the site asks which of several addresses to use."""
    addresses = data.get("addresses")
    if not isinstance(addresses, dict) or not addresses:
        return None
    # The dict maps eic -> label; prefer an EIC that is explicitly active.
    for eic in addresses:
        if str(eic).strip():
            return str(eic)
    return None


def _submit_search(page, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
    """Submit the site's form and capture the JSON response it renders."""
    data: dict[str, Any] | None = None
    rendered_by_site = False

    try:
        with page.expect_response(
            lambda response: (
                "/api/search.php" in response.url
                and response.request.method.upper() == "POST"
            ),
            timeout=_remaining_ms(deadline, 20000),
        ) as response_info:
            page.evaluate(_FILL_AND_SUBMIT_JS, payload)

        response = response_info.value
        if response.status >= 400:
            raise RuntimeError(f"search.php HTTP {response.status}")
        data = response.json()
        rendered_by_site = True
    except _DeadlineExceeded:
        raise
    except Exception as err:
        _LOGGER.warning("Could not capture form submission (%s); using API", err)
        data = _search_direct(page, payload)

    if not isinstance(data, dict):
        data = _search_direct(page, payload)
        rendered_by_site = False

    # Multiple matching addresses: repeat the search for one concrete address
    # so the user always sees an actual schedule.
    if not _tables_have_data(data):
        selected_eic = _pick_address_eic(data)
        if selected_eic:
            _LOGGER.info("Multiple addresses found, selecting EIC %s", selected_eic)
            data = _search_direct(page, payload, selected_eic=selected_eic)
            rendered_by_site = False

    if rendered_by_site:
        try:
            page.wait_for_selector(
                ".gpv-table, #gpvResult .alert",
                timeout=_remaining_ms(deadline, 8000),
            )
        except Exception:
            pass

    return data


# ---------------------------------------------------------------------------
# Browser session (one Chrome reused between scrapes)
# ---------------------------------------------------------------------------

class _BrowserSession:
    """Owns Playwright + Chrome. Must only be used by the runner thread."""

    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None
        self.visible = False

    def is_alive(self) -> bool:
        try:
            return bool(
                self.page is not None
                and not self.page.is_closed()
                and self.browser is not None
                and self.browser.is_connected()
            )
        except Exception:
            return False

    def start(self, progress: ProgressCallback, visible: bool = False) -> None:
        self.close()
        _report(progress, "🖥️ <b>Запускаю Chrome…</b>")
        process, port = _launch_chrome(CHROME_DEBUG_PORT, visible)
        self.process = process
        self.visible = visible
        try:
            self.playwright = sync_playwright().start()
            self.browser = self.playwright.chromium.connect_over_cdp(
                f"http://127.0.0.1:{port}"
            )
            self.context = (
                self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
            )
            self.page = (
                self.context.pages[0] if self.context.pages else self.context.new_page()
            )
            self.page.set_default_timeout(15000)
            self.page.set_default_navigation_timeout(45000)

            # The persistent Chrome profile normally keeps cf_clearance, but
            # restore the saved cookies as well so a fresh profile does not
            # have to solve the challenge again.
            cookies = load_cookies()
            if cookies:
                try:
                    self.context.add_cookies(cookies)
                except Exception as err:
                    _LOGGER.debug("Could not restore cookies: %s", err)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.browser is not None:
            try:
                self.browser.close()
            except Exception:
                pass
        if self.playwright is not None:
            try:
                self.playwright.stop()
            except Exception:
                pass
        _stop_chrome(self.process)
        self.process = None
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None


@dataclasses.dataclass
class _ScrapeJob:
    visible: bool
    interactive: bool
    timeout_seconds: int
    profile: dict[str, Any]
    progress: ProgressCallback = None


class _ScrapeRunner:
    """Serialises scrapes onto a dedicated thread that owns the browser."""

    _STOP = object()

    def __init__(self) -> None:
        self._jobs: queue.Queue[Any] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._thread_guard = threading.Lock()
        self._session: _BrowserSession | None = None
        self._stopped = False

    def _ensure_thread(self) -> None:
        with self._thread_guard:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._loop, name="voe-scraper", daemon=True
            )
            self._thread.start()

    def submit(self, job: _ScrapeJob) -> dict[str, Any]:
        self._ensure_thread()
        slot: dict[str, Any] = {"done": threading.Event(), "result": None}
        self._jobs.put((job, slot))
        hard_timeout = job.timeout_seconds * 2 + 60
        if not slot["done"].wait(hard_timeout):
            return {
                "success": False,
                "need_captcha": False,
                "error": (
                    "Скрапер не відповів вчасно. Спробуйте ще раз за хвилину."
                ),
            }
        return slot["result"] or {
            "success": False,
            "need_captcha": False,
            "error": "Порожня відповідь скрапера.",
        }

    def shutdown(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._thread is None or not self._thread.is_alive():
            return
        done = threading.Event()
        self._jobs.put((self._STOP, {"done": done, "result": None}))
        done.wait(10)

    def _loop(self) -> None:
        while True:
            item = self._jobs.get()
            if item is None:
                continue
            job, slot = item
            if job is self._STOP:
                self._close_session()
                slot["done"].set()
                return
            try:
                slot["result"] = self._process(job)
            except _DeadlineExceeded as err:
                _LOGGER.warning("Scrape deadline exceeded: %s", err)
                slot["result"] = {
                    "success": False,
                    "need_captcha": False,
                    "error": "Перевищено ліміт часу на оновлення графіка.",
                }
            except Exception as err:  # noqa: BLE001 - never kill the worker
                _LOGGER.exception("Unexpected scraper failure: %s", err)
                slot["result"] = {
                    "success": False,
                    "need_captcha": False,
                    "error": str(err) or err.__class__.__name__,
                }
            finally:
                slot["done"].set()

    def _close_session(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None

    def _process(self, job: _ScrapeJob) -> dict[str, Any]:
        with _SCRAPE_LOCK, _process_lock(timeout=job.timeout_seconds) as acquired:
            if not acquired:
                return {
                    "success": False,
                    "need_captcha": False,
                    "error": (
                        "Зараз виконується інший процес оновлення "
                        "(наприклад, тестовий запуск). Спробуйте пізніше."
                    ),
                }
            deadline = time.monotonic() + job.timeout_seconds
            for attempt in (1, 2):
                session = self._session
                need_new = session is None or not session.is_alive()
                if (
                    session is not None
                    and job.visible
                    and not session.visible
                ):
                    # The user needs the window to solve a captcha.
                    need_new = True
                if need_new:
                    self._close_session()
                    session = _BrowserSession()
                    self._session = session
                    session.start(job.progress, visible=job.visible)

                try:
                    return _scrape_with_session(session, job, deadline)
                except _BrowserLost as err:
                    _LOGGER.warning("Browser lost (attempt %s): %s", attempt, err)
                    self._close_session()
                    if attempt == 2:
                        return {
                            "success": False,
                            "need_captcha": False,
                            "error": "Браузер Chrome не втримав сесію. Спробуйте ще раз.",
                        }
            return {
                "success": False,
                "need_captcha": False,
                "error": "Не вдалося запустити Chrome.",
            }

    def is_busy(self) -> bool:
        return _SCRAPE_LOCK.locked()


_RUNNER = _ScrapeRunner()
atexit.register(_RUNNER.shutdown)


def is_scraping() -> bool:
    """True while a scrape is in progress (used for UX messages)."""
    return _RUNNER.is_busy()


# ---------------------------------------------------------------------------
# Public scraper API
# ---------------------------------------------------------------------------

def scrape_voe(
    headless: bool = True,
    interactive_solve: bool = False,
    timeout_ms: int = 60000,
    progress: ProgressCallback = None,
    profile: dict[str, Any] | None = None,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Open the VOE site, resolve the saved address and return a parsed schedule.

    :param headless: kept for backwards compatibility.  Background mode is still
        a real Chrome window, it is just placed off-screen (Cloudflare rejects
        headless browsers).
    :param interactive_solve: show the window so a captcha can be solved.
    :param timeout_ms: navigation timeout hint in milliseconds.
    :param progress: optional callback receiving HTML status strings.
    :param profile: profile dict with address/account/chat_id.
    :param timeout_seconds: hard deadline for this scrape.
    """
    interactive = bool(interactive_solve) or not bool(headless)
    visible = interactive
    if profile is None:
        profile = load_cli_profile()

    has_address = bool(
        str(profile.get("settlement") or "").strip()
        and str(profile.get("street") or "").strip()
    )
    has_site_ids = bool(
        str(profile.get("city_id") or "").strip()
        and str(profile.get("street_id") or "").strip()
    )
    has_account = bool(
        str(profile.get("account_number") or "").strip()
        or str(profile.get("eic") or "").strip()
    )
    allow_interactive_setup = bool(visible and interactive)

    if (
        not (has_address or has_site_ids or has_account)
        and (not allow_interactive_setup or site_address_ignored())
    ):
        return {
            "success": False,
            "need_captcha": False,
            "need_profile": True,
            "message": (
                "Спочатку вкажіть адресу (населений пункт, вулиця, будинок) "
                "або особовий рахунок у розділі /address."
            ),
        }

    if timeout_seconds is None:
        timeout_seconds = (
            SCRAPE_INTERACTIVE_TIMEOUT_SECONDS if interactive else SCRAPE_TIMEOUT_SECONDS
        )

    job = _ScrapeJob(
        visible=visible,
        interactive=interactive,
        timeout_seconds=int(timeout_seconds),
        profile=profile,
        progress=progress,
    )
    return _RUNNER.submit(job)


def _scrape_with_session(
    session: _BrowserSession,
    job: _ScrapeJob,
    deadline: float,
) -> dict[str, Any]:
    """Run one scrape on a (possibly reused) browser session."""
    profile = job.profile
    progress = job.progress
    page = session.page
    if page is None:
        raise _BrowserLost("Сторінка Chrome недоступна.")

    if job.visible:
        try:
            page.bring_to_front()
        except Exception:
            pass

    _report(
        progress,
        "🌐 <b>Відкриваю disconnection.voe.com.ua…</b>\n"
        "<i>Cloudflare може перевіряти браузер кілька секунд.</i>",
    )

    try:
        page.goto(VOE_URL, wait_until="domcontentloaded", timeout=_remaining_ms(deadline, 45000))
    except PlaywrightError as err:
        _LOGGER.warning("Navigation error: %s", err)
        if not session.is_alive():
            raise _BrowserLost(str(err)) from err
        if _deadline_left(deadline) <= 0:
            raise _DeadlineExceeded("Не вдалося відкрити сайт вчасно.") from err
        # Cloudflare sometimes aborts the first navigation while solving the
        # challenge.  Give it one more short attempt.
        time.sleep(2)
        try:
            page.reload(wait_until="domcontentloaded", timeout=_remaining_ms(deadline, 30000))
        except PlaywrightError as reload_err:
            if not session.is_alive():
                raise _BrowserLost(str(reload_err)) from reload_err
            return {
                "success": False,
                "need_captcha": True,
                "message": (
                    "Не вдалося відкрити сайт: Chrome перервав завантаження "
                    "під час перевірки Cloudflare. Спробуйте ще раз."
                ),
            }

    captcha_timeout = (
        SCRAPE_INTERACTIVE_TIMEOUT_SECONDS if job.interactive else job.timeout_seconds
    )
    if not _wait_for_portal(
        page,
        captcha_timeout,
        interactive=job.interactive,
        progress=progress,
        deadline=deadline,
    ):
        if not session.is_alive():
            raise _BrowserLost("Chrome page closed during the challenge.")
        return {
            "success": False,
            "need_captcha": True,
            "message": (
                "Cloudflare не пропустив браузер. "
                "Спробуйте пізніше або пройдіть капчу у вікні Chrome "
                "(python main.py --solve)."
            ),
        }

    _report(
        progress,
        "✅ <b>Сайт доступний.</b>\n"
        "📍 Шукаю вашу адресу та графік відключень…",
    )

    # CSRF token can be empty if the page was restored from cache.
    if not _page_csrf(page):
        try:
            page.reload(wait_until="domcontentloaded", timeout=_remaining_ms(deadline, 30000))
            _wait_for_portal(
                page, 30, interactive=job.interactive, progress=progress, deadline=deadline
            )
        except PlaywrightError as err:
            if not session.is_alive():
                raise _BrowserLost(str(err)) from err

    has_address = bool(
        str(profile.get("settlement") or "").strip()
        and str(profile.get("street") or "").strip()
    )
    has_site_ids = bool(
        str(profile.get("city_id") or "").strip()
        and str(profile.get("street_id") or "").strip()
    )
    has_account = bool(
        str(profile.get("account_number") or "").strip()
        or str(profile.get("eic") or "").strip()
    )

    # No address saved in the bot: take it from the site (localStorage or the
    # form the user just filled in the visible window).
    if not (has_address or has_site_ids or has_account) and not site_address_ignored():
        site_address = (
            _wait_for_site_address(page, 240, progress, deadline=deadline)
            if job.interactive
            else None
        )
        if site_address:
            _remember_site_address(profile, site_address)
            label = ", ".join(
                part for part in (
                    str(site_address.get("city_label") or "").strip(),
                    str(site_address.get("street_label") or "").strip(),
                    str(site_address.get("house_label") or "").strip(),
                ) if part
            ) or "адресу з сайту"
            _report(
                progress,
                f"📍 <b>Адресу з сайту збережено:</b> {_safe_text(label)}\n"
                "Завантажую графік…",
            )
        else:
            return {
                "success": False,
                "need_captcha": False,
                "need_profile": True,
                "message": (
                    "Не вдалося прочитати адресу з сайту. Введіть її "
                    "в боті: /address Вінниця, Тестова, 12"
                ),
            }

    try:
        payload = _resolve_search_payload(page, profile)
    except AddressChoiceRequired as choice:
        # Persist stages that were already resolved so the selected option can
        # continue from there.
        save_user_profile(profile)
        stage_name = {
            "city": "населений пункт",
            "street": "вулицю",
            "house": "будинок",
        }.get(choice.stage, choice.stage)
        return {
            "success": False,
            "need_captcha": False,
            "need_address_choice": True,
            "stage": choice.stage,
            "query": choice.query,
            "choices": choice.choices[:6],
            "message": (
                f"Уточніть {stage_name} «{choice.query}»: "
                "на сайті є кілька схожих варіантів."
            ),
        }
    except ProfileIncomplete as err:
        return {
            "success": False,
            "need_captcha": False,
            "need_profile": True,
            "message": str(err),
        }

    if payload.get("type") == "address":
        _remember_site_address(profile, payload)
        label = ", ".join(
            part for part in (
                str(payload.get("city_label") or "").strip(),
                str(payload.get("street_label") or "").strip(),
                str(payload.get("house_label") or "").strip(),
            ) if part
        )
        if label:
            _report(progress, f"📍 <b>Адреса:</b> {_safe_text(label)}")

    try:
        data = _submit_search(page, payload, deadline)
    except PlaywrightError as err:
        if not session.is_alive():
            raise _BrowserLost(str(err)) from err
        raise

    if data.get("ok") is False:
        message = data.get("message") or data.get("error") or "сайт повернув помилку"
        return {
            "success": False,
            "need_captcha": False,
            "error": str(message),
        }

    parsed = parse_voe_api_response(data)
    if parsed is None:
        return {
            "success": False,
            "need_captcha": False,
            "error": (
                "Не вдалося розпізнати відповідь сайту. "
                "Увімкніть DEBUG_DUMPS=true і перевірте збережений JSON."
            ),
        }

    # Remember the queue only when the site actually reported it.
    if parsed.get("queue_detected") and parsed.get("queue"):
        detected = str(parsed["queue"])
        if str(profile.get("queue") or "") != detected:
            profile["queue"] = detected
            save_user_profile(profile)

    # Cache strictly by queue when known, otherwise by address/account so a
    # guessed queue number can never overwrite another queue's schedule.
    if parsed.get("queue_detected") and parsed.get("queue"):
        cache_key = save_schedule(parsed, key=f"q:{parsed['queue']}")
    else:
        if not parsed.get("queue") and profile.get("queue"):
            parsed["queue"] = str(profile["queue"])
            parsed["queue_from_profile"] = True
        cache_key = save_schedule(parsed, key=schedule_cache_key(profile))
    parsed["cache_key"] = cache_key

    if DEBUG_DUMPS:
        _write_diagnostics(page, data)

    try:
        cookies = session.context.cookies() if session.context else []
        if cookies:
            save_cookies(cookies)
    except Exception as err:
        _LOGGER.debug("Could not save cookies: %s", err)

    return {
        "success": True,
        "need_captcha": False,
        "cache_key": cache_key,
        "data": parsed,
    }


def _write_diagnostics(page, data: dict[str, Any]) -> None:
    """Store the HTML dump and raw API payload (opt-in, contains user data)."""
    try:
        HTML_DUMP_FILE.write_text(page.content(), encoding="utf-8")
        _LOGGER.info("Saved HTML dump to %s", HTML_DUMP_FILE.name)
    except Exception as err:
        _LOGGER.debug("Could not save HTML dump: %s", err)

    try:
        packets = [{"url": "/api/search.php", "data": data}]
        RAW_PACKETS_FILE.write_text(
            json.dumps(packets, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _LOGGER.info("Saved JSON API response to %s", RAW_PACKETS_FILE.name)
    except Exception as err:
        _LOGGER.debug("Could not save raw packets: %s", err)


def _safe_text(value: Any) -> str:
    return (
        str(value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _report(callback: ProgressCallback, text: str) -> None:
    """Call a progress callback without ever breaking the scrape."""
    if callback is None:
        return
    try:
        callback(text)
    except Exception as err:
        _LOGGER.debug("Progress callback failed: %s", err)
