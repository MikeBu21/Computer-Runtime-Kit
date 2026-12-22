# -*- coding: utf-8 -*-
"""Lerndaten dürfen bei Config-Änderung nicht verloren gehen."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from control_algorithm.calibration import maybe_reset_on_config_change
from control_algorithm.config import config_fingerprint
from control_algorithm.learning_persistence import (
    load_learning_store,
    merge_learning_into_state,
    save_learning_store,
)
from control_algorithm.steering_learning import (
    ensure_steering_learning,
    reset_steering_learning,
)


class TestLearningNeverWiped(unittest.TestCase):
    def test_config_change_preserves_steering_learning(self):
        config_a = {
            "has_pv": True,
            "pv_kwp": 16,
            "perfect_weather_sun_hours": 6,
            "city": "Beispiel",
            "has_storage": True,
            "storage_kwh": 40,
        }
        config_b = dict(config_a)
        config_b["storage_kwh"] = 45  # Fingerprint ändert sich
        state = {
            "config_fingerprint": config_fingerprint(config_a),
            "performance_ratio": 0.92,
            "yield_history": [{"date": "2026-09-01", "actual": 50}],
            "days_since_reset": 12,
            "accuracy_score": 70.0,
            "steering_learning": {
                "params": {"soc_preempt_margin": 7.5, "score": 60.0},
                "history": [{"date": "2026-09-20", "miss_export_kwh": 3.0}],
                "today": {"date": "2026-09-23"},
                "last_run": "2026-09-22T23:00:00",
            },
            "slot_factors": {"morning": 1.2, "midday": 1.0, "afternoon": 0.9, "evening": 0.8},
        }
        state, _ = maybe_reset_on_config_change(state, config_b)
        self.assertEqual(state["config_fingerprint"], config_fingerprint(config_b))
        self.assertEqual(state["performance_ratio"], 0.92)
        self.assertEqual(len(state["yield_history"]), 1)
        self.assertEqual(state["days_since_reset"], 12)
        self.assertEqual(state["steering_learning"]["params"]["soc_preempt_margin"], 7.5)
        self.assertEqual(len(state["steering_learning"]["history"]), 1)
        self.assertTrue(state.get("learning_preserved_on_config_change"))

    def test_reset_without_force_is_noop(self):
        state: dict = {}
        ensure_steering_learning(state)
        state["steering_learning"]["params"]["soc_preempt_margin"] = 8.0
        state["steering_learning"]["history"] = [{"date": "2026-09-01"}]
        reset_steering_learning(state)  # ohne force
        self.assertEqual(state["steering_learning"]["params"]["soc_preempt_margin"], 8.0)
        self.assertEqual(len(state["steering_learning"]["history"]), 1)

    def test_sidecar_restores_empty_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "learning_store.json"
            rich = {
                "steering_learning": {
                    "params": {"soc_preempt_margin": 6.0},
                    "history": [{"date": "2026-09-10"}, {"date": "2026-09-11"}],
                    "last_run": "2026-09-11T23:00:00",
                },
                "yield_history": [{"date": "2026-09-10", "actual": 40}],
                "days_since_reset": 5,
            }
            # save via helper needs state shape
            save_learning_store(rich, path)
            wiped = {
                "steering_learning": {
                    "params": {"soc_preempt_margin": 6.0},
                    "history": [],
                    "last_run": None,
                },
                "yield_history": [],
                "days_since_reset": 0,
            }
            restored = merge_learning_into_state(wiped, path)
            self.assertEqual(len(restored["steering_learning"]["history"]), 2)
            self.assertEqual(restored["steering_learning"]["last_run"], "2026-09-11T23:00:00")
            self.assertEqual(len(restored["yield_history"]), 1)
            self.assertEqual(restored["days_since_reset"], 5)
            store = load_learning_store(path)
            self.assertIn("steering_learning", store)

    def test_empty_state_file_loads_last_learning_not_defaults(self):
        from datetime import date
        from unittest.mock import patch

        import control_algorithm.config as cfg

        learned_hours = {
            "h08": 0.80,
            "h09": 0.89,
            "h10": 0.99,
            "h11": 0.92,
            "h12": 1.06,
        }
        history = [
            {
                "date": "2026-12-19",
                "predicted": 9.67,
                "actual": 7.85,
                "performance_ratio": 0.864,
                "hour_slot_factors": learned_hours,
                "excluded": False,
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "control_algorithm_state.json"
            store_path = Path(tmp) / "learning_store.json"
            state_path.write_text("", encoding="utf-8")
            save_learning_store(
                {
                    "performance_ratio": 1.0,
                    "yield_factor": 1.0,
                    "hour_slot_factors": {f"h{h:02d}": 1.0 for h in range(5, 23)},
                    "yield_history": history,
                    "days_since_reset": 47,
                },
                store_path,
            )
            with patch.object(cfg, "STATE_PATH", state_path):
                with patch(
                    "control_algorithm.learning_persistence.LEARNING_STORE_PATH",
                    store_path,
                ):
                    loaded = cfg.load_state()
            self.assertEqual(loaded["performance_ratio"], 0.864)
            self.assertEqual(loaded["hour_slot_factors"]["h08"], 0.80)
            self.assertNotEqual(loaded["performance_ratio"], 1.0)
            self.assertEqual(date.today().isoformat()[:4], "2026")


class TestCalibrationKeepsLearnedValues(unittest.TestCase):
    def test_outlier_keeps_old_learning_values(self):
        from datetime import date

        from control_algorithm.calibration import run_evening_calibration
        from control_algorithm.slot_profiles import hour_slot_ids

        hours = {hid: 0.86 for hid in hour_slot_ids()}
        state = {
            "morning_pv_forecast_kwh": 12.0,
            "morning_forecast_slots": {},
            "morning_forecast_hours": {hid: 0.7 for hid in hour_slot_ids()},
            "morning_forecast_date": date.today().isoformat(),
            "performance_ratio": 0.864,
            "hour_slot_factors": dict(hours),
            "days_since_reset": 47,
            "yield_history": [],
        }
        import control_algorithm.calibration as cal

        orig = (
            cal.get_actual_pv_kwh_today,
            cal.get_actual_pv_kwh_by_slots_today,
            cal.get_actual_pv_kwh_by_hours_today,
        )
        try:
            cal.get_actual_pv_kwh_today = lambda _b: 5.92
            cal.get_actual_pv_kwh_by_slots_today = lambda _b: {}
            cal.get_actual_pv_kwh_by_hours_today = lambda _b: {
                hid: 0.33 for hid in hour_slot_ids()
            }
            out = run_evening_calibration(state, {"pv_kwp": 16, "has_pv": True}, "/tmp")
            self.assertEqual(out["performance_ratio"], 0.864)
            self.assertEqual(out["hour_slot_factors"]["h08"], 0.86)
            self.assertEqual(out["last_calibration_note"], "skipped_outlier")
        finally:
            (
                cal.get_actual_pv_kwh_today,
                cal.get_actual_pv_kwh_by_slots_today,
                cal.get_actual_pv_kwh_by_hours_today,
            ) = orig

    def test_normal_evening_updates_learning_values(self):
        from datetime import date

        from control_algorithm.calibration import run_evening_calibration
        from control_algorithm.slot_profiles import hour_slot_ids

        state = {
            "morning_pv_forecast_kwh": 10.0,
            "morning_forecast_slots": {},
            "morning_forecast_hours": {"h08": 2.0, "h12": 4.0},
            "morning_forecast_date": date.today().isoformat(),
            "performance_ratio": 0.864,
            "hour_slot_factors": {hid: 1.0 for hid in hour_slot_ids()},
            "days_since_reset": 47,
            "yield_history": [],
        }
        import control_algorithm.calibration as cal

        orig = (
            cal.get_actual_pv_kwh_today,
            cal.get_actual_pv_kwh_by_slots_today,
            cal.get_actual_pv_kwh_by_hours_today,
        )
        try:
            cal.get_actual_pv_kwh_today = lambda _b: 8.0
            cal.get_actual_pv_kwh_by_slots_today = lambda _b: {}
            cal.get_actual_pv_kwh_by_hours_today = lambda _b: {"h08": 1.6, "h12": 3.2}
            out = run_evening_calibration(state, {"pv_kwp": 16, "has_pv": True}, "/tmp")
            self.assertNotEqual(out["performance_ratio"], 0.864)
            self.assertLess(out["performance_ratio"], 0.864)
            self.assertLess(out["hour_slot_factors"]["h08"], 1.0)
            self.assertNotEqual(out["performance_ratio"], 1.0)
        finally:
            (
                cal.get_actual_pv_kwh_today,
                cal.get_actual_pv_kwh_by_slots_today,
                cal.get_actual_pv_kwh_by_hours_today,
            ) = orig

    def _learnable_state(self):
        from datetime import date

        from control_algorithm.slot_profiles import hour_slot_ids

        return {
            "morning_pv_forecast_kwh": 10.0,
            "morning_forecast_slots": {},
            "morning_forecast_hours": {"h08": 2.0, "h12": 4.0},
            "morning_forecast_date": date.today().isoformat(),
            "performance_ratio": 0.864,
            "hour_slot_factors": {hid: 0.91 for hid in hour_slot_ids()},
            "days_since_reset": 47,
            "yield_history": [],
        }

    def test_snow_blocks_learning_and_keeps_old_values(self):
        from control_algorithm.calibration import run_evening_calibration

        state = self._learnable_state()
        state["snow_on_roof"] = True
        import control_algorithm.calibration as cal

        orig = (
            cal.get_actual_pv_kwh_today,
            cal.get_actual_pv_kwh_by_slots_today,
            cal.get_actual_pv_kwh_by_hours_today,
        )
        try:
            # Ohne Schneeflag wäre das ein normaler Lerntag.
            cal.get_actual_pv_kwh_today = lambda _b: 9.6
            cal.get_actual_pv_kwh_by_slots_today = lambda _b: {}
            cal.get_actual_pv_kwh_by_hours_today = lambda _b: {"h08": 1.9, "h12": 3.8}
            out = run_evening_calibration(
                state, {"pv_kwp": 16, "has_pv": True, "enabled": True}, "/tmp"
            )
            self.assertEqual(out["performance_ratio"], 0.864)
            self.assertEqual(out["hour_slot_factors"]["h08"], 0.91)
            self.assertEqual(out["last_calibration_note"], "skipped_snow")
        finally:
            (
                cal.get_actual_pv_kwh_today,
                cal.get_actual_pv_kwh_by_slots_today,
                cal.get_actual_pv_kwh_by_hours_today,
            ) = orig

    def test_derived_snow_near_zero_with_high_forecast_blocks_learning(self):
        from control_algorithm.calibration import run_evening_calibration

        state = self._learnable_state()
        state["morning_pv_forecast_kwh"] = 40.0
        import control_algorithm.calibration as cal

        orig = (
            cal.get_actual_pv_kwh_today,
            cal.get_actual_pv_kwh_by_slots_today,
            cal.get_actual_pv_kwh_by_hours_today,
        )
        try:
            cal.get_actual_pv_kwh_today = lambda _b: 3.2
            cal.get_actual_pv_kwh_by_slots_today = lambda _b: {}
            cal.get_actual_pv_kwh_by_hours_today = lambda _b: {"h08": 0.4, "h12": 0.8}
            out = run_evening_calibration(
                state, {"pv_kwp": 16, "has_pv": True, "enabled": True}, "/tmp"
            )
            self.assertEqual(out["performance_ratio"], 0.864)
            self.assertEqual(out["hour_slot_factors"]["h12"], 0.91)
            self.assertEqual(out["last_calibration_note"], "skipped_snow")
        finally:
            (
                cal.get_actual_pv_kwh_today,
                cal.get_actual_pv_kwh_by_slots_today,
                cal.get_actual_pv_kwh_by_hours_today,
            ) = orig

    def test_plant_off_blocks_learning_and_keeps_old_values(self):
        from control_algorithm.calibration import run_evening_calibration

        state = self._learnable_state()
        import control_algorithm.calibration as cal

        orig = (
            cal.get_actual_pv_kwh_today,
            cal.get_actual_pv_kwh_by_slots_today,
            cal.get_actual_pv_kwh_by_hours_today,
        )
        try:
            cal.get_actual_pv_kwh_today = lambda _b: 9.6
            cal.get_actual_pv_kwh_by_slots_today = lambda _b: {}
            cal.get_actual_pv_kwh_by_hours_today = lambda _b: {"h08": 1.9, "h12": 3.8}
            out = run_evening_calibration(
                state, {"pv_kwp": 16, "has_pv": True, "enabled": False}, "/tmp"
            )
            self.assertEqual(out["performance_ratio"], 0.864)
            self.assertEqual(out["hour_slot_factors"]["h08"], 0.91)
            self.assertEqual(out["last_calibration_note"], "skipped_plant_off")

            inverter_state = self._learnable_state()
            inverter_state["inverter_online"] = False
            out_inv = run_evening_calibration(
                inverter_state, {"pv_kwp": 16, "has_pv": True, "enabled": True}, "/tmp"
            )
            self.assertEqual(out_inv["performance_ratio"], 0.864)
            self.assertEqual(out_inv["last_calibration_note"], "skipped_plant_off")
        finally:
            (
                cal.get_actual_pv_kwh_today,
                cal.get_actual_pv_kwh_by_slots_today,
                cal.get_actual_pv_kwh_by_hours_today,
            ) = orig


class TestLearningResetIntroAndPlantBind(unittest.TestCase):
    def test_manual_learning_reset_sets_factors_to_one(self):
        from control_algorithm.steuerungsreset import MODE_LERNEN, apply_manual_reset

        state = {
            "performance_ratio": 0.864,
            "yield_factor": 0.864,
            "hour_slot_factors": {"h08": 0.80, "h12": 1.06},
            "days_since_reset": 47,
            "yield_history": [{"date": "2026-12-19", "performance_ratio": 0.864}],
        }
        config = {"city": "Beispiel", "lat": 46.75667, "lon": 14.03056, "pv_kwp": 16.0}
        with patch("control_algorithm.config.load_config", return_value=config):
            result = apply_manual_reset("/tmp", MODE_LERNEN, state)
        self.assertEqual(state["performance_ratio"], 1.0)
        self.assertEqual(state["hour_slot_factors"]["h08"], 1.0)
        self.assertEqual(state["days_since_reset"], 0)
        self.assertTrue(state.get("learning_reset_at"))
        self.assertEqual(state["yield_history"], [])
        self.assertIn("14 Tage", result["message"])

    def test_intro_phase_learns_even_with_full_deviation(self):
        from datetime import date, datetime

        from control_algorithm.calibration import run_evening_calibration
        from control_algorithm.slot_profiles import hour_slot_ids

        state = {
            "morning_pv_forecast_kwh": 20.0,
            "morning_forecast_slots": {},
            "morning_forecast_hours": {"h08": 4.0, "h12": 8.0},
            "morning_forecast_date": date.today().isoformat(),
            "performance_ratio": 1.0,
            "hour_slot_factors": {hid: 1.0 for hid in hour_slot_ids()},
            "days_since_reset": 3,
            "learning_reset_at": datetime.now().isoformat(timespec="seconds"),
            "yield_history": [],
            "snow_on_roof": True,
        }
        import control_algorithm.calibration as cal

        orig = (
            cal.get_actual_pv_kwh_today,
            cal.get_actual_pv_kwh_by_slots_today,
            cal.get_actual_pv_kwh_by_hours_today,
        )
        try:
            cal.get_actual_pv_kwh_today = lambda _b: 0.0
            cal.get_actual_pv_kwh_by_slots_today = lambda _b: {}
            cal.get_actual_pv_kwh_by_hours_today = lambda _b: {"h08": 0.0, "h12": 0.0}
            out = run_evening_calibration(
                state,
                {
                    "city": "Beispiel",
                    "lat": 46.75667,
                    "lon": 14.03056,
                    "pv_kwp": 16.0,
                    "has_pv": True,
                    "enabled": False,
                },
                "/tmp",
            )
            self.assertNotEqual(out["last_calibration_note"], "skipped_snow")
            self.assertNotEqual(out["last_calibration_note"], "skipped_plant_off")
            self.assertNotEqual(out["last_calibration_note"], "skipped_low_values")
            self.assertNotEqual(out["last_calibration_note"], "skipped_outlier")
            self.assertLess(out["performance_ratio"], 1.0)
            self.assertEqual(out["days_since_reset"], 4)
        finally:
            (
                cal.get_actual_pv_kwh_today,
                cal.get_actual_pv_kwh_by_slots_today,
                cal.get_actual_pv_kwh_by_hours_today,
            ) = orig

    def test_learning_values_do_not_transfer_to_another_plant(self):
        from control_algorithm.calibration import bind_learning_to_plant
        from control_algorithm.config import plant_learning_fingerprint

        home = {"city": "Beispiel", "lat": 46.75667, "lon": 14.03056, "pv_kwp": 16.0}
        other = {"city": "Anderswo", "lat": 48.2, "lon": 16.3, "pv_kwp": 10000.0}
        state = {
            "performance_ratio": 0.864,
            "yield_factor": 0.864,
            "hour_slot_factors": {"h08": 0.80},
            "days_since_reset": 47,
            "learning_plant_fingerprint": plant_learning_fingerprint(home),
            "yield_history": [{"date": "2026-12-19", "performance_ratio": 0.864}],
        }
        same = bind_learning_to_plant(dict(state), home)
        self.assertEqual(same["performance_ratio"], 0.864)
        moved = bind_learning_to_plant(dict(state), other)
        self.assertEqual(moved["performance_ratio"], 1.0)
        self.assertEqual(moved["hour_slot_factors"]["h08"], 1.0)
        self.assertEqual(moved["learning_plant_fingerprint"], plant_learning_fingerprint(other))
        self.assertNotEqual(
            plant_learning_fingerprint(home), plant_learning_fingerprint(other)
        )


if __name__ == "__main__":
    unittest.main()
