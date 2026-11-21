"""Parser regressions: real API fixture, overlap math, time-dependent status."""
import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from parser import (  # noqa: E402
    parse_queue,
    parse_voe_api_response,
    resolve_current_status,
    schedule_hash,
    summarize_intervals,
)
from tests.helpers import load_fixture_payload  # noqa: E402

NOW = datetime(2026, 11, 20, 15, 43)


class RealFixtureTest(unittest.TestCase):
    def setUp(self):
        self.data = load_fixture_payload()
        self.sched = parse_voe_api_response(self.data, now=NOW)

    def test_queue_is_detected_from_site(self):
        self.assertTrue(self.sched["queue_detected"])
        self.assertEqual(self.sched["queue"], "2.1")
        self.assertEqual(self.sched["main_queue"], 2)

    def test_intervals_and_total(self):
        intervals = [(iv["start"], iv["end"], iv["status"]) for iv in self.sched["outage_intervals"]]
        self.assertEqual(intervals, [
            ("12:00", "14:00", "outage_finished"),
            ("16:00", "20:00", "outage_applied"),
        ])
        # Finished outages count towards "без світла сьогодні".
        self.assertEqual(self.sched["total_outage_hours"], 6)

    def test_summary_remaining_and_next(self):
        summary = summarize_intervals(self.sched, NOW)
        self.assertEqual(summary["total_hours"], 6)
        self.assertEqual(summary["remaining_hours"], 4)
        self.assertEqual(summary["next_interval"]["start"], "16:00")

    def test_status_is_recomputed_for_display_time(self):
        self.assertEqual(resolve_current_status(self.sched, datetime(2026, 11, 20, 13, 0))["code"], "outage_finished")
        self.assertEqual(resolve_current_status(self.sched, datetime(2026, 11, 20, 17, 0))["code"], "outage_applied")
        self.assertEqual(resolve_current_status(self.sched, datetime(2026, 11, 20, 21, 0))["code"], "power_on")

    def test_hash_is_stable_and_sensitive(self):
        first = schedule_hash(self.sched)
        self.assertEqual(first, schedule_hash(parse_voe_api_response(self.data, now=NOW)))
        changed = dict(self.sched)
        changed["outage_intervals"] = changed["outage_intervals"][:1]
        self.assertNotEqual(first, schedule_hash(changed))


class OverlapTest(unittest.TestCase):
    def _payload(self, segments, hour="10-11"):
        return {
            "ok": True,
            "tables": [{
                "listnum": "3.1",
                "rows": [{
                    "date": "2026-11-20",
                    "label": "Пт 20.11",
                    "class": "current_day",
                    "cells": [{"hour": hour, "segments": segments}],
                }],
                "message": {},
            }],
        }

    def test_nested_segments_do_not_double_count(self):
        data = self._payload([
            {"start": 0, "size": 100, "level": 2},
            {"start": 0, "size": 50, "level": 3},
        ])
        sched = parse_voe_api_response(data, now=datetime(2026, 11, 20, 10, 30))
        self.assertEqual(sched["total_outage_hours"], 1)
        self.assertEqual(
            [(iv["start"], iv["end"], iv["status"]) for iv in sched["outage_intervals"]],
            [("10:00", "10:30", "outage_applied"), ("10:30", "11:00", "outage_scheduled")],
        )

    def test_adjacent_same_status_is_merged(self):
        data = self._payload([
            {"start": 0, "size": 50, "level": 3},
            {"start": 50, "size": 50, "level": 3},
        ])
        sched = parse_voe_api_response(data, now=datetime(2026, 11, 20, 10, 30))
        self.assertEqual(len(sched["outage_intervals"]), 1)
        self.assertEqual(sched["outage_intervals"][0]["start"], "10:00")
        self.assertEqual(sched["outage_intervals"][0]["end"], "11:00")

    def test_unknown_queue_is_not_invented(self):
        data = self._payload([{"start": 0, "size": 100, "level": 2}])
        data["tables"][0]["listnum"] = None
        sched = parse_voe_api_response(data)
        self.assertFalse(sched["queue_detected"])
        self.assertEqual(sched["queue"], "")


class QueueParsingTest(unittest.TestCase):
    def test_parse_queue(self):
        self.assertEqual(parse_queue("Черга 3.2"), ("3.2", 3))
        self.assertEqual(parse_queue("1.1"), ("1.1", 1))
        self.assertEqual(parse_queue("без номера"), ("", 0))


if __name__ == "__main__":
    unittest.main()
