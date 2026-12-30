# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bms_handoff
import bms_seite
import sonderbetrieb


def setUpModule() -> None:
    bms_handoff.testing_allow_register_writes(True)
    bms_seite.DIRECT_SHADOW_PATH = bms_seite.BACKEND_DIR / "tests" / "_no_live_bms_shadow.json"


def tearDownModule() -> None:
    bms_handoff.testing_allow_register_writes(False)


class PlanningHoldLowRiskTests(unittest.TestCase):
    def _holding(self):
        return {
            "real_mode": True,
            "planning_hold": True,
            "community_hold": False,
            "exchange_hold": False,
            "manual_off": False,
            "soc_stop": False,
            "target_grid_kw": 0.55,
        }

    def test_new_risk_below_min_keeps_bms_on(self):
        settings = self._holding()
        with mock.patch(
            "energie_steuerung.load_settings", return_value={"algorithmische_planung": True}
        ), mock.patch(
            "grundverbrauch_rechner.recommended_import_kw", return_value=0.05
        ), mock.patch.object(
            bms_seite, "save_settings", side_effect=lambda updates: {**settings, **updates}
        ) as save:
            result = bms_seite.apply_planning_hold(settings, {"soc_percent": 50})
        save.assert_not_called()
        self.assertTrue(result["real_mode"])
        self.assertTrue(result["planning_hold"])
        self.assertEqual(result["target_grid_kw"], 0.55)

    def test_recommended_import_read_error_does_not_turn_bms_off(self):
        settings = self._holding()
        with mock.patch(
            "energie_steuerung.load_settings", return_value={"algorithmische_planung": True}
        ), mock.patch(
            "grundverbrauch_rechner.recommended_import_kw", side_effect=OSError("lesen fehlgeschlagen")
        ), mock.patch.object(
            bms_seite, "save_settings", side_effect=lambda updates: {**settings, **updates}
        ) as save:
            result = bms_seite.apply_planning_hold(settings, {"soc_percent": 50})
        save.assert_not_called()
        self.assertTrue(result["real_mode"])
        self.assertTrue(result["planning_hold"])

    def test_missing_new_risk_is_not_treated_as_no_import(self):
        settings = self._holding()
        with mock.patch(
            "energie_steuerung.load_settings", return_value={"algorithmische_planung": True}
        ), mock.patch(
            "grundverbrauch_rechner.recommended_import_kw", return_value=None
        ), mock.patch.object(
            bms_seite, "save_settings", side_effect=lambda updates: {**settings, **updates}
        ) as save:
            result = bms_seite.apply_planning_hold(settings, {"soc_percent": 50})
        save.assert_not_called()
        self.assertTrue(result["real_mode"])


class RestoreVerifyTests(unittest.TestCase):
    def _settings(self):
        return {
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
            "install_grid_charge": 0,
            "install_time_of_use": 255,
            "install_peak_shaving": True,
            "install_export_cutoff": False,
            "program_power": [12000] * 6,
            "program_soc": [15] * 6,
            "program_charging": [1] * 6,
            "logger_serial": 7,
        }

    def _item(self):
        return bms_seite._control_item(bms_seite.INVERTERS["deye_hybrid"], None)

    def _words(self, **extra):
        words = {
            0x0068: 20,
            0x00BF: 10000,
            0x0082: 0,
            0x00B2: 0x0010,
            0x008E: 2,
            0x0092: 255,
            0x006D: 240,
        }
        for index in range(6):
            words[0x009A + index] = 12000
            words[0x00AC + index] = 1
        words.update(extra)
        return words

    def test_verify_reads_program_tou_work_mode_and_discharge(self):
        settings = self._settings()
        words = self._words()
        seen = []

        def read(_host, _port, _unit, _serial, address):
            seen.append(int(address))
            return int(words[int(address)])

        with mock.patch.object(bms_seite, "read_holding", side_effect=read):
            errors = sonderbetrieb._verify_electrician_restore(settings, self._item(), 7)
        self.assertEqual(errors, [])
        for address in (109, 142, 146, 178, *range(154, 160), *range(172, 178)):
            self.assertIn(address, seen)

    def test_zero_program_power_is_reported_and_rewritten_before_done(self):
        settings = self._settings()
        words = self._words()
        words[0x009A] = 0
        rewritten = []

        def read(_host, _port, _unit, _serial, address):
            return int(words.get(int(address), 0))

        def send(_settings, _serial, writes, _raw):
            for address, _name, value in writes:
                rewritten.append((int(address), int(value)))
                words[int(address)] = int(value)
            return {"command_sent": True, "write_text": "ok"}

        matching = {
            "zero_export_w": "20",
            "solar_sell": "on",
            "max_export_w": "13180",
            "max_charge_a": "240",
            "grid_charge": "off",
            "program_power": "12000",
            "program_charging": "Grid",
            "peak_w": "10000",
        }
        with mock.patch.object(bms_seite, "save_settings", return_value={}), mock.patch.object(
            bms_seite,
            "resolve_ha_link",
            return_value={"model": "SUN-12K-SG04LP3", "serial": 7, "lookup": "sg04lp3"},
        ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=7), mock.patch.object(
            bms_seite, "_send_verified", side_effect=send
        ), mock.patch.object(bms_seite, "read_holding", side_effect=read):
            result = sonderbetrieb.restore_electrician_if_idle(settings, matching)
        self.assertTrue(result["ok"])
        self.assertTrue(settings.get("electrician_restore_done"))
        self.assertIn((0x009A, 12000), rewritten)


class DriftCheckTests(unittest.TestCase):
    def setUp(self):
        bms_seite._last_drift_release = 0.0
        bms_seite._last_drift_check = 0.0
        bms_seite._clear_release_block()

    def test_zero_program_power_and_tou_off_are_drift(self):
        settings = {
            "install_max_sell_w": 13180,
            "install_max_discharge_a": 240,
            "install_solar_sell": 1,
            "install_time_of_use": 255,
            "program_power": [12000] * 6,
        }
        matching = {
            "solar_sell": "on",
            "max_export_w": "13180",
            "max_discharge_a": "240",
            "program_powers": [12000] * 6,
            "time_of_use": 255,
        }
        self.assertFalse(bms_seite._normalbetrieb_drift(settings, matching))
        zero_power = dict(matching)
        zero_power["program_powers"] = [0, 12000, 12000, 12000, 12000, 12000]
        self.assertTrue(bms_seite._normalbetrieb_drift(settings, zero_power))
        tou_off = dict(matching)
        tou_off["time_of_use"] = 0
        self.assertTrue(bms_seite._normalbetrieb_drift(settings, tou_off))

    def test_drift_still_runs_after_electrician_restore_done(self):
        settings = {
            "real_mode": False,
            "release_pending": False,
            "electrician_restore_done": True,
            "install_max_sell_w": 13180,
            "install_max_discharge_a": 240,
            "install_solar_sell": 1,
            "install_time_of_use": 255,
            "program_power": [12000] * 6,
        }
        regs = {
            "solar_sell": "on",
            "max_export_w": "13180",
            "max_discharge_a": "240",
            "program_powers": [0] * 6,
            "time_of_use": 0,
        }
        with mock.patch.object(bms_seite, "read_register_state", return_value=regs), mock.patch.object(
            bms_seite, "_read_audit_registers", return_value=None
        ), mock.patch.object(bms_seite, "save_settings", return_value=settings), mock.patch.object(
            bms_seite, "_persist_settings"
        ), mock.patch.object(bms_seite, "load_settings", return_value=dict(settings)):
            queued = bms_seite._queue_release_if_drift(settings)
        self.assertTrue(queued)
        self.assertTrue(settings["release_pending"])
        self.assertFalse(settings["electrician_restore_done"])


class ReleasePendingHostTests(unittest.TestCase):
    def test_missing_host_keeps_release_pending(self):
        settings = {
            "real_mode": False,
            "release_pending": True,
            "manual_off": False,
            "soc_stop": False,
            "inverter": "deye_hybrid",
            "modbus_host": "",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "known_entry_ids": [],
            "program_soc": [15] * 6,
            "program_power": [12000] * 6,
            "program_charging": [1] * 6,
        }
        bms_seite._needs_release = True
        bms_seite._release_sent = False
        bms_seite._release_pause_until = 0.0
        with mock.patch.object(bms_seite, "resolve_ha_link", return_value=None), mock.patch.object(
            bms_seite, "_persist_release_flag"
        ) as persist, mock.patch.object(bms_seite, "_device_forces_grid_charge", return_value=False):
            result = bms_seite.apply_write(settings, {"target_grid_kw": 0}, {"soc_percent": 50})
        self.assertTrue(settings["release_pending"])
        self.assertFalse(bms_seite._release_sent)
        persist.assert_not_called()
        self.assertIn("Freigabe bleibt offen", result.get("write_text") or "")


class GridChargeStartResetTests(unittest.TestCase):
    def test_normal_planning_off_resets_grid_charge_start_to_30(self):
        settings = {
            "real_mode": False,
            "release_pending": True,
            "manual_off": False,
            "soc_stop": False,
            "inverter": "deye_hybrid",
            "modbus_host": "10.0.0.8",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "known_entry_ids": [],
            "program_soc": [15] * 6,
            "program_power": [12000] * 6,
            "program_charging": [1] * 6,
            "idle_peak_w": 10000,
            "install_solar_sell": 1,
            "idle_work_mode": 2,
            "idle_energy_pattern": 1,
            "linear_zukauf": False,
        }
        written = []

        def send(_settings, _serial, writes, _raw):
            written.extend(writes)
            return {"command_sent": True, "write_text": "Geschrieben und zurückgelesen: ok."}

        bms_seite._needs_release = True
        bms_seite._release_sent = False
        bms_seite._release_pause_until = 0.0
        live = {"soc_percent": 50.0, "grid_kw": 0.2, "battery_kw": 0.0}
        with mock.patch.object(bms_seite, "resolve_ha_link", return_value={"serial": 5}), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch.object(bms_seite, "_send_verified", side_effect=send), mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=0x0010
        ), mock.patch.object(bms_seite, "_sync_ha_release", return_value=[]), mock.patch.object(
            bms_seite, "_persist_release_flag"
        ), mock.patch.object(bms_seite, "_device_forces_grid_charge", return_value=False), mock.patch.object(
            bms_seite, "_soc_limit_blocks", return_value=False
        ), mock.patch.object(bms_seite, "_purchase_hold_above_sockel", return_value=False):
            bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
        values = {int(address): int(value) for address, _name, value in written}
        self.assertEqual(values.get(0x007F), 30)


class AuditLogTests(unittest.TestCase):
    def test_flag_change_is_logged_and_file_is_size_limited(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bms_audit.jsonl"
            with mock.patch.object(bms_seite, "_audit_path", return_value=path):
                bms_seite._audit_flag_cache = {
                    "real_mode": True,
                    "planning_hold": True,
                    "manual_off": False,
                    "release_pending": False,
                }
                bms_seite._audit_flag_changes(
                    bms_seite._audit_flag_cache,
                    {
                        "real_mode": False,
                        "planning_hold": False,
                        "manual_off": False,
                        "release_pending": True,
                    },
                    "unit-test",
                )
                lines = path.read_text(encoding="utf-8").strip().splitlines()
                self.assertEqual(len(lines), 1)
                row = json.loads(lines[0])
                self.assertEqual(row["kind"], "flag")
                self.assertEqual(row["trigger"], "unit-test")
                self.assertIn("real_mode", row["changes"])
                self.assertIn("ts", row)
                path.write_bytes(b"x" * (bms_seite.AUDIT_MAX_BYTES + 10))
                bms_seite._audit_write({"kind": "flag", "trigger": "rotate"})
                self.assertTrue(path.with_name(path.name + ".1").exists())
                self.assertLess(path.stat().st_size, bms_seite.AUDIT_MAX_BYTES)


if __name__ == "__main__":
    unittest.main()
