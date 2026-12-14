# -*- coding: utf-8 -*-
"""Ist-Ladung der Füllkurve kommt aus der PV-Tagesschätzung, nicht aus der Spitze."""
from __future__ import annotations

import unittest
from datetime import datetime

from control_algorithm.fill_schedule import (
    compute_fill_schedule,
    fill_schedule_resume_actions,
)

ANCHOR = "192.0.2.10"
FLEX = "192.168.1.50"
NOW = datetime(2026, 12, 14, 12, 0, 0)


def _config():
    return {
        "storage_kwh": 40.0,
        "min_soc_percent": 30.0,
        "max_soc_percent": 95.0,
        "devices": [
            {"ip": ANCHOR, "enabled": True, "power_kw": 5.36, "priority": 10},
            {"ip": FLEX, "enabled": True, "power_kw": 3.6, "priority": 2},
        ],
    }


def _state(**extra):
    state = {
        "planning_target": {"signature": "fill-test", "soc_percent": 95.0},
        "pv_forecast_by_date": {"2026-12-14": {"last_pv_hour": 16}},
    }
    state.update(extra)
    return state


def _live(**extra):
    live = {
        "soc_percent": 65.0,
        "pv_kw": 7.73,
        "house_kw": 0.7,
        "battery_power_kw": 7.73,
        "miner_status": {},
    }
    live.update(extra)
    return live


class TestFillSchedulePvEstimate(unittest.TestCase):
    def test_live_spike_without_estimate_surplus_does_not_resume(self):
        """11,8 kWh Schätzung, 7 kWh schon da: Live ~7,7 kW ist kein Überschuss."""
        # 12:00–16:00 = 4 h. Rest 4,8 kWh → 1,2 kW PV − 0,7 kW Haus = 0,5 kW.
        # Soll = (95−65)% × 40 kWh / 4 h = 3,0 kW. Überschuss 0, nicht ≥ 1 kW.
        # today_adj ist absichtlich viel höher und darf die Yield-Schätzung nicht ersetzen.
        state = _state(
            pv_yield_today_kwh=11.8,
            live_pv_kwh_actual=7.0,
            pv_forecast_detail={"today_adj_kwh": 200.0},
        )
        live = _live()
        plan = compute_fill_schedule(_config(), state, live, now=NOW)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["charge_source"], "pv_estimate")
        self.assertAlmostEqual(plan["desired_charge_kw"], 3.0, places=2)
        self.assertAlmostEqual(plan["charge_kw"], 0.5, places=2)
        self.assertLess(plan["excess_charge_kw"], 1.0)
        self.assertFalse((plan.get("flex") or {}).get("should_start_now"))
        self.assertFalse(plan.get("flex_stack"))

        actions, _, _ = fill_schedule_resume_actions(
            _config(), state, live, {}, 0.0
        )
        self.assertEqual(actions, [])

    def test_estimate_surplus_resumes_highest_priority(self):
        """Schätzung lässt Ist mindestens 1 kW über Soll – Anker darf ein."""
        # Kein pv_yield: Fallback today_adj 40 kWh, noch nichts erzeugt.
        # 40/4 − 0,7 = 9,3 kW bei Soll 3,0 kW. Live-PV klein, Batterie entlädt.
        state = _state(
            pv_forecast_detail={"today_adj_kwh": 40.0},
        )
        live = _live(pv_kw=0.2, battery_power_kw=-1.5)
        plan = compute_fill_schedule(_config(), state, live, now=NOW)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["charge_source"], "pv_estimate")
        self.assertAlmostEqual(plan["desired_charge_kw"], 3.0, places=2)
        self.assertAlmostEqual(plan["charge_kw"], 9.3, places=2)
        self.assertGreaterEqual(plan["charge_kw"], plan["desired_charge_kw"] + 1.0)
        self.assertGreaterEqual(plan["excess_charge_kw"], 1.0)

        actions, _, _ = fill_schedule_resume_actions(
            _config(), state, live, {}, 0.0
        )
        self.assertTrue(actions, "erwartet Resume aus der Schätzung")
        self.assertEqual(actions[0]["action"], "resume")
        self.assertEqual(actions[0]["ip"], ANCHOR)

    def test_missing_estimate_fails_closed(self):
        """Ohne positive Schätzung kein Surplus-Resume, Plan bleibt für die UI da."""
        state = _state()
        live = _live()
        plan = compute_fill_schedule(_config(), state, live, now=NOW)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["charge_source"], "pv_estimate")
        self.assertEqual(plan["charge_kw"], 0.0)
        self.assertLess(plan["excess_charge_kw"], 1.0)
        actions, _, _ = fill_schedule_resume_actions(
            _config(), state, live, {}, 0.0
        )
        self.assertEqual(actions, [])


if __name__ == "__main__":
    unittest.main()
