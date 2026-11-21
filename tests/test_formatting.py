"""Formatting: escaping, staleness markers and notification content."""
import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from formatting import (  # noqa: E402
    esc,
    format_change_notification,
    format_schedule_message,
    format_status_message,
)
from parser import parse_voe_api_response  # noqa: E402
from tests.helpers import load_fixture_payload  # noqa: E402


class FormattingTest(unittest.TestCase):
    def setUp(self):
        self.sched = parse_voe_api_response(load_fixture_payload())
        self.now = datetime(2026, 11, 20, 15, 43)

    def test_site_labels_are_escaped(self):
        sched = dict(self.sched)
        sched["queue"] = "<script>"
        msg = format_schedule_message(sched, {"queue": "<b>x"}, now=self.now)
        self.assertNotIn("<script>", msg)
        self.assertIn("&lt;script&gt;", msg)

    def test_card_contains_key_facts(self):
        msg = format_schedule_message(self.sched, now=self.now)
        self.assertIn("6 год.", msg)
        self.assertIn("4 ще попереду", msg)
        self.assertIn("16:00 – 20:00", msg)
        self.assertIn("Наступне", msg)
        self.assertIn("Оновлено", msg)

    def test_stale_schedule_is_marked(self):
        msg = format_schedule_message(self.sched, now=datetime(2026, 11, 21, 9, 0))
        self.assertIn("не за сьогодні", msg)

    def test_old_cache_is_marked(self):
        # Pin updated_at: the fixture is parsed at "real now", which would make
        # this test depend on the wall clock once the date rolls over.
        sched = dict(self.sched)
        sched["updated_at"] = "2026-11-20T12:00:00"
        msg = format_schedule_message(sched, now=datetime(2026, 11, 20, 23, 0))
        self.assertIn("застарілі", msg)

    def test_cache_note(self):
        msg = format_schedule_message(self.sched, now=self.now, from_cache=True)
        self.assertIn("з кешу", msg)

    def test_status_line(self):
        self.assertIn("Застосовано", format_status_message(self.sched, datetime(2026, 11, 20, 17, 0)))

    def test_notification(self):
        # At 17:00 the applied 16:00–20:00 outage is active, so it differs
        # from the stored "power_on" state and must be reported as a change.
        msg = format_change_notification(
            self.sched, {"queue": "2.1"}, previous_status="power_on",
            now=datetime(2026, 11, 20, 17, 0),
        )
        self.assertIn("Зміна стану", msg)
        self.assertIn("2.1", msg)
        self.assertIn("/schedule", msg)

    def test_notification_without_state_change(self):
        msg = format_change_notification(
            self.sched, {"queue": "2.1"}, previous_status="outage_applied",
            now=datetime(2026, 11, 20, 17, 0),
        )
        self.assertIn("Оновився графік", msg)
        self.assertNotIn("Зміна стану", msg)

    def test_esc(self):
        self.assertEqual(esc("a & b <c>"), "a &amp; b &lt;c&gt;")


if __name__ == "__main__":
    unittest.main()
