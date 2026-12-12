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

    def tearDown(self):
        self.store_patch.stop()
        self.tmp.cleanup()

    def test_catalog_lists_adjustable_parameters_including_program_time(self):
        known = sonderbetrieb.catalog_by_register()
        self.assertGreater(len(known), 40)
        groups = {item["group"] for item in known.values()}
        self.assertIn("Battery Setting", groups)
        self.assertIn("System Work Mode", groups)
        self.assertIn("Grid Setting", groups)
        self.assertIn("Generator Port", groups)
        self.assertIn("Advanced Function", groups)
        self.assertNotIn("Control", groups)
        self.assertNotIn(0x00D8, known)
        generator = known[0x0123]
        self.assertEqual(generator["name"], "Generator Grid side")
        self.assertEqual(generator["kind"], "switch")
        self.assertIn("grid input", generator["description"].lower())
        program = known[0x00FA]
        self.assertEqual(program["name"], "Program 1 Time")
        self.assertEqual(program["kind"], "time")
        equalization = known[0x00C9]
        self.assertEqual(equalization["minimum"], 38)
        self.assertEqual(equalization["maximum"], 61)
        self.assertNotIn(0x0016, known)
        self.assertNotIn(0x00C3, known)
        self.assertEqual(sonderbetrieb.to_raw(program, "08:30"), 830)
        self.assertEqual(sonderbetrieb.from_raw(program, 830), "08:30")

    def test_each_switch_blocks_the_write(self):
        flags = ("algorithmische_planung", "gemeinschaft_nutzen", "boersentarif_nutzen")
        fields = [{"register": 0x0123, "value": "1"}]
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
            {"register": 0x0123, "value": "1"},
            {"register": 0x0124, "value": "5000"},
            {"register": 0x0125, "value": ""},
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
        self.assertEqual(send.call_args_list[0].args[-2:], (0x0123, 1))
        self.assertEqual(send.call_args_list[1].args[-2:], (0x0124, 5000))
        settings_write.assert_not_called()
        stored = sonderbetrieb._load_values()
        self.assertEqual(stored[0x0123], "1")
        self.assertEqual(stored[0x0124], "5000")
        self.assertNotIn(0x0125, stored)
        self.assertEqual(bms_seite.SETTINGS_FILE.name, "bms_test_settings.json")
        self.assertNotEqual(self.store, bms_seite.SETTINGS_FILE)

    def test_save_keeps_values_away_from_the_electrician_file(self):
        before = bms_seite.SETTINGS_FILE.read_bytes()
        saved = sonderbetrieb.save_fields([{"register": 0x0123, "value": "0"}])
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["values"]["291"], "0")
        self.assertEqual(bms_seite.SETTINGS_FILE.read_bytes(), before)
        self.assertTrue(self.store.is_file())
        self.assertNotIn(b"install_max_charge_a", self.store.read_bytes())

    def test_control_is_left_out_of_the_sidebar(self):
        known = sonderbetrieb.catalog_by_register()
        self.assertNotIn(0x0015, known)
        self.assertNotIn(0x002B, known)
        self.assertNotIn(0x0016, known)
        battery = known[0x00C9]
        self.assertEqual(battery["group"], "Battery Setting")
        self.assertEqual(known[0x00FA]["group"], "System Work Mode")
        self.assertEqual(known[0x0123]["group"], "Generator Port")
        self.assertEqual(known[0x0125]["group"], "System Work Mode")

    def test_save_stores_the_profile_name(self):
        saved = sonderbetrieb.save_fields([], name="Notstromaggregat")
        self.assertEqual(saved["name"], "Notstromaggregat")
        self.assertEqual(sonderbetrieb.load_view()["name"], "Notstromaggregat")
        again = sonderbetrieb.save_fields([{"register": 0x0123, "value": "1"}])
        self.assertEqual(again["name"], "Notstromaggregat")

    def test_old_named_rows_become_register_values(self):
        self.store.write_text(
            json.dumps(
                {"fields": [{"name": "Notstromaggregat", "register": 0x0123, "value": "1"}]}
            ),
            encoding="utf-8",
        )
        loaded = sonderbetrieb._load_values()
        self.assertEqual(loaded, {0x0123: "1"})
        view = sonderbetrieb.load_view()
        self.assertEqual(view["values"]["291"], "1")
        self.assertGreater(len(view["catalog"]), 40)
