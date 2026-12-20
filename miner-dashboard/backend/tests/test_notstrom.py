# -*- coding: utf-8 -*-
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bms_seite
import notstrom


class NotstromTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "notstrom.json"
        self.store_patch = mock.patch.object(notstrom, "STORE_FILE", self.store)
        self.store_patch.start()

    def tearDown(self):
        self.store_patch.stop()
        self.tmp.cleanup()

    def test_defaults_and_fixed_overlay(self):
        values = notstrom.normalize_values({})
        self.assertEqual(values["max_charge_a"], 300)
        self.assertEqual(values["max_discharge_a"], 300)
        self.assertEqual(values["gen_start_pct"], 20)
        self.assertEqual(values["gen_charge_a"], 300)
        self.assertEqual(values["program_power"], [20000] * 6)
        self.assertEqual(values["program_soc"], [100] * 6)
        raw = notstrom.overlay_raw(values)
        self.assertEqual(raw[0x0084], 1)
        self.assertEqual(raw[0x0081], 1)
        self.assertEqual(raw[0x008C], 2)
        self.assertEqual(raw[0x0082], 0)
        self.assertEqual(raw[0x0092], 0x00FF)
        self.assertEqual([raw[0x00AC + index] for index in range(6)], [2, 2, 2, 2, 2, 2])
        self.assertEqual(raw[0x006C], 300)
        self.assertEqual(raw[0x007D], 300)
        view = notstrom.load_view()
        self.assertTrue(view["fixed"]["gen_force"])
        self.assertTrue(view["fixed"]["gen_charge"])
        self.assertTrue(view["fixed"]["gen_signal"])
        self.assertEqual(view["fixed"]["gen_slots"], [True] * 6)

    def test_wanted_flag_gates_telegram_without_changing_values(self):
        self.assertFalse(notstrom.is_wanted())
        saved = notstrom.save_values({"max_charge_a": 240})
        self.assertEqual(saved["values"]["max_charge_a"], 240)
        self.assertFalse(saved["wanted"])
        on = notstrom.set_wanted(True)
        self.assertTrue(on["wanted"])
        self.assertEqual(on["values"]["max_charge_a"], 240)
        off = notstrom.set_wanted(False)
        self.assertFalse(off["wanted"])
        self.assertEqual(off["values"]["max_charge_a"], 240)
        self.assertEqual(off["values"]["gen_charge_a"], 300)

    def test_adjustable_currents_are_kept(self):
        saved = notstrom.save_values({"max_charge_a": 240, "gen_charge_a": 240, "program_power": [18000] * 6})
        self.assertEqual(saved["values"]["max_charge_a"], 240)
        self.assertEqual(saved["values"]["gen_charge_a"], 240)
        self.assertEqual(saved["values"]["program_power"], [18000] * 6)
        raw = notstrom.overlay_raw(saved["values"])
        self.assertEqual(raw[0x006C], 240)
        self.assertEqual(raw[0x007D], 240)
        self.assertEqual(raw[0x009A], 18000)
        self.assertEqual(raw[0x0084], 1)

    def test_write_without_confirm_does_not_send(self):
        with mock.patch("sonderbetrieb._send_register") as send:
            result = notstrom.write_to_inverter({"max_charge_a": 240}, confirmed=False)
        self.assertFalse(result["ok"])
        self.assertTrue(result["needs_confirm"])
        self.assertIn("Insel", result["message"])
        send.assert_not_called()

    def test_overlay_writes_only_notstrom_registers(self):
        sent = []

        def fake_send(host, port, unit, serial, address, raw):
            sent.append((address, raw))

        registers = dict(notstrom.overlay_raw())

        def fake_read(host, port, unit, serial, address):
            return registers[address]

        with mock.patch.object(notstrom, "is_active", return_value=False), mock.patch(
            "sonderbetrieb.steuerung_blocks", return_value=False
        ), mock.patch(
            "sonderbetrieb._connection", return_value=("10.0.0.8", 8899, 1, 42)
        ), mock.patch(
            "sonderbetrieb._send_register", side_effect=fake_send
        ), mock.patch(
            "bms_seite.read_holding", side_effect=fake_read
        ), mock.patch(
            "bms_seite.save_settings"
        ) as save:
            result = notstrom.write_to_inverter(confirmed=True)
        self.assertTrue(result["ok"], result.get("message"))
        written = {address for address, _raw in sent}
        self.assertEqual(written, set(notstrom.NOTSTROM_REGISTERS))
        self.assertNotIn(0x0068, written)
        self.assertNotIn(0x008F, written)
        save.assert_called_with({"notstrom_active": True})

    def test_filter_keeps_notstrom_registers_while_active(self):
        writes = [
            (0x0068, "Soll", 20),
            (0x006C, "Laden", 40),
            (0x00AC, "Programm 1", 1),
            (0x008F, "Verkauf", 8000),
        ]
        kept = notstrom.filter_writes(writes, {"notstrom_active": True})
        addresses = [row[0] for row in kept]
        self.assertEqual(addresses, [0x0068, 0x008F])
        same = notstrom.filter_writes(writes, {"notstrom_active": False})
        self.assertEqual(len(same), 4)

    def test_prepare_writes_skips_notstrom_when_active(self):
        writes = [
            (0x006C, "Battery Max Charging Current", 40),
            (0x0068, "Soll", 20),
        ]
        prepared = bms_seite._prepare_writes(writes, {"notstrom_active": True, "inverter": "deye_hybrid"})
        addresses = [row[0] for row in prepared]
        self.assertNotIn(0x006C, addresses)
        self.assertIn(0x0068, addresses)


if __name__ == "__main__":
    unittest.main()
