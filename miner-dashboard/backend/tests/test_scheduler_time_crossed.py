# -*- coding: utf-8 -*-
"""Zeitsteuerung: Termine auch bei längerer Schleife treffen."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from scheduler import normalize_hhmm, scheduled_action, time_crossed


class TestSchedulerTimeCrossed(unittest.TestCase):
    def test_exact_minute(self):
        now = datetime(2026, 9, 24, 8, 30, 10)
        prev = now - timedelta(seconds=30)
        self.assertTrue(time_crossed("08:30", prev, now))

    def test_missed_minute_still_fires(self):
        """Schleife dauerte >60s – exakte Minute wurde übersprungen."""
        prev = datetime(2026, 9, 24, 8, 29, 50)
        now = datetime(2026, 9, 24, 8, 31, 5)
        self.assertTrue(time_crossed("08:30", prev, now))

    def test_not_yet(self):
        prev = datetime(2026, 9, 24, 8, 28, 0)
        now = datetime(2026, 9, 24, 8, 29, 0)
        self.assertFalse(time_crossed("08:30", prev, now))

    def test_already_passed_interval(self):
        prev = datetime(2026, 9, 24, 8, 31, 0)
        now = datetime(2026, 9, 24, 8, 32, 0)
        self.assertFalse(time_crossed("08:30", prev, now))

    def test_midnight_wrap(self):
        prev = datetime(2026, 9, 23, 23, 59, 40)
        now = datetime(2026, 9, 24, 0, 1, 10)
        self.assertTrue(time_crossed("00:00", prev, now))

    def test_hour_only_counts_as_full_hour(self):
        now = datetime(2026, 11, 29, 6, 0, 20)
        prev = now - timedelta(seconds=30)
        self.assertTrue(time_crossed("6", prev, now))
        self.assertTrue(time_crossed("06:00", prev, now))
        self.assertEqual(normalize_hhmm("6"), "06:00")
        self.assertEqual(normalize_hhmm("4"), "04:00")
        self.assertEqual(normalize_hhmm("18.30"), "18:30")

    def test_pause_after_resume_is_overnight_off(self):
        """Pause 06:00, Resume 04:00: nur zwischen 4 und 6 Uhr an."""
        morning = datetime(2026, 11, 29, 7, 37)
        self.assertEqual(scheduled_action("6", "4", morning), "pause")
        self.assertEqual(scheduled_action("06:00", "04:00", datetime(2026, 11, 29, 5, 0)), "resume")
        self.assertEqual(scheduled_action("22:00", "06:00", datetime(2026, 11, 29, 23, 0)), "pause")
        self.assertEqual(scheduled_action("22:00", "06:00", datetime(2026, 11, 29, 12, 0)), "resume")


if __name__ == "__main__":
    unittest.main()
