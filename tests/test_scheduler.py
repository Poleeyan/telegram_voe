"""Scheduler regressions: notification targeting, opt-out and dedupe.

Fictional test addresses only: no real user data belongs in the test-suite.
"""
import asyncio
import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scheduler  # noqa: E402
import storage  # noqa: E402
from parser import parse_voe_api_response  # noqa: E402
from tests.helpers import load_fixture_payload  # noqa: E402


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, parse_mode=None):
        self.sent.append((int(chat_id), text))


class BroadcastTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        storage.configure_db(Path(self.tmp.name) / "test.db")
        self.addCleanup(self.tmp.cleanup)

        for chat_id, queue, notifications in (
            (101, "2.1", True),
            (102, "3.1", True),
            (103, "2.1", False),
            (104, "2.2", True),
        ):
            profile = storage.get_default_profile(chat_id)
            profile.update({
                "settlement": "Тестоград",
                "street": "Тестова",
                "house": "7",
                "queue": queue,
                "notifications": notifications,
            })
            storage.save_user_profile(profile, chat_id=chat_id)

        self._admin = scheduler.get_admin_chats
        scheduler.get_admin_chats = lambda: []
        self.addCleanup(lambda: setattr(scheduler, "get_admin_chats", self._admin))

        self.data = parse_voe_api_response(load_fixture_payload())
        self.data["cache_key"] = "q:2.1"

    def test_only_same_queue_and_enabled_users_are_notified(self):
        bot = FakeBot()
        worker = scheduler.BackgroundScheduler(bot)
        asyncio.run(worker._broadcast(self.data, previous_status="power_on"))

        chat_ids = [chat_id for chat_id, _ in bot.sent]
        self.assertIn(101, chat_ids)
        self.assertNotIn(102, chat_ids)  # different main queue
        self.assertNotIn(103, chat_ids)  # notifications disabled
        self.assertNotIn(104, chat_ids)  # different subqueue (2.2)
        self.assertTrue(all("2.1" in text for _, text in bot.sent))

    def test_retry_after_captcha_succeeds(self):
        worker = scheduler.BackgroundScheduler(FakeBot())
        profile = {"chat_id": 101, "queue": "2.1"}
        captcha = {"success": False, "need_captcha": True, "message": "cf"}
        ok = {"success": True, "cache_key": "q:2.1", "data": self.data}

        with (
            patch.object(scheduler, "CAPTCHA_RETRY_DELAY", 0),
            patch.object(worker, "_broadcast", new=AsyncMock()),
            patch.object(
                scheduler, "scrape_voe", side_effect=[captcha, ok]
            ) as mocked,
        ):
            asyncio.run(worker._check_profile("q:2.1", profile))

        # A cold Cloudflare challenge must not consume the whole 30-min cycle.
        self.assertEqual(mocked.call_count, 2)
        self.assertIsNotNone(storage.get_queue_state("q:2.1"))

    def test_repeat_scrape_is_deduplicated_by_hash(self):
        worker = scheduler.BackgroundScheduler(FakeBot())
        profile = {"chat_id": 101, "queue": "2.1"}

        def result(payload):
            return {"success": True, "cache_key": "q:2.1", "data": payload}

        changed = copy.deepcopy(self.data)
        changed["outage_intervals"] = changed["outage_intervals"][:1]

        with (
            patch.object(worker, "_broadcast", new=AsyncMock()) as broadcast,
            patch.object(
                scheduler,
                "scrape_voe",
                side_effect=[result(self.data), result(self.data), result(changed)],
            ),
        ):
            for _ in range(3):
                asyncio.run(worker._check_profile("q:2.1", profile))

        # First scrape stores the baseline, the second is identical, the third
        # changed the schedule -> exactly one notification.
        self.assertEqual(broadcast.await_count, 1)


if __name__ == "__main__":
    unittest.main()
