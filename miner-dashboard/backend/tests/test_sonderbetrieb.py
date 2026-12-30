# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bms_seite
import sonderbetrieb


class SonderbetriebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "sonderbetrieb.json"
        self.store_patch = mock.patch.object(sonderbetrieb, "STORE_FILE", self.store)
        self.store_patch.start()
        sonderbetrieb.catalog.cache_clear()

    def tearDown(self):
        self.store_patch.stop()
        self.tmp.cleanup()
        sonderbetrieb.catalog.cache_clear()

    def test_catalog_uses_sg04lp3_registers_and_dewez_sidebar(self):
        known = sonderbetrieb.catalog_by_register()
        self.assertGreater(len(known), 40)
        groups = {item["group"] for item in known.values()}
        self.assertIn("Battery Setting", groups)
        self.assertIn("System Work Mode-1", groups)
        self.assertIn("System Work Mode-2", groups)
        self.assertIn("SmartLoad-Einrichtung", groups)
        self.assertIn("H/LVRT", groups)
        self.assertIn("EV_Charge_Mode", groups)
        self.assertIn("Fan Function", groups)
        self.assertNotIn("Control", groups)
        self.assertNotIn("Generator Port", groups)
        self.assertIn(0x0073, known)
        self.assertNotIn(0x00D9, known)
        generator = known[0x00BD]
        self.assertEqual(generator["group"], "SmartLoad-Einrichtung")
        self.assertEqual(generator["kind"], "switch")
        program = known[0x0094]
        self.assertEqual(program["name"], "Time 1 Start")
        self.assertEqual(program["kind"], "time")
        equalization = known[0x0063]
        self.assertEqual(equalization["minimum"], 38)
        self.assertEqual(equalization["maximum"], 61)
        self.assertEqual(equalization["visibility"], "lead_stages")
        self.assertIn(0x0072, known)
        charge = known[0x00AC]
        labels = {opt["label"] for opt in charge["options"]}
        self.assertIn("Sell", labels)
        self.assertIn("Grid + Sell", labels)
        self.assertEqual(sonderbetrieb.to_raw(program, "08:30"), 830)
        self.assertEqual(sonderbetrieb.from_raw(program, 830), "08:30")
        self.assertEqual(sonderbetrieb.sidebar_groups()[0], "Battery Setting")
        self.assertEqual(len(sonderbetrieb.sidebar_groups()), 16)

    def test_lithium_hides_voltage_shows_percent(self):
        shutdown = sonderbetrieb.catalog_by_register()[0x0073]
        volt = sonderbetrieb.catalog_by_register()[0x0076]
        lead = sonderbetrieb.catalog_by_register()[0x0063]
        values = {0x0062: "1", 0x006F: "1"}
        self.assertTrue(sonderbetrieb.visible_for(shutdown, values))
        self.assertFalse(sonderbetrieb.visible_for(volt, values))
        self.assertFalse(sonderbetrieb.visible_for(lead, values))
        lead_acid = {0x0062: "0", 0x006F: "0"}
        self.assertFalse(sonderbetrieb.visible_for(shutdown, lead_acid))
        self.assertTrue(sonderbetrieb.visible_for(volt, lead_acid))
        self.assertTrue(sonderbetrieb.visible_for(lead, lead_acid))

    def test_each_switch_blocks_the_write(self):
        flags = ("algorithmische_planung", "gemeinschaft_nutzen", "boersentarif_nutzen")
        fields = [{"register": 0x00BD, "value": "1"}]
        for flag in flags:
            with self.subTest(flag=flag):
                data = {name: name == flag for name in flags}
                with mock.patch("energie_steuerung.load_settings", return_value=data), mock.patch.object(
                    sonderbetrieb, "_send_register"
                ) as send:
                    result = sonderbetrieb.write_fields(fields)
                self.assertFalse(result["ok"])
                self.assertEqual(result["message"], sonderbetrieb.WRITE_BLOCKED_MESSAGE)
                send.assert_not_called()

    def test_write_only_filled_fields_when_switches_are_off(self):
        fields = [
            {"register": 0x00BD, "value": "1"},
            {"register": 0x00BE, "value": "5000"},
            {"register": 0x00BF, "value": ""},
        ]
        with mock.patch.object(sonderbetrieb, "steuerung_blocks", return_value=False), mock.patch.object(
            sonderbetrieb, "_connection", return_value=("10.0.0.8", 8899, 1, 42)
        ), mock.patch.object(sonderbetrieb, "_send_register") as send, mock.patch.object(
            bms_seite, "_write_settings_file"
        ) as settings_write:
            result = sonderbetrieb.write_fields(fields)
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], sonderbetrieb.SUCCESS_MESSAGE)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args_list[0].args[-2:], (0x00BD, 1))
        self.assertEqual(send.call_args_list[1].args[-2:], (0x00BE, 5000))
        settings_write.assert_not_called()
        stored = sonderbetrieb._load_values()
        self.assertEqual(stored[0x00BD], "1")
        self.assertEqual(stored[0x00BE], "5000")
        self.assertNotIn(0x00BF, stored)
        self.assertEqual(bms_seite.SETTINGS_FILE.name, "bms_test_settings.json")
        self.assertNotEqual(self.store, bms_seite.SETTINGS_FILE)

    def test_save_keeps_values_away_from_the_electrician_file(self):
        before = bms_seite.SETTINGS_FILE.read_bytes()
        saved = sonderbetrieb.save_fields([{"register": 0x00BD, "value": "0"}])
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["values"]["189"], "0")
        self.assertEqual(bms_seite.SETTINGS_FILE.read_bytes(), before)
        self.assertTrue(self.store.is_file())
        self.assertNotIn(b"install_max_charge_a", self.store.read_bytes())

    def test_control_is_left_out_of_the_sidebar(self):
        known = sonderbetrieb.catalog_by_register()
        self.assertNotIn(0x0015, known)
        self.assertNotIn(0x002B, known)
        battery = known[0x0063]
        self.assertEqual(battery["group"], "Battery Setting")
        self.assertEqual(known[0x0094]["group"], "System Work Mode-2")
        self.assertEqual(known[0x00BD]["group"], "SmartLoad-Einrichtung")
        self.assertEqual(known[0x00BF]["group"], "Advanced Function-1")
        self.assertEqual(known[0x008E]["group"], "System Work Mode-1")

    def test_save_stores_the_profile_name(self):
        saved = sonderbetrieb.save_fields([], name="Notstromaggregat")
        self.assertEqual(saved["name"], "Notstromaggregat")
        self.assertEqual(sonderbetrieb.load_view()["name"], "Notstromaggregat")
        again = sonderbetrieb.save_fields([{"register": 0x00BD, "value": "1"}])
        self.assertEqual(again["name"], "Notstromaggregat")

    def test_old_named_rows_become_register_values(self):
        self.store.write_text(
            json.dumps(
                {"fields": [{"name": "Notstromaggregat", "register": 0x00BD, "value": "1"}]}
            ),
            encoding="utf-8",
        )
        loaded = sonderbetrieb._load_values()
        self.assertEqual(loaded, {0x00BD: "1"})
        view = sonderbetrieb.load_view()
        self.assertEqual(view["values"]["189"], "1")
        self.assertGreater(len(view["catalog"]), 40)
        self.assertEqual(len(view["groups"]), 16)

    def test_profile_path_is_deye_p3(self):
        path = sonderbetrieb.profile_path()
        self.assertIsNotNone(path)
        self.assertTrue(str(path).endswith("deye_p3.yaml"))

    def _electrician_settings(self, **extra):
        data = {
            "real_mode": False,
            "inverter": "deye_hybrid",
            "modbus_host": "10.0.0.8",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "idle_grid_w": 20,
            "idle_work_mode": 2,
            "idle_energy_pattern": 1,
            "idle_peak_w": 10000,
            "install_solar_sell": 1,
            "install_max_sell_w": 13180,
            "install_max_charge_a": 240,
            "install_max_discharge_a": 240,
            "install_shutdown_soc": 9,
            "install_restart_soc": 11,
            "install_low_soc": 11,
            "install_grid_charge": 0,
            "install_grid_charge_a": 70,
            "install_time_of_use": 255,
            "install_microinverter": 0,
            "program_power": [12000] * 6,
            "program_soc": [15] * 6,
            "program_charging": [1] * 6,
        }
        data.update(extra)
        return data

    def _matching_registers(self, **extra):
        data = {
            "zero_export_w": "20",
            "solar_sell": "on",
            "max_export_w": "13180",
            "max_charge_a": "240",
            "grid_charge": "off",
            "program_power": "12000",
            "program_charging": "Grid",
            "peak_w": "10000",
        }
        data.update(extra)
        return data

    def _restore_reads(self, values):
        def read(_host, _port, _unit, _serial, address):
            return int(values.get(int(address), 0))

        return mock.patch.object(bms_seite, "read_holding", side_effect=read)

    def _verified_words(self, peak_flags=0x0010):
        words = {
            0x0068: 20,
            0x00BF: 10000,
            0x0082: 0,
            0x00B2: peak_flags,
            0x008E: 2,
            0x0092: 255,
            0x006D: 240,
        }
        for index in range(6):
            words[0x009A + index] = 12000
            words[0x00AC + index] = 1
        return words

    def test_matching_registers_are_not_written(self):
        settings = self._electrician_settings(logger_serial=7)
        with mock.patch.object(bms_seite, "save_settings", return_value={}), mock.patch.object(
            bms_seite, "_send_verified"
        ) as send, mock.patch.object(
            bms_seite,
            "resolve_ha_link",
            return_value={"model": "SUN-12K-SG04LP3", "serial": 7, "lookup": "sg04lp3"},
        ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=7), self._restore_reads(
            self._verified_words()
        ):
            result = sonderbetrieb.restore_electrician_if_idle(settings, self._matching_registers())
        self.assertFalse(result["wrote"])
        self.assertTrue(settings["electrician_restore_done"])
        send.assert_not_called()

    def test_matching_cache_without_peak_or_switch_is_not_done(self):
        settings = self._electrician_settings(logger_serial=7)
        words = self._verified_words(peak_flags=0x0000)
        words[0x00BF] = 200
        with mock.patch.object(bms_seite, "save_settings", return_value={}), mock.patch.object(
            bms_seite,
            "resolve_ha_link",
            return_value={"model": "SUN-12K-SG04LP3", "serial": 7, "lookup": "sg04lp3"},
        ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=7), mock.patch.object(
            bms_seite, "_forget_confirmed"
        ), mock.patch.object(
            bms_seite, "_send_verified", return_value={"command_sent": True, "write_text": "ok"}
        ) as send, mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=0x0000
        ), self._restore_reads(words):
            result = sonderbetrieb.restore_electrician_if_idle(settings, self._matching_registers())
        self.assertTrue(result["wrote"])
        self.assertFalse(result["ok"])
        self.assertFalse(settings.get("electrician_restore_done"))
        self.assertGreaterEqual(send.call_count, 1)

    def test_drift_is_written_once_then_stops(self):
        settings = self._electrician_settings(logger_serial=7)
        stale = self._matching_registers(solar_sell="off", max_export_w="0", program_power="0")
        with mock.patch.object(bms_seite, "save_settings", return_value={}), mock.patch.object(
            bms_seite,
            "resolve_ha_link",
            return_value={"model": "SUN-12K-SG04LP3", "serial": 7, "lookup": "sg04lp3"},
        ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=7), mock.patch.object(
            bms_seite, "_forget_confirmed"
        ) as forget, mock.patch.object(
            bms_seite, "_send_verified", return_value={"command_sent": True, "write_text": "ok"}
        ) as send, mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=0x0000
        ), self._restore_reads(self._verified_words()):
            result = sonderbetrieb.restore_electrician_if_idle(settings, stale)
            again = sonderbetrieb.restore_electrician_if_idle(settings, stale)
        self.assertTrue(result["wrote"])
        self.assertTrue(result["ok"])
        forget.assert_called_once()
        by_name = {name: value for _addr, name, value in result["writes"]}
        self.assertEqual(by_name["Zero Export power"], 20)
        self.assertEqual(by_name["Solar Sell"], 1)
        self.assertEqual(by_name["Export Surplus Power"], 13180)
        self.assertEqual(by_name["Program 5 Power"], 12000)
        self.assertEqual(by_name["Program 5 Charging"], 1)
        self.assertIn("System work switch", by_name)
        send.assert_called_once()
        self.assertFalse(again["wrote"])

    def test_max_charge_or_grid_charge_drift_triggers_restore(self):
        settings = self._electrician_settings(logger_serial=7)
        stale = self._matching_registers(max_charge_a="86", grid_charge="on")
        with mock.patch.object(bms_seite, "save_settings", return_value={}), mock.patch.object(
            bms_seite,
            "resolve_ha_link",
            return_value={"model": "SUN-12K-SG04LP3", "serial": 7, "lookup": "sg04lp3"},
        ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=7), mock.patch.object(
            bms_seite, "_forget_confirmed"
        ), mock.patch.object(
            bms_seite, "_send_verified", return_value={"command_sent": True, "write_text": "ok"}
        ) as send, mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=0x0000
        ), self._restore_reads(self._verified_words()):
            result = sonderbetrieb.restore_electrician_if_idle(settings, stale)
        self.assertTrue(result["wrote"])
        by_addr = {addr: value for addr, _name, value in result["writes"]}
        self.assertEqual(by_addr[0x006C], 240)
        self.assertEqual(by_addr[0x0082], 0)
        self.assertEqual(by_addr[0x00B2], 0x0010)
        send.assert_called_once()

    def test_failed_restore_does_not_mark_done(self):
        settings = self._electrician_settings(logger_serial=7)
        stale = self._matching_registers(max_charge_a="86", grid_charge="on")
        with mock.patch.object(bms_seite, "save_settings", return_value={}) as save, mock.patch.object(
            bms_seite,
            "resolve_ha_link",
            return_value={"model": "SUN-12K-SG04LP3", "serial": 7, "lookup": "sg04lp3"},
        ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=7), mock.patch.object(
            bms_seite, "_forget_confirmed"
        ), mock.patch.object(
            bms_seite,
            "_send_verified",
            return_value={"command_sent": False, "write_text": "Abweichung"},
        ) as send, mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=0x0000
        ), self._restore_reads(self._verified_words()):
            result = sonderbetrieb.restore_electrician_if_idle(settings, stale)
        self.assertTrue(result["wrote"])
        self.assertFalse(result["ok"])
        self.assertFalse(settings.get("electrician_restore_done"))
        self.assertEqual(send.call_count, 2)
        save.assert_not_called()

    def test_manual_command_after_restore_is_left_alone(self):
        settings = self._electrician_settings(logger_serial=7)
        stale = self._matching_registers(solar_sell="off", max_export_w="0", program_power="0")
        manual = self._matching_registers(solar_sell="off", max_export_w="0", program_power="252")
        with mock.patch.object(bms_seite, "save_settings", return_value={}), mock.patch.object(
            bms_seite,
            "resolve_ha_link",
            return_value={"model": "SUN-12K-SG04LP3", "serial": 7, "lookup": "sg04lp3"},
        ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=7), mock.patch.object(
            bms_seite, "_forget_confirmed"
        ), mock.patch.object(
            bms_seite, "_send_verified", return_value={"command_sent": True, "write_text": "ok"}
        ) as send, mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=0x0000
        ), self._restore_reads(self._verified_words()):
            sonderbetrieb.restore_electrician_if_idle(settings, stale)
            after = sonderbetrieb.restore_electrician_if_idle(settings, manual)
        self.assertFalse(after["wrote"])
        send.assert_called_once()
