# -*- coding: utf-8 -*-
"""Selbstkalibrierung: Konfidenz, flache Kurven, Übernehmen ohne Nebenwirkungen."""
from __future__ import annotations

import unittest
from unittest.mock import patch


def _swing(start_m, start_soc, end_soc, power, steps=4):
    rows = []
    for i in range(steps + 1):
        rows.append(
            {
                "m": start_m + i * 15,
                "soc": start_soc + (end_soc - start_soc) * i / steps,
                "battery_kw": power,
                "erzeugung": 0.0,
            }
        )
    return rows


def _ew_day(date, peak=4.0):
    samples = []
    for m in range(6 * 60, 18 * 60, 15):
        if m < 11 * 60 or m >= 13 * 60:
            kw = peak
        else:
            kw = peak * 0.4
        samples.append({"m": m, "erzeugung": kw, "soc": 50, "battery_kw": 0.0})
    return {"date": date, "samples": samples}


class PlantIdentityTests(unittest.TestCase):
    def test_flat_curve_has_no_storage_or_pv_suggestion(self):
        from control_algorithm.plant_identity import update_plant_identity

        days = [
            {
                "date": "2026-12-09",
                "samples": [
                    {"m": m, "erzeugung": 0.0, "soc": 72.0, "battery_kw": -0.82}
                    for m in range(0, 30)
                ],
            }
        ]
        state = {}
        update_plant_identity(
            {"city": "Beispiel", "lat": 46.75, "lon": 14.03, "timezone": "Europe/Vienna"},
            state,
            {"soc_percent": 72, "pv_kw": 0},
            days=days,
            ha_zone=None,
            snapshot=None,
            install_limits={},
            read_files=False,
        )
        fields = state["plant_identity"]["fields"]
        self.assertIsNone(fields["storage_kwh"]["value"])
        self.assertIsNone(fields["pv_kwp"]["value"])
        self.assertFalse(fields["storage_kwh"]["sure"])

    def test_register_and_two_swings_agree(self):
        from control_algorithm.plant_identity import update_plant_identity

        samples = _swing(0, 20, 55, 10) + _swing(80, 55, 20, -10)
        snapshot = {
            "devices": {
                "inv": {
                    "entities": {
                        "Beispiel_capacity": {
                            "state": "28.6",
                            "attributes": {"unit_of_measurement": "kWh"},
                        }
                    }
                }
            }
        }
        state = {}
        update_plant_identity(
            {"storage_kwh": 41, "timezone": "Europe/Vienna"},
            state,
            None,
            days=[{"date": "2026-06-01", "samples": samples}],
            ha_zone=None,
            snapshot=snapshot,
            install_limits={"install_max_sell_w": 13180, "install_max_import_w": 8000},
            read_files=False,
        )
        storage = state["plant_identity"]["fields"]["storage_kwh"]
        self.assertTrue(storage["sure"])
        self.assertAlmostEqual(storage["value"], 28.6, delta=1.0)
        power = state["plant_identity"]["fields"]["charge_power_kw"]
        self.assertFalse(power["accept"])
        self.assertLessEqual(power["value"], 0.5 * storage["value"] + 0.1)

    def test_pv_sure_only_after_three_stable_intervals(self):
        from control_algorithm.plant_identity import update_plant_identity

        config = {
            "pv_layout": "east_west",
            "pv_kwp": 16,
            "pv_declination": 30,
            "timezone": "Europe/Vienna",
        }
        state = {}
        update_plant_identity(
            config,
            state,
            None,
            days=[_ew_day("d1", 4.0), _ew_day("d2", 4.1)],
            read_files=False,
            ha_zone=None,
            snapshot=None,
            install_limits={},
        )
        self.assertFalse(state["plant_identity"]["fields"]["pv_kwp"]["sure"])
        update_plant_identity(
            config,
            state,
            None,
            days=[_ew_day("d1", 4.0), _ew_day("d2", 4.1), _ew_day("d3", 3.95)],
            read_files=False,
            ha_zone=None,
            snapshot=None,
            install_limits={},
        )
        pv = state["plant_identity"]["fields"]["pv_kwp"]
        layout = state["plant_identity"]["fields"]["pv_layout"]
        self.assertTrue(pv["sure"])
        self.assertEqual(layout["value"], "east_west")
        self.assertGreaterEqual(pv["confidence"], 0.75)

    def test_pv_spread_above_ten_percent_is_not_sure(self):
        from control_algorithm.plant_identity import update_plant_identity

        state = {}
        update_plant_identity(
            {"timezone": "Europe/Vienna"},
            state,
            None,
            days=[_ew_day("d1", 4.0), _ew_day("d2", 6.0), _ew_day("d3", 4.2)],
            read_files=False,
            ha_zone=None,
            snapshot=None,
            install_limits={},
        )
        self.assertFalse(state["plant_identity"]["fields"]["pv_kwp"]["sure"])

    def test_location_matches_home_zone(self):
        from control_algorithm.plant_identity import update_plant_identity

        state = {}
        update_plant_identity(
            {
                "city": "Beispiel",
                "city_display": "Beispiel",
                "lat": 46.75667,
                "lon": 14.03056,
                "timezone": "Europe/Vienna",
            },
            state,
            None,
            days=[],
            ha_zone={"lat": 46.7483816, "lon": 14.0370853, "timezone": "Europe/Vienna"},
            snapshot=None,
            install_limits={},
            read_files=False,
        )
        city = state["plant_identity"]["fields"]["city"]
        self.assertTrue(city["sure"])
        self.assertIn("Beispiel", city["label"])

    def test_soc_suggestions_do_not_write_config(self):
        from control_algorithm.plant_identity import update_plant_identity

        config = {"min_soc_percent": 35, "max_soc_percent": 95, "timezone": "Europe/Vienna"}
        state = {}
        with patch("control_algorithm.config.save_config") as save_mock:
            update_plant_identity(
                config,
                state,
                None,
                days=[],
                ha_zone=None,
                snapshot=None,
                install_limits={},
                read_files=False,
            )
        save_mock.assert_not_called()
        self.assertEqual(config["min_soc_percent"], 35)
        fields = state["plant_identity"]["fields"]
        self.assertEqual(fields["min_soc_percent"]["value"], 20.0)
        self.assertEqual(fields["max_soc_percent"]["value"], 95.0)
        self.assertEqual(fields["max_soc_release_percent"]["value"], 90.0)
        self.assertEqual(fields["pv_declination"]["value"], 35.0)

    def test_switch_does_not_touch_plant_fields(self):
        from control_algorithm_web import apply_control_switch

        disk = {
            "enabled": True,
            "dry_run": False,
            "city": "Beispiel",
            "storage_kwh": 41,
            "pv_kwp": 16,
            "plant_locks": {"city": True},
            "morning_soc_percent": 33,
        }
        saved = {}

        def _save(cfg):
            saved.update(cfg)

        with patch("control_algorithm_web.load_config", return_value=dict(disk)), patch(
            "control_algorithm_web.save_config", side_effect=_save
        ):
            apply_control_switch(False)
        self.assertTrue(saved["enabled"])
        self.assertTrue(saved["dry_run"])
        self.assertEqual(saved["city"], "Beispiel")
        self.assertEqual(saved["storage_kwh"], 41)
        self.assertEqual(saved["pv_kwp"], 16)
        self.assertEqual(saved["morning_soc_percent"], 33)
        self.assertTrue(saved["plant_locks"]["city"])

    def test_manual_save_keeps_morning_soc_and_custom_azimuth(self):
        from control_algorithm_web import save_from_form

        base = {
            "enabled": True,
            "dry_run": False,
            "city": "Beispiel",
            "lat": 46.75,
            "lon": 14.03,
            "city_display": "Beispiel",
            "morning_soc_percent": 33.0,
            "evening_soc_percent": 90.0,
            "pv_azimuth_east": 80.0,
            "pv_azimuth_west": 260.0,
            "devices": [],
            "min_soc_percent": 35,
            "max_soc_percent": 95,
        }
        form = {
            "run_mode": "off",
            "city": "Beispiel",
            "has_storage": "on",
            "storage_kwh": "41",
            "has_pv": "on",
            "pv_layout": "east_west",
            "pv_kwp_east": "8",
            "pv_kwp_west": "8",
            "min_soc_percent": "35",
            "max_soc_percent": "95",
            "max_soc_release_percent": "90",
            "soc_targets_json": "[]",
        }
        with patch("control_algorithm_web.load_config", return_value=dict(base)), patch(
            "control_algorithm_web.geocode_city", return_value=(46.75, 14.03, "Beispiel")
        ), patch("control_algorithm_web.save_config"), patch(
            "control_algorithm_web.load_miners", return_value=[]
        ), patch("control_algorithm_web.sync_total_kwp_in_config"):
            cfg, err = save_from_form(form)
        self.assertEqual(err, "")
        self.assertEqual(cfg["morning_soc_percent"], 33.0)
        self.assertEqual(cfg["evening_soc_percent"], 90.0)
        self.assertEqual(cfg["pv_azimuth_east"], 80.0)
        self.assertEqual(cfg["pv_azimuth_west"], 260.0)
        self.assertTrue(cfg["enabled"])
        self.assertTrue(cfg["dry_run"])
        self.assertTrue(cfg["plant_locks"]["storage_kwh"])

    def test_accept_one_field_keeps_dry_run(self):
        from control_algorithm_web import accept_plant_field

        disk = {
            "enabled": True,
            "dry_run": True,
            "storage_kwh": 41,
            "min_soc_percent": 35,
            "max_soc_percent": 95,
            "max_soc_release_percent": 90,
            "morning_soc_percent": 33,
            "evening_soc_percent": 90,
            "pv_layout": "east_west",
        }
        state = {
            "plant_identity": {
                "fields": {
                    "storage_kwh": {
                        "value": 28.6,
                        "label": "28.6 kWh",
                        "accept": True,
                        "sure": True,
                    }
                }
            }
        }
        saved = {}

        with patch("control_algorithm_web.load_config", side_effect=lambda: dict(disk)), patch(
            "control_algorithm_web.save_config", side_effect=lambda cfg: saved.update(cfg)
        ), patch("control_algorithm.config.load_state", return_value=state), patch(
            "control_algorithm_web.sync_total_kwp_in_config"
        ):
            cfg, err = accept_plant_field("storage_kwh")
        self.assertEqual(err, "")
        self.assertEqual(cfg["storage_kwh"], 28.6)
        self.assertTrue(cfg["dry_run"])
        self.assertEqual(cfg["morning_soc_percent"], 33)
        self.assertTrue(cfg["plant_locks"]["storage_kwh"])
        self.assertEqual(saved["dry_run"], True)
