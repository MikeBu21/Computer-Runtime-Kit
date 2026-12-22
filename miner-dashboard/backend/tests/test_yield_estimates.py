# -*- coding: utf-8 -*-
"""Wetterprognose und Musterschätzung bleiben getrennte Punktwerte."""
from __future__ import annotations

import unittest
from unittest import mock

import yield_estimates
from telegram_energy import load_energy_snapshot


MIXED_STATE = {
    "weather_forecast_today_kwh": 12.18,
    "pv_yield_today_kwh": 7.08,
    "pv_effective_today_kwh": 9.4,
    "morning_pv_forecast_kwh": 11.0,
    "pv_forecast_detail": {"today_adj_kwh": 12.18},
    "pv_forecast_override": {"active": True, "effective_kwh": 9.4},
    "pv_pattern_estimate": {"estimated_kwh": 9.4, "oms_forecast_kwh": 12.18},
    "pv_yield_tomorrow_kwh": 22.34,
    "live_pv_kwh_actual": 7.08,
}


class YieldEstimateLibraryTests(unittest.TestCase):
    def test_library_status(self):
        status = yield_estimates.yield_estimates_status()
        self.assertTrue(status["ok"])
        self.assertEqual(status["keys"], ["weather_today_kwh", "pattern_kwh"])

    def test_weather_stays_pure_when_pattern_and_safety_differ(self):
        estimates = yield_estimates.load_yield_estimates(MIXED_STATE)
        self.assertEqual(estimates["weather_today_kwh"], 12.18)
        self.assertEqual(estimates["pattern_kwh"], 9.4)
        self.assertNotEqual(estimates["weather_today_kwh"], estimates["pattern_kwh"])
        self.assertNotEqual(estimates["weather_today_kwh"], MIXED_STATE["pv_yield_today_kwh"])
        self.assertNotEqual(
            estimates["weather_today_kwh"],
            MIXED_STATE["pv_forecast_override"]["effective_kwh"],
        )

    def test_missing_pattern_does_not_copy_weather(self):
        state = dict(MIXED_STATE)
        state["pv_pattern_estimate"] = {"estimated_kwh": None}
        estimates = yield_estimates.load_yield_estimates(state)
        self.assertEqual(estimates["weather_today_kwh"], 12.18)
        self.assertIsNone(estimates["pattern_kwh"])

    def test_detail_fallback_is_weather_not_override(self):
        state = dict(MIXED_STATE)
        state.pop("weather_forecast_today_kwh")
        estimates = yield_estimates.load_yield_estimates(state)
        self.assertEqual(estimates["weather_today_kwh"], 12.18)
        self.assertEqual(estimates["pattern_kwh"], 9.4)


class TelegramYieldEstimateTests(unittest.TestCase):
    def test_telegram_uses_library_weather_not_pattern(self):
        with mock.patch("control_algorithm.config.load_state", return_value=MIXED_STATE):
            with mock.patch("telegram_energy._produced_today_kwh", return_value=7.08):
                snap = load_energy_snapshot("/tmp")
        self.assertEqual(snap["weather_today_kwh"], 12.18)
        self.assertEqual(snap["expected_today_kwh"], 12.18)
        self.assertEqual(snap["pattern_today_kwh"], 9.4)
        self.assertNotEqual(snap["weather_today_kwh"], 9.4)
        self.assertNotEqual(snap["expected_today_kwh"], 7.08)

    def test_telegram_production_follows_pie_not_doubled_stats(self):
        pie_stats = {"pie_produktion": {"total": 7.08}}
        with mock.patch("control_algorithm.config.load_state", return_value=MIXED_STATE):
            with mock.patch("energy_stats_24h.get_stats_24h", return_value=pie_stats):
                snap = load_energy_snapshot("/tmp")
        self.assertEqual(snap["produced_today_kwh"], 7.08)
        self.assertNotEqual(snap["produced_today_kwh"], 14.18)

    def test_weather_training_and_telegram_share_pie_production(self):
        from control_algorithm.live_data import get_actual_pv_kwh_today
        from control_algorithm.slot_profiles import _pv_fraction

        pie_stats = {
            "pie_produktion": {"total": 7.08},
            "totals": {"produktion_kwh": 7.08},
            "generation": {"pv": 14.18, "hydro": 0.0},
        }
        with mock.patch(
            "energy_timeseries_24h.load_timeseries_state",
            return_value={"date": "2026-12-22", "samples": []},
        ):
            with mock.patch("energy_stats_24h.get_stats_24h", return_value=pie_stats):
                weather = get_actual_pv_kwh_today("/tmp")
        with mock.patch("control_algorithm.config.load_state", return_value=MIXED_STATE):
            with mock.patch("energy_stats_24h.get_stats_24h", return_value=pie_stats):
                snap = load_energy_snapshot("/tmp")
        self.assertEqual(weather, 7.08)
        self.assertEqual(snap["produced_today_kwh"], 7.08)
        self.assertEqual(_pv_fraction("/tmp"), 1.0)


if __name__ == "__main__":
    unittest.main()
