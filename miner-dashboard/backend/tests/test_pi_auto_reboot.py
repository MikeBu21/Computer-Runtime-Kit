# -*- coding: utf-8 -*-
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pi_auto_reboot as auto


class PiAutoRebootTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "pi_auto_reboot.json"
        auto._last_fire_monotonic = 0.0
        self.settings_patch = mock.patch.object(auto, "SETTINGS_FILE", self.path)
        self.settings_patch.start()

    def tearDown(self):
        self.settings_patch.stop()
        self.tmp.cleanup()

    def test_default_is_off_and_monthly(self):
        data = auto.load_settings()
        self.assertFalse(data["enabled"])
        self.assertEqual(data["interval_days"], 30)

    def test_enable_sets_armed_and_next_due(self):
        saved = auto.save_settings({"enabled": True, "interval_days": 30})
        self.assertTrue(saved["enabled"])
        self.assertIsNotNone(saved["armed_at"])
        status = auto.status()
        due = datetime.fromisoformat(status["next_due_at"])
        armed = datetime.fromisoformat(saved["armed_at"])
        self.assertAlmostEqual((due - armed).total_seconds(), 30 * 86400, delta=2)
        self.assertEqual(status["interval_label"], "einmal pro Monat")

    def test_due_after_interval(self):
        past = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat(timespec="seconds")
        auto.save_settings({"enabled": True, "interval_days": 30, "last_reboot_at": past})
        self.assertTrue(auto.is_due())

    def test_not_due_when_disabled(self):
        past = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
        auto.save_settings({"enabled": False, "interval_days": 7, "last_reboot_at": past})
        self.assertFalse(auto.is_due())

    def test_maybe_fire_calls_schedule_once(self):
        past = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
        auto.save_settings({"enabled": True, "interval_days": 30, "last_reboot_at": past})
        calls = []

        def schedule():
            calls.append(1)
            return None

        result = auto.maybe_fire_reboot(schedule)
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [1])
        # Nach dem Merken des Neustarts ist nichts mehr fällig; Cooldown zusätzlich.
        result2 = auto.maybe_fire_reboot(schedule)
        self.assertIsNone(result2)
        self.assertEqual(calls, [1])

    def test_interval_clamped(self):
        saved = auto.save_settings({"interval_days": 999})
        self.assertEqual(saved["interval_days"], 365)
        saved = auto.save_settings({"interval_days": 0})
        self.assertEqual(saved["interval_days"], 1)


if __name__ == "__main__":
    unittest.main()
