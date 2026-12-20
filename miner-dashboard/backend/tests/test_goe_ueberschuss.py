# -*- coding: utf-8 -*-
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

import goe_charger
import ueberschussladen


class GoeChargerTests(unittest.TestCase):
    def test_serial_pads_to_six_digits(self):
        self.assertEqual(goe_charger.normalize_serial("42"), "000042")

    def test_serial_rejects_letters(self):
        with self.assertRaises(ValueError):
            goe_charger.normalize_serial("12ab56")

    def test_api_key_rejects_spaces(self):
        with self.assertRaises(ValueError):
            goe_charger.validate_api_key("abc def")

    def test_public_charger_hides_key(self):
        public = goe_charger.public_charger(
            {"serial": "000042", "api_key": "supersecretkey", "host": "192.168.1.8", "label": "Garage"}
        )
        dumped = json.dumps(public)
        self.assertNotIn("supersecretkey", dumped)
        self.assertTrue(public["api_key_masked"].endswith("tkey"))

    def test_host_accepts_ip_and_strips_http(self):
        self.assertEqual(goe_charger.validate_host("http://192.168.1.40/"), "192.168.1.40")


class UeberschussTests(unittest.TestCase):
    def test_ids_payload_signs(self):
        payload = ueberschussladen.ids_payload(-1.5, 4.2, 0.8)
        self.assertEqual(payload["pGrid"], -1500.0)
        self.assertEqual(payload["pPv"], 4200.0)
        self.assertEqual(payload["pAkku"], -800.0)

    def test_mode_a_holds_until_battery_full(self):
        self.assertTrue(ueberschussladen.mode_a_hold(80.0, 95.0))
        self.assertFalse(ueberschussladen.mode_a_hold(95.0, 95.0))
        held = ueberschussladen.ids_payload(-2.0, 5.0, 0.0, hold_for_battery=True)
        self.assertEqual(held["pGrid"], 0.0)

    def test_kw_limit_converts_to_ampere(self):
        self.assertEqual(ueberschussladen.kw_to_amp(11.0, 0), 16)
        self.assertEqual(ueberschussladen.kw_to_amp(3.7, 1), 16)
        self.assertLessEqual(ueberschussladen.kw_to_amp(22.0, 2), 32)

    def test_algorithm_respects_max_power(self):
        live = {"grid_kw": -20.0, "soc_percent": 80.0, "pv_kw": 22.0}
        settings = ueberschussladen.normalize_settings(
            {"surplus_mode": "control_algorithm", "max_charge_kw": 11.0, "min_feed_w": 1400}
        )
        with patch.object(ueberschussladen, "_read_json", return_value={"battery_can_absorb": False, "balance_projection": {}}):
            setpoint = ueberschussladen.algorithm_setpoint(live, settings)
        self.assertTrue(setpoint["allow"])
        self.assertLessEqual(setpoint["charge_kw"], 11.0)

    def test_manual_start_requires_car_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            with patch.object(ueberschussladen, "SETTINGS_FILE", settings_path):
                ueberschussladen.save_settings({"has_car": False, "enabled": False})
                with self.assertRaises(ValueError) as ctx:
                    ueberschussladen.start_manual()
                self.assertIn("nicht aktiviert", str(ctx.exception))

    def test_telegram_button_only_when_car_enabled(self):
        import minerbot

        with patch("ueberschussladen.load_settings", return_value={"has_car": False, "manual_start": False}):
            markup = minerbot.energy_reply_markup()
        labels = [btn.text for row in markup.keyboard for btn in row]
        self.assertNotIn("Laden beginnen", labels)
        with patch("ueberschussladen.load_settings", return_value={"has_car": True, "manual_start": False}):
            markup = minerbot.energy_reply_markup()
        labels = [btn.text for row in markup.keyboard for btn in row]
        self.assertIn("Laden beginnen", labels)


if __name__ == "__main__":
    unittest.main()
