"""Address parsing, house normalisation and whitelist behaviour.

All addresses here are fictional test data — never a real user's address.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from scraper import _normalize_address_text, _normalize_house_text, _score_candidate  # noqa: E402

CITY = "Тестоград"
STREET = "Тестова"
HOUSE = "12/1"


class AddressParsingTest(unittest.TestCase):
    def setUp(self):
        from bot import _parse_address_text

        self.parse = _parse_address_text

    def test_full_address(self):
        self.assertEqual(
            self.parse(f"{CITY}, {STREET}, 7"),
            {"settlement": CITY, "street": STREET, "house": "7"},
        )

    def test_two_parts_without_comma(self):
        parsed = self.parse(f"{CITY}, {STREET} {HOUSE}")
        self.assertEqual(parsed["street"], STREET)
        self.assertEqual(parsed["house"], HOUSE)

    def test_only_city(self):
        self.assertEqual(self.parse(CITY), {"settlement": CITY, "street": "", "house": ""})


class HouseNormalisationTest(unittest.TestCase):
    def test_variants(self):
        for raw in ("12 к1", "12-1", "12 1", "12/1", "12корп.1"):
            self.assertEqual(_normalize_house_text(raw), HOUSE, raw)

    def test_letter_suffix(self):
        self.assertEqual(_normalize_house_text("12 б"), "12б")


class ScoringTest(unittest.TestCase):
    def test_exact_and_fuzzy(self):
        self.assertEqual(_score_candidate(STREET, f"вулиця {STREET}", "street"), 1.0)
        self.assertGreater(
            _score_candidate(STREET, "вулиця Тестовая", "street"), 0.7
        )
        self.assertLess(_score_candidate(STREET, "Інша", "street"), 0.5)

    def test_fractional_house_is_not_collapsed(self):
        self.assertLess(_score_candidate(HOUSE, "12", "house"), 0.7)

    def test_prefix_not_over_stripped(self):
        self.assertNotEqual(
            _normalize_address_text("Провідникова", "street"),
            _normalize_address_text("відникова", "street"),
        )


class WhitelistTest(unittest.TestCase):
    def setUp(self):
        self._enabled = config.WHITELIST_ENABLED
        self._chats = config.WHITELIST_CHATS
        self._admin = config.ADMIN_CHAT_ID

    def tearDown(self):
        config.WHITELIST_ENABLED = self._enabled
        config.WHITELIST_CHATS = self._chats
        config.ADMIN_CHAT_ID = self._admin

    def test_open_mode_allows_everyone(self):
        config.WHITELIST_ENABLED = False
        self.assertTrue(config.is_chat_allowed(1))

    def test_enabled_whitelist_allows_only_listed(self):
        config.WHITELIST_ENABLED = True
        config.WHITELIST_CHATS = "10,20"
        config.ADMIN_CHAT_ID = ""
        self.assertTrue(config.is_chat_allowed(10))
        self.assertFalse(config.is_chat_allowed(30))

    def test_empty_whitelist_fails_closed(self):
        config.WHITELIST_ENABLED = True
        config.WHITELIST_CHATS = ""
        config.ADMIN_CHAT_ID = ""
        self.assertFalse(config.is_chat_allowed(10))


if __name__ == "__main__":
    unittest.main()
