# -*- coding: utf-8 -*-
"""Defizit-Notbremse: Anker pausiert, wenn das Planner-Budget weg ist.

Szenario 2026-12-14: S21 Hydro 192.0.2.10 (5,36 kW, Prio 10) lief bei
miner_budget_kw 0, PV ~1,9 kW, Haus ~0,7 kW, SoC ~36 %, Morgen-Floor 33 %,
Batterie nicht im Überschuss-Laden. Der Anker-Cap (5,36 kW) hat die
Pause-Schwelle auf 6,36 kW gelegt, deshalb fiel der Anker nie selbst aus.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from control_algorithm.decision_arbitrator import compute_balanced_load_cap
from control_algorithm.load_scheduler import (
    apply_device_runtime_guards,
    plan_load_actions,
)
from control_algorithm.switch_commitment import apply_switch_commitment_guards

ANCHOR = "192.0.2.10"
ANCHOR_KW = 5.36


def _anchor_plan() -> dict:
    return {
        "devices": [
            {"role": "anchor", "ip": ANCHOR, "power_kw": ANCHOR_KW},
            {"role": "flex", "ip": "192.0.2.10", "power_kw": 3.6},
        ]
    }


def _today_projection(now: datetime, budget_kw: float) -> dict:
    morning = (now + timedelta(days=1)).replace(
        hour=6, minute=0, second=0, microsecond=0
    )
    return {
        "target_soc": 33.0,
        "projected_soc": 60.0,
        "reachable": True,
        "all_checkpoints_ok": True,
        "horizon_end": (now + timedelta(hours=48)).isoformat(),
        "hours_left": 48.0,
        "miner_budget_kw": budget_kw,
        "miner_surplus_kwh": 0.0,
        "binding_constraint": "pre_storm_charge",
        "pv_yield_tomorrow_kwh": 12.0,
        "checkpoints": [
            {
                "time": "06:00",
                "soc_percent": 33.0,
                "projected_soc": 60.0,
                "reachable": True,
                "target_datetime": morning.isoformat(),
                "minutes_until": (morning - now).total_seconds() / 60.0,
            }
        ],
    }


def _today_config() -> dict:
    return {
        "enabled": True,
        "min_soc_percent": 35.0,
        "morning_soc_percent": 33.0,
        "max_soc_percent": 95.0,
        "storage_kwh": 41.0,
        "pv_kwp": 16.0,
        "risk_factor_percent": 100.0,
        "min_device_runtime_hours": 3.0,
        "min_device_off_hours": 1.0,
        "algo_runtime_locks_enabled": True,
        # Überhang 5,36 kW liegt unter dieser Schwelle — die Notbremse muss
        # das An-Commitment selbst öffnen, nicht der normale Budget-Override.
        "budget_commitment_override_kw": 20.0,
        "devices": [
            {
                "ip": ANCHOR,
                "enabled": True,
                "power_kw": ANCHOR_KW,
                "priority": 10,
            },
            {
                "ip": "192.0.2.10",
                "enabled": True,
                "power_kw": 3.6,
                "priority": 3,
            },
        ],
    }


def _today_live(now: datetime, *, battery_power_kw: float) -> dict:
    return {
        "soc_percent": 36.0,
        "pv_kw": 1.9,
        "house_kw": 0.7,
        "wohnhaus_kw": 0.7,
        "verbrauch_kw": 0.7,
        "battery_power_kw": battery_power_kw,
        "grid_kw": 4.0,
        "miner_status": {
            ANCHOR: "running",
            "192.0.2.10": "paused",
        },
    }


def _today_state(now: datetime, budget_kw: float) -> dict:
    projection = _today_projection(now, budget_kw)
    return {
        "horizon_projection": projection,
        "balance_projection": projection,
        "pv_yield_tomorrow_kwh": 12.0,
        "pv_yield_today_kwh": 4.0,
        "device_runtime": {
            ANCHOR: {
                "last_action": "resume",
                "resumed_at": (now - timedelta(minutes=40)).isoformat(),
                "committed_on_until": (now + timedelta(hours=2)).isoformat(),
            }
        },
    }


def _run_plan(budget_kw: float, battery_power_kw: float):
    now = datetime(2026, 12, 14, 11, 21, 0)
    config = _today_config()
    live = _today_live(now, battery_power_kw=battery_power_kw)
    state = _today_state(now, budget_kw)
    with patch(
        "control_algorithm.load_scheduler.miner_surplus_kwh", return_value=0.0
    ), patch("control_algorithm.load_scheduler.datetime") as mock_dt:
        mock_dt.now.return_value = now
        mock_dt.fromisoformat = datetime.fromisoformat
        actions, msgs = plan_load_actions(
            config, live, state, "/tmp", 12.0, 12.0, 1.0
        )
        guarded = apply_device_runtime_guards(actions, state, config, live=live)
    kept, commit_msgs = apply_switch_commitment_guards(
        guarded, state, config, live=live, now=now
    )
    return actions, msgs, kept, commit_msgs, state


class TestDeficitBrakeCap(unittest.TestCase):
    def test_pre_storm_and_morning_floor_drop_anchor_cap(self):
        common = dict(
            budget_kw=0.0,
            preferred_kw=0.0,
            priority_plan=_anchor_plan(),
            export_absorb_floor=0.0,
            reserve_priority=True,
            live_export_kw=0.0,
            learn_thr=0.2,
            pv_kw=1.9,
            house_kw=0.7,
            battery_power_kw=0.0,
            soc=36.0,
            morning_soc_percent=33.0,
        )
        for binding, sus in (
            ("pre_storm_charge", None),
            ("survival_mode", None),
            ("morning_floor", 5.36),
        ):
            cap, floor, mode = compute_balanced_load_cap(
                sustainable_cap=sus,
                binding=binding,
                **common,
            )
            self.assertEqual(floor, 0.0, binding)
            self.assertAlmostEqual(cap, 0.0, places=3, msg=binding)
            self.assertEqual(mode, "Defizit-Notbremse", binding)

    def test_positive_budget_or_charge_keeps_anchor_cap(self):
        base = dict(
            preferred_kw=0.0,
            priority_plan=_anchor_plan(),
            export_absorb_floor=0.0,
            reserve_priority=True,
            live_export_kw=0.0,
            learn_thr=0.2,
            pv_kw=1.9,
            house_kw=0.7,
            soc=36.0,
            morning_soc_percent=33.0,
            binding="pre_storm_charge",
        )
        cap, _, mode = compute_balanced_load_cap(
            budget_kw=6.0, battery_power_kw=0.0, **base
        )
        self.assertAlmostEqual(cap, ANCHOR_KW, places=2)
        self.assertEqual(mode, "Schlechtwetter-Vorladung")

        cap, _, mode = compute_balanced_load_cap(
            budget_kw=0.0, battery_power_kw=2.0, **base
        )
        self.assertAlmostEqual(cap, ANCHOR_KW, places=2)
        self.assertEqual(mode, "Schlechtwetter-Vorladung")

        cap, _, mode = compute_balanced_load_cap(
            budget_kw=0.0,
            battery_power_kw=0.0,
            binding="morning_floor",
            preferred_kw=0.0,
            priority_plan=_anchor_plan(),
            export_absorb_floor=0.0,
            reserve_priority=True,
            live_export_kw=0.0,
            learn_thr=0.2,
            soc=50.0,
            morning_soc_percent=33.0,
        )
        self.assertAlmostEqual(cap, ANCHOR_KW, places=2)
        self.assertEqual(mode, "Morgen-Floor")


class TestDeficitBrakePausesAnchor(unittest.TestCase):
    def test_today_numbers_pause_s21_despite_min_runtime_and_commitment(self):
        actions, msgs, kept, commit_msgs, state = _run_plan(0.0, 0.0)
        self.assertEqual(state.get("balanced_cap_mode"), "Defizit-Notbremse", msgs)
        self.assertAlmostEqual(float(state.get("balanced_load_cap_kw")), 0.0, places=2)
        self.assertAlmostEqual(float(state.get("tick_miner_budget_kw")), 0.0, places=2)
        self.assertLess(float(state.get("tick_miner_budget_kw")) + 1.0, ANCHOR_KW)
        pauses = [
            a
            for a in actions
            if a.get("action") == "pause" and a.get("ip") == ANCHOR
        ]
        self.assertTrue(
            pauses,
            f"erwartet Pause {ANCHOR}, got {actions}\n{msgs}",
        )
        self.assertTrue(pauses[0].get("deficit_brake"))
        kept_pauses = [
            a for a in kept if a.get("action") == "pause" and a.get("ip") == ANCHOR
        ]
        self.assertTrue(
            kept_pauses,
            f"Mindestlaufzeit/An-Commitment hat die Notbremse geschluckt: "
            f"{kept}\n{commit_msgs}\n{msgs}",
        )

    def test_positive_budget_does_not_pause_anchor(self):
        actions, msgs, kept, _, state = _run_plan(6.0, 0.0)
        self.assertNotEqual(state.get("balanced_cap_mode"), "Defizit-Notbremse", msgs)
        self.assertAlmostEqual(
            float(state.get("balanced_load_cap_kw")), ANCHOR_KW, places=2, msg=msgs
        )
        paused = [
            a.get("ip")
            for a in list(actions) + list(kept)
            if a.get("action") == "pause"
        ]
        self.assertNotIn(ANCHOR, paused, f"{actions}\n{msgs}")

    def test_hard_charge_does_not_pause_anchor(self):
        actions, msgs, kept, _, state = _run_plan(0.0, 2.0)
        self.assertNotEqual(state.get("balanced_cap_mode"), "Defizit-Notbremse", msgs)
        self.assertAlmostEqual(
            float(state.get("balanced_load_cap_kw")), ANCHOR_KW, places=2, msg=msgs
        )
        paused = [
            a.get("ip")
            for a in list(actions) + list(kept)
            if a.get("action") == "pause"
        ]
        self.assertNotIn(ANCHOR, paused, f"{actions}\n{msgs}")


if __name__ == "__main__":
    unittest.main()
