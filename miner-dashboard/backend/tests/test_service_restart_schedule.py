# -*- coding: utf-8 -*-
"""Zeitplan merkt das offene Intervall und stellt keinen Timer."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from control_service_restart_schedule import (
    INTERVAL_UNRESOLVED,
    load_schedule,
    record_periodic_restart,
)


class ServiceRestartScheduleTests(unittest.TestCase):
    def test_interval_stays_unresolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "control_service_restart_schedule.json"
            saved = record_periodic_restart(path)
            raw = json.loads(path.read_text(encoding="utf-8"))
            loaded = load_schedule(path)

        self.assertEqual(saved["interval"], INTERVAL_UNRESOLVED)
        self.assertEqual(raw["interval"], "alle drei, oder jedes Monat")
        self.assertFalse(raw["interval_resolved"])
        self.assertFalse(raw["armed"])
        self.assertTrue(raw["enabled"])
        self.assertIsNone(raw.get("months"))
        self.assertEqual(loaded["interval"], INTERVAL_UNRESOLVED)
