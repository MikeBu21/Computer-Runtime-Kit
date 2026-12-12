# -*- coding: utf-8 -*-
from __future__ import annotations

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

    def test_catalog_contains_generator_feed_in(self):
        item = sonderbetrieb.catalog_by_register()[0x0123]
        self.assertEqual(item["name"], "Generator Grid side")
        self.assertEqual(item["kind"], "switch")
        self.assertIn("grid input", item["description"].lower())

    def test_each_switch_blocks_the_write(self):
        flags = ("algorithmische_planung", "gemeinschaft_nutzen", "boersentarif_nutzen")
        fields = [{"name": "Notstromaggregat", "register": 0x0123, "value": "1"}]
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

    def test_write_all_named_fields_when_switches_are_off(self):
        fields = [
            {"name": "Notstromaggregat", "register": 0x0123, "value": "1"},
            {"name": "Generator-Kappung", "register": 0x0124, "value": "5000"},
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
        stored = sonderbetrieb._load_raw()
        self.assertEqual(stored[0]["name"], "Notstromaggregat")
        self.assertEqual(bms_seite.SETTINGS_FILE.name, "bms_test_settings.json")
        self.assertNotEqual(self.store, bms_seite.SETTINGS_FILE)

    def test_save_keeps_names_away_from_the_electrician_file(self):
        before = bms_seite.SETTINGS_FILE.read_bytes()
        saved = sonderbetrieb.save_fields(
            [{"name": "Notstromaggregat", "register": 0x0123, "value": "0"}]
        )
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["fields"][0]["name"], "Notstromaggregat")
        self.assertEqual(bms_seite.SETTINGS_FILE.read_bytes(), before)
        self.assertTrue(self.store.is_file())
        self.assertNotIn(b"install_max_charge_a", self.store.read_bytes())
