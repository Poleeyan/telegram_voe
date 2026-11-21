"""Storage regressions: strict per-user isolation and per-key schedule cache.

Fictional test address only: no real user data belongs in the test-suite.
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import storage  # noqa: E402
from parser import parse_voe_api_response  # noqa: E402
from tests.helpers import load_fixture_payload  # noqa: E402

TEST_PROFILE = {
    "settlement": "Тестоград",
    "street": "Тестова",
    "house": "7",
    "queue": "2.1",
}


class StorageIsolationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        storage.configure_db(Path(self.tmp.name) / "test.db")
        self.addCleanup(self.tmp.cleanup)

    def test_unknown_chat_gets_empty_profile(self):
        alice = storage.get_default_profile(111)
        alice.update(TEST_PROFILE)
        storage.save_user_profile(alice, chat_id=111)

        stranger = storage.load_user_profile(222)
        self.assertEqual(stranger["chat_id"], 222)
        self.assertEqual(stranger["settlement"], "")
        self.assertEqual(stranger["queue"], "")
        # The configured user is untouched.
        self.assertEqual(storage.load_user_profile(111)["queue"], "2.1")

    def test_missing_queue_does_not_fall_back_to_another_queue(self):
        sched = parse_voe_api_response(load_fixture_payload())
        storage.save_schedule(sched, key="q:2.1")

        self.assertIsNotNone(storage.load_schedule("q:2.1"))
        self.assertIsNone(storage.load_schedule("q:9.9"))
        self.assertIsNone(storage.load_schedule_for_profile({"queue": "9.9"}))
        self.assertIsNotNone(storage.load_schedule_for_profile({"queue": "2.1"}))

    def test_address_keyed_cache_for_unknown_queue(self):
        profile = {
            "settlement": "Тестоград",
            "street": "Тестова",
            "house": "7",
            "city_id": "1",
            "street_id": "2",
            "house_id": "3",
            "queue": "",
        }
        key = storage.schedule_cache_key(profile)
        self.assertTrue(key.startswith("a:"))
        sched = parse_voe_api_response(load_fixture_payload())
        storage.save_schedule(sched, key=key)
        self.assertIsNotNone(storage.load_schedule_for_profile(profile))

    def test_notifications_toggle_persists(self):
        profile = storage.get_default_profile(333)
        storage.save_user_profile(profile, chat_id=333)
        profile["notifications"] = False
        storage.save_user_profile(profile, chat_id=333)
        self.assertFalse(storage.load_user_profile(333)["notifications"])

    def test_queue_state_roundtrip(self):
        storage.save_queue_state("q:2.1", "2.1", "power_on", "abc")
        state = storage.get_queue_state("q:2.1")
        self.assertEqual(state["schedule_hash"], "abc")
        self.assertEqual(state["status_code"], "power_on")

    def test_debug_snapshot_has_no_addresses(self):
        alice = storage.get_default_profile(111)
        alice.update(TEST_PROFILE)
        storage.save_user_profile(alice, chat_id=111)
        blob = repr(storage.debug_snapshot())
        self.assertNotIn("Тестова", blob)
        self.assertNotIn("111", blob)


if __name__ == "__main__":
    unittest.main()
