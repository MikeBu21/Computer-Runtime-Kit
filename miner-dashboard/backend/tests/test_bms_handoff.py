# -*- coding: utf-8 -*-
"""Schreibsperre, Snapshot-Alter und Rückfall auf Home Assistant."""
from __future__ import annotations

import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import bms_handoff


class HandoffRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = bms_handoff.STATE_PATH.read_text(encoding="utf-8") if bms_handoff.STATE_PATH.is_file() else None
        bms_handoff.testing_allow_register_writes(False)
        with bms_handoff._lock:
            bms_handoff._state.update(
                {
                    "manual_cutoff_confirmed": True,
                    "ha_register_writes_enabled": False,
                    "legacy_register_writes_enabled": False,
                    "direct_register_writes_enabled": False,
                    "preferred_measurement_source": "home_assistant",
                    "agree_streak": 0,
                    "michael_removal_go_ahead": False,
                }
            )
            bms_handoff._last_direct = {}
            bms_handoff._persist()

    def tearDown(self) -> None:
        bms_handoff.testing_allow_register_writes(False)
        if self._saved is None:
            return
        bms_handoff.STATE_PATH.write_text(self._saved, encoding="utf-8")
        bms_handoff._load_disk()

    def test_nobody_writes_until_the_single_direct_path_is_enabled(self) -> None:
        self.assertFalse(bms_handoff.register_writes_allowed())
        with bms_handoff._lock:
            bms_handoff._state["direct_register_writes_enabled"] = True
            bms_handoff._state["ha_register_writes_enabled"] = True
            bms_handoff._persist()
        self.assertFalse(bms_handoff.register_writes_allowed())
        with bms_handoff._lock:
            bms_handoff._state["ha_register_writes_enabled"] = False
            bms_handoff._state["legacy_register_writes_enabled"] = False
            bms_handoff._persist()
        self.assertTrue(bms_handoff.register_writes_allowed())

    def test_bms_hold_opens_direct_when_exclusive_path_is_clear(self) -> None:
        """direct aus, HA/Legacy aus, Cutoff an → Linearzukauf öffnet den BMS-Weg."""
        self.assertFalse(bms_handoff.register_writes_allowed())
        settings = {
            "linear_zukauf": True,
            "planning_hold": True,
            "real_mode": True,
            "target_grid_kw": 0.75,
        }
        self.assertTrue(bms_handoff.ensure_direct_writes_for_bms(settings))
        self.assertTrue(bms_handoff.register_writes_allowed())
        self.assertTrue(bms_handoff.state()["direct_register_writes_enabled"])

    def test_dual_write_stays_forbidden_when_ha_writes_are_on(self) -> None:
        with bms_handoff._lock:
            bms_handoff._state["ha_register_writes_enabled"] = True
            bms_handoff._state["direct_register_writes_enabled"] = False
            bms_handoff._persist()
        settings = {"linear_zukauf": True, "real_mode": True, "planning_hold": True}
        self.assertFalse(bms_handoff.ensure_direct_writes_for_bms(settings))
        self.assertFalse(bms_handoff.register_writes_allowed())
        self.assertFalse(bms_handoff.state()["direct_register_writes_enabled"])

    def test_removal_stays_closed_and_home_assistant_is_not_stopped(self) -> None:
        self.assertFalse(bms_handoff.removal_permitted())
        self.assertTrue(bms_handoff.ha_must_stay_running())
        steps = " ".join(bms_handoff.rollback_steps())
        self.assertIn("home_assistant", steps)
        self.assertIn("Bridge", steps)

    def test_missing_snapshot_is_stale(self) -> None:
        with mock.patch.object(bms_handoff, "SNAPSHOT_PATH", Path("/tmp/does-not-exist-ha-snapshot.json")):
            self.assertTrue(bms_handoff.snapshot_is_stale())

    def test_old_snapshot_stamp_is_stale_even_if_the_file_was_just_touched(self) -> None:
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=90)).isoformat()
        path = Path("/tmp/bms-handoff-snapshot.json")
        path.write_text(json.dumps({"updated_at": stamp}), encoding="utf-8")
        try:
            with mock.patch.object(bms_handoff, "SNAPSHOT_PATH", path):
                self.assertTrue(bms_handoff.snapshot_is_stale())
        finally:
            path.unlink(missing_ok=True)

    def test_agreement_switches_measurement_source_and_a_miss_falls_back(self) -> None:
        direct = {"soc_percent": 48, "battery_kw": -0.2, "grid_kw": 1.1, "pv_kw": 0.4, "sampled_at": time.time()}
        ha = {"soc_percent": 48.2, "battery_kw": -0.1, "grid_kw": 1.2, "pv_kw": 0.5}
        for _ in range(bms_handoff.AGREE_NEEDED - 1):
            state = bms_handoff.record_shadow(dict(direct), dict(ha))
            self.assertEqual(state["preferred_measurement_source"], "home_assistant")
        state = bms_handoff.record_shadow(dict(direct), dict(ha))
        self.assertEqual(state["preferred_measurement_source"], "direct")
        self.assertTrue(bms_handoff.prefer_direct_measurements())
        missed = dict(direct)
        missed["grid_kw"] = 4.0
        state = bms_handoff.record_shadow(missed, dict(ha))
        self.assertEqual(state["preferred_measurement_source"], "home_assistant")
        self.assertEqual(state["agree_streak"], 0)
        self.assertFalse(bms_handoff.prefer_direct_measurements())

    def test_register_write_raises_while_the_gate_is_closed(self) -> None:
        import bms_seite

        with self.assertRaises(OSError):
            bms_seite.write_solarman_register("127.0.0.1", 8899, 1, 1, 0x00BF, 1)

    def test_empty_home_assistant_uses_the_direct_read_immediately(self) -> None:
        direct = {
            "soc_percent": 47,
            "battery_kw": -2.2,
            "grid_kw": 0.02,
            "pv_kw": 0.0,
            "sampled_at": time.time(),
        }
        empty = {"soc_percent": None, "battery_kw": None, "grid_kw": None, "pv_kw": None}
        state = bms_handoff.record_shadow(direct, empty)
        self.assertEqual(state["preferred_measurement_source"], "direct")
        self.assertTrue(bms_handoff.prefer_direct_measurements())
        self.assertFalse(bms_handoff.register_writes_allowed())

    def test_logger_failure_falls_back_without_enabling_writes(self) -> None:
        state = bms_handoff.record_shadow(None, "keine Antwort")
        self.assertEqual(state["preferred_measurement_source"], "home_assistant")
        self.assertFalse(bms_handoff.register_writes_allowed())


if __name__ == "__main__":
    unittest.main()
