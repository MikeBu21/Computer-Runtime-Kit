# -*- coding: utf-8 -*-
from __future__ import annotations

import struct
import time
import unittest
from unittest import mock

import bms_handoff
import bms_seite


def setUpModule() -> None:
    bms_handoff.testing_allow_register_writes(True)
    # Live-Schatten auf dieser Maschine zeigt L2/L3. Tests setzen die Phase selbst.
    bms_seite.DIRECT_SHADOW_PATH = bms_seite.BACKEND_DIR / "tests" / "_no_live_bms_shadow.json"


def tearDownModule() -> None:
    bms_handoff.testing_allow_register_writes(False)


from bms_seite import (
    ENERGY_PATTERN_LOAD_FIRST,
    MAX_DISCHARGE_AMPS,
    TOU_HOLD_POWER_W,
    TOU_HOLD_SOC,
    TOU_WEEK_ENABLED,
    WORK_MODE_EXPORT_FIRST,
    WORK_MODE_ZERO_EXPORT_CT,
    ZERO_EXPORT_IDLE_W,
    _control_item,
    _feed_writes,
    _hold_deadband_w,
    _import_writes,
    _needed_charge_amps,
    _peak_enable_row,
    _release_writes,
    _reset_hold,
    _tou_program_writes,
    simulate,
)


def _item():
    return _control_item(
        bms_seite.INVERTERS["deye_hybrid"],
        {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3"},
    )


def _by_addr(rows):
    return {int(addr): int(value) for addr, _name, value in rows}


class ImportHoldTests(unittest.TestCase):
    def setUp(self):
        _reset_hold(None)

    def test_three_phase_has_peak_tou_and_sell_registers(self):
        item = _item()
        self.assertEqual(item["register"], 0x0068)
        self.assertEqual(item["time_of_use_register"], 0x0092)
        self.assertEqual(item["grid_peak_power_register"], 0x00BF)
        self.assertEqual(item["sell_power_register"], 0x008F)

    def test_exchange_buy_charges_the_full_amount_at_once(self):
        rows, soc, charging = _import_writes(
            _item(),
            3000,
            {"grid_kw": 0.9, "battery_kw": 0.0, "load_kw": 0.4, "soc_percent": 80.0},
            16,
            immediate=True,
        )
        values = _by_addr(rows)
        self.assertEqual(values[0x00BF], 3400)
        self.assertEqual(values[0x0080], bms_seite._grid_charge_amps(3000))
        self.assertEqual(values[0x0082], 1)
        self.assertEqual((soc, charging), (100, 1))
        self.assertEqual(bms_seite._peak_trim_w, 0)

    def test_peak_shaving_is_the_target_and_tou_stays_on(self):
        rows, soc, charging = _import_writes(_item(), 2000, {"grid_kw": 0.5, "battery_kw": 0.0, "soc_percent": 80.0}, 16)
        values = _by_addr(rows)
        self.assertEqual(values[0x0092], TOU_WEEK_ENABLED)
        self.assertEqual(values[0x008E], WORK_MODE_ZERO_EXPORT_CT)
        self.assertEqual(values[0x008D], ENERGY_PATTERN_LOAD_FIRST)
        self.assertEqual(values[0x0091], 1)
        self.assertEqual(values[0x00BF], 2000)
        self.assertGreater(values[0x00E9] * 10, 2000)
        self.assertEqual(values[0x0082], 1)
        self.assertEqual(values[0x006D], MAX_DISCHARGE_AMPS)
        self.assertEqual((soc, charging), (100, 1))

    def test_charge_current_has_headroom_over_the_missing_power(self):
        # 1,5 kW fehlen, dazu nur die kleine Reserve. 4000 W würden den Soll sprengen.
        amps = _needed_charge_amps(2000, {"grid_kw": 0.5, "battery_kw": 0.0, "soc_percent": 80.0})
        self.assertGreaterEqual(amps * bms_seite.PACK_VOLT, 1500)
        self.assertLessEqual(
            amps * bms_seite.PACK_VOLT,
            1500 + bms_seite.CHARGE_RESERVE_W + bms_seite.PACK_VOLT,
        )
        self.assertLess(amps, 110)

    def test_pv_rise_raises_charge_current_instead_of_dropping_it(self):
        target = 1000
        first = _needed_charge_amps(target, {"grid_kw": 1.0, "battery_kw": 0.5, "soc_percent": 80.0})
        # PV steigt: die Batterie lädt mehr aus PV, das Netz fällt unter den Soll.
        second = _needed_charge_amps(target, {"grid_kw": 0.2, "battery_kw": 2.3, "soc_percent": 80.0})
        self.assertGreater(second, first)

    def test_charge_current_falls_slowly(self):
        _needed_charge_amps(6000, {"grid_kw": 0.0, "battery_kw": 0.0, "soc_percent": 80.0})
        high = bms_seite._commanded_amps
        lower = _needed_charge_amps(200, {"grid_kw": 0.2, "battery_kw": 0.0, "soc_percent": 80.0})
        self.assertEqual(lower, high - bms_seite.AMP_STEP_DOWN)

    def test_full_battery_stops_grid_charge(self):
        self.assertEqual(_needed_charge_amps(2000, {"grid_kw": 0.4, "battery_kw": 0.0, "soc_percent": 99.0}), 0)

    def test_house_over_target_limits_discharge_instead_of_covering_everything(self):
        live = {"grid_kw": 3.0, "battery_kw": 0.0, "soc_percent": 80.0}
        rows, soc, _charging = _import_writes(_item(), 1000, live, 16)
        values = _by_addr(rows)
        self.assertEqual(bms_seite._hold_mode, "discharge")
        self.assertEqual(soc, TOU_HOLD_SOC)
        self.assertEqual(values[0x0080], 0)
        # Drosselung über die Programmleistung, 0x006D bleibt für den Notstrom offen.
        self.assertEqual(values[0x006D], MAX_DISCHARGE_AMPS)
        self.assertEqual(bms_seite._tou_throttle_w, 2000)

    def test_throttle_reaches_program_power_rows(self):
        live = {"grid_kw": 3.0, "battery_kw": -0.5, "soc_percent": 80.0}
        _import_writes(_item(), 1000, live, 16)
        power = bms_seite._tou_throttle_w
        self.assertEqual(power, 2500)
        values = _by_addr(_tou_program_writes(_item(), 20, 0, with_power=True, power_w=power))
        for index in range(6):
            self.assertEqual(values[0x009A + index], 2500)

    def test_small_throttle_changes_do_not_rewrite_program_power(self):
        _import_writes(_item(), 1000, {"grid_kw": 3.0, "battery_kw": 0.0, "soc_percent": 80.0}, 16)
        self.assertEqual(bms_seite._tou_throttle_w, 2000)
        _import_writes(_item(), 1000, {"grid_kw": 3.03, "battery_kw": 0.0, "soc_percent": 80.0}, 16)
        self.assertEqual(bms_seite._tou_throttle_w, 2000)
        _import_writes(_item(), 1000, {"grid_kw": 3.08, "battery_kw": 0.0, "soc_percent": 80.0}, 16)
        self.assertEqual(bms_seite._tou_throttle_w, 2080)

    def test_legacy_switch_limits_discharge_via_0x006d(self):
        live = {"grid_kw": 3.0, "battery_kw": 0.0, "soc_percent": 80.0}
        settings = {"discharge_throttle_via_tou": False}
        rows, _soc, _charging = _import_writes(_item(), 1000, live, 16, settings=settings)
        values = _by_addr(rows)
        self.assertLess(values[0x006D], MAX_DISCHARGE_AMPS)
        self.assertGreater(values[0x006D], 0)
        self.assertIsNone(bms_seite._tou_throttle_w)

    def test_charge_mode_clears_program_throttle(self):
        _import_writes(_item(), 1000, {"grid_kw": 3.0, "battery_kw": 0.0, "soc_percent": 80.0}, 16)
        self.assertIsNotNone(bms_seite._tou_throttle_w)
        _import_writes(_item(), 1000, {"grid_kw": 0.0, "battery_kw": -0.4, "soc_percent": 80.0}, 16)
        self.assertEqual(bms_seite._hold_mode, "charge")
        self.assertIsNone(bms_seite._tou_throttle_w)

    def test_discharge_mode_returns_to_charge_when_house_drops(self):
        _import_writes(_item(), 1000, {"grid_kw": 3.0, "battery_kw": 0.0, "soc_percent": 80.0}, 16)
        _import_writes(_item(), 1000, {"grid_kw": 0.0, "battery_kw": -0.4, "soc_percent": 80.0}, 16)
        self.assertEqual(bms_seite._hold_mode, "charge")

    def test_peak_enable_only_adds_bit_4(self):
        bms_seite._last_peak_flags = None
        bms_seite._confirmed.pop(0x00B2, None)
        self.assertEqual(_peak_enable_row(_item(), 11002), [])
        self.assertEqual(_by_addr(_peak_enable_row(_item(), 0x2AEA))[0x00B2], 0x2AFA)
        # Ohne vollständige Maske kein Schreiben: ein nacktes Bit 4 würde andere Schalter löschen.
        self.assertEqual(_peak_enable_row(_item(), None), [])
        bms_seite._last_peak_flags = 0x2AEA
        kept = _by_addr(_peak_enable_row(_item(), None))[0x00B2]
        mask = 1 << bms_seite.GRID_PEAK_ENABLE_BIT
        self.assertEqual(kept, 0x2AEA | mask)
        self.assertEqual(kept & ~mask, 0x2AEA & ~mask)
        bms_seite._last_peak_flags = None
        self.assertEqual(_peak_enable_row(_item(), None, enabled=False), [])

    def test_hold_deadband_scales_for_low_targets(self):
        self.assertEqual(_hold_deadband_w(0.2), 60)
        self.assertEqual(_hold_deadband_w(2.0), 250)

    def test_peak_cap_field_does_not_cap_the_target(self):
        self.assertEqual(simulate(0.5, 0.1, 6.0, 2.0)["target_grid_kw"], 6.0)

    def test_margareta_grid_over_target_does_not_hold_or_write_76a(self):
        """Netz 5,1 kW bei Soll 1,33 kW: nicht 76 A und nicht halten."""
        live = {
            "grid_kw": 5.1,
            "battery_kw": 3.8,
            "load_kw": 0.96,
            "pv_kw": 0.0,
            "soc_percent": 81.0,
        }
        plan = simulate(5.1, 3.8, 1.33, 1.33)
        self.assertNotEqual(plan["action"], "halten")
        rows, _soc, _charging = _import_writes(_item(), 1330, live, 16)
        values = _by_addr(rows)
        self.assertEqual(values[0x00BF], 1330)
        self.assertLess(values[0x0080], 76)
        self.assertLessEqual(values[0x0080] * bms_seite.PACK_VOLT, 1330)
        if values[0x0080] == 0:
            self.assertEqual(values[0x0082], 0)
        else:
            self.assertEqual(values[0x0082], 1)

    def test_lukas_hold_stays_possible_when_grid_matches_target(self):
        """Soll 2,9 kW, Netz 2,85 kW, Batterie nahe 0: Halten bleibt möglich."""
        plan = simulate(2.85, 0.0, 2.9, 2.9)
        self.assertEqual(plan["action"], "halten")
        live = {"grid_kw": 2.85, "battery_kw": 0.0, "load_kw": 2.9, "soc_percent": 70.0}
        rows, _soc, _charging = _import_writes(_item(), 2900, live, 16)
        values = _by_addr(rows)
        self.assertEqual(values[0x00BF], 2900)
        self.assertEqual(bms_seite._hold_mode, "charge")
        self.assertEqual(values[0x0082], 1)

    def test_grid_under_target_may_charge_only_up_to_the_target(self):
        """Netz 0,9 kW bei Soll 1,33 kW: Laden bleibt erlaubt, aber nicht über den Soll."""
        live = {"grid_kw": 0.9, "battery_kw": 0.0, "load_kw": 0.9, "soc_percent": 60.0}
        rows, _soc, _charging = _import_writes(_item(), 1330, live, 16)
        values = _by_addr(rows)
        self.assertEqual(values[0x0082], 1)
        self.assertGreater(values[0x0080], 0)
        need = bms_seite._battery_need_w(1330, live)
        self.assertIsNotNone(need)
        self.assertLessEqual(values[0x0080], bms_seite._amps_for(need + bms_seite.CHARGE_RESERVE_W, 240))
        self.assertLess(values[0x0080], 110)

    def test_charge_and_peak_stay_under_electrician_caps(self):
        settings = {
            "install_max_charge_a": 40,
            "install_max_import_w": 2000,
            "install_max_discharge_a": 80,
            "install_max_sell_w": 3000,
        }
        live = {"grid_kw": 0.2, "battery_kw": 0.0, "soc_percent": 50.0}
        rows, _soc, _charging = _import_writes(_item(), 8000, live, 16, settings=settings)
        values = _by_addr(rows)
        self.assertLessEqual(values[0x0080], 40)
        self.assertLessEqual(values[0x00BF], 2000)
        capped = _by_addr(bms_seite._cap_rows([(0x0068, "Zero Export power", 8000)], settings))
        self.assertLessEqual(capped[0x0068], 2000)


class FeedHoldTests(unittest.TestCase):
    def setUp(self):
        _reset_hold(None)

    def test_feed_in_uses_export_first_and_sell_cap(self):
        rows, soc, charging = _feed_writes(_item(), 2000, {"grid_kw": 0.0, "battery_kw": -0.5, "soc_percent": 80.0}, {})
        values = _by_addr(rows)
        self.assertEqual(values[0x008E], WORK_MODE_EXPORT_FIRST)
        self.assertEqual(values[0x0091], 1)
        self.assertEqual(values[0x008F], 2000)
        self.assertEqual(values[0x006C], 240)
        self.assertEqual(values[0x0080], 0)
        self.assertEqual(values[0x0082], 0)
        self.assertGreaterEqual(values[0x006D] * bms_seite.PACK_VOLT, 2500)
        self.assertEqual((soc, charging), (TOU_HOLD_SOC, bms_seite.TOU_SELL_BIT))

    def test_feed_in_switches_peak_shaving_off(self):
        live = {"grid_kw": 0.0, "battery_kw": -0.5, "soc_percent": 80.0}
        rows, _soc, _charging = _feed_writes(_item(), 2000, live, {}, 11002)
        self.assertEqual(_by_addr(rows)[0x00B2], 10986)
        rows, _soc, _charging = _feed_writes(_item(), 2000, live, {}, 10986)
        self.assertNotIn(0x00B2, _by_addr(rows))

    def test_empty_battery_stops_feed_discharge(self):
        rows, _soc, _charging = _feed_writes(_item(), 2000, {"grid_kw": 0.0, "battery_kw": 0.0, "soc_percent": 9.0}, {})
        self.assertEqual(_by_addr(rows)[0x006D], MAX_DISCHARGE_AMPS)
        self.assertEqual(bms_seite._tou_throttle_w, 0)

    def test_negative_setpoint_is_kept_for_export(self):
        """Eingetragene Einspeisung bleibt negativ. Positiver Zukauf bleibt positiv."""
        exporting = {
            "real_mode": True,
            "target_grid_kw": -2.0,
            "planning_hold": False,
            "community_hold": False,
            "exchange_hold": False,
        }
        buying = dict(exporting, target_grid_kw=10.0)
        self.assertEqual(bms_seite.soll_netzbezug_kw(exporting, planning_on=False), -2.0)
        self.assertEqual(bms_seite.soll_netzbezug_kw(buying, planning_on=False), 10.0)
        quiet = dict(exporting, real_mode=False)
        self.assertEqual(bms_seite.soll_netzbezug_kw(quiet, planning_on=False), 0.0)

    def test_commanded_export_is_not_rewritten_as_charge(self):
        """Zähler schon negativ und Soll −2 kW: Exportgrenze 2000 W, kein Lade-Soll."""
        captured = {}

        def send(_settings, _serial, writes, _raw):
            captured["writes"] = list(writes)
            for address, _name, value in writes:
                bms_seite._confirmed[int(address)] = int(value)
            return {"command_sent": True, "write_text": "Geschrieben und zurückgelesen: ok."}

        settings = {
            "inverter": "deye_hybrid",
            "real_mode": True,
            "manual_off": False,
            "surplus_charge_hold": True,
            "surplus_charge_kw": 0.4,
            "program_soc": [15] * 6,
            "modbus_host": "192.168.1.176",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "known_entry_ids": [],
            "install_max_discharge_a": 240,
            "install_max_sell_w": 13180,
            "install_solar_sell": 1,
        }
        live = {
            "soc_percent": 60.0,
            "grid_kw": -0.4,
            "battery_kw": -1.0,
            "load_kw": 1.0,
            "sampled_at": time.time(),
        }
        link = {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3", "serial": 5}

        def remember(updates):
            settings.update(updates)
            return dict(settings)

        bms_seite._confirmed.clear()
        with mock.patch("bms_handoff.register_writes_allowed", return_value=True), mock.patch.object(
            bms_seite, "resolve_ha_link", return_value=link
        ), mock.patch.object(bms_seite, "_read_peak_flags", return_value=0), mock.patch.object(
            bms_seite, "read_holding", return_value=0
        ), mock.patch.object(bms_seite, "_send_verified", side_effect=send), mock.patch.object(
            bms_seite, "save_settings", side_effect=remember
        ), mock.patch.object(bms_seite, "_persist_release_flag"):
            result = bms_seite.apply_write(settings, {"target_grid_kw": -2.0}, live)
        values = _by_addr(captured["writes"])
        self.assertEqual(values[0x008F], 2000)
        self.assertEqual(values[0x008E], WORK_MODE_EXPORT_FIRST)
        self.assertEqual(values[0x0091], 1)
        self.assertEqual(values[0x00AC], bms_seite.TOU_SELL_BIT)
        self.assertFalse(settings.get("surplus_charge_hold"))
        self.assertTrue(result["command_sent"])

    def test_planned_import_at_zero_grid_writes_despite_latched_surplus(self):
        """0,46 kW Zukauf bei Netz 0: Kappung und Netzladen, kein hängender Lade-Soll."""
        captured = {}

        def send(_settings, _serial, writes, _raw):
            captured["writes"] = list(writes)
            for address, _name, value in writes:
                bms_seite._confirmed[int(address)] = int(value)
            return {"command_sent": True, "write_text": "Geschrieben und zurückgelesen: ok."}

        settings = {
            "inverter": "deye_hybrid",
            "real_mode": True,
            "manual_off": False,
            "planning_hold": True,
            "surplus_charge_hold": True,
            "surplus_charge_kw": 3.8,
            "target_grid_kw": 0.46,
            "program_soc": [15] * 6,
            "program_power": [12000] * 6,
            "program_charging": [1] * 6,
            "program_time": [100, 500, 900, 1300, 1700, 2100],
            "modbus_host": "192.168.1.176",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "known_entry_ids": [],
            "install_max_charge_a": 240,
            "install_max_discharge_a": 240,
            "install_max_sell_w": 13180,
            "install_solar_sell": 1,
            "idle_grid_w": 20,
            "release_pending": True,
        }
        live = {
            "soc_percent": 60.0,
            "grid_kw": 0.0,
            "battery_kw": -0.4,
            "load_kw": 0.4,
            "sampled_at": time.time(),
        }
        link = {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3", "serial": 5}

        def remember(updates):
            settings.update(updates)
            return dict(settings)

        bms_seite._confirmed.clear()
        _reset_hold(None)
        with mock.patch("bms_handoff.register_writes_allowed", return_value=True), mock.patch.object(
            bms_seite, "resolve_ha_link", return_value=link
        ), mock.patch.object(bms_seite, "_read_peak_flags", return_value=0), mock.patch.object(
            bms_seite, "read_holding", return_value=0
        ), mock.patch.object(bms_seite, "_send_verified", side_effect=send), mock.patch.object(
            bms_seite, "save_settings", side_effect=remember
        ), mock.patch.object(bms_seite, "_persist_release_flag"):
            result = bms_seite.apply_write(settings, {"target_grid_kw": 0.46}, live)
        values = _by_addr(captured["writes"])
        self.assertEqual(values[0x00BF], 460)
        self.assertEqual(values[0x0082], 1)
        self.assertGreater(values[0x0080], 0)
        self.assertFalse(settings.get("surplus_charge_hold"))
        self.assertNotIn("Lade-Soll", result.get("write_text") or "")
        self.assertTrue(result["command_sent"])

        live["grid_kw"] = -0.1
        captured.clear()
        _reset_hold(None)
        settings["surplus_charge_hold"] = True
        settings["surplus_charge_kw"] = 3.8
        with mock.patch("bms_handoff.register_writes_allowed", return_value=True), mock.patch.object(
            bms_seite, "resolve_ha_link", return_value=link
        ), mock.patch.object(bms_seite, "_read_peak_flags", return_value=0), mock.patch.object(
            bms_seite, "read_holding", return_value=0
        ), mock.patch.object(bms_seite, "_send_verified", side_effect=send), mock.patch.object(
            bms_seite, "save_settings", side_effect=remember
        ), mock.patch.object(bms_seite, "_persist_release_flag"):
            near_zero = bms_seite.apply_write(settings, {"target_grid_kw": 0.46}, live)
        near = _by_addr(captured["writes"])
        self.assertEqual(near[0x00BF], 460)
        self.assertEqual(near[0x0082], 1)
        self.assertNotIn("Lade-Soll", near_zero.get("write_text") or "")

    def test_small_import_at_zero_grid_is_collapsed(self):
        self.assertTrue(bms_seite._grid_collapsed_under_target(460, {"grid_kw": 0.0}))
        self.assertTrue(bms_seite._grid_collapsed_under_target(460, {"grid_kw": -0.1}))
        self.assertFalse(bms_seite._grid_collapsed_under_target(460, {"grid_kw": 0.4}))
        self.assertFalse(bms_seite._grid_collapsed_under_target(150, {"grid_kw": 0.0}))

    def test_finished_tick_is_not_a_stall(self):
        bms_seite._tick_began = 10.0
        bms_seite._tick_finished = 12.0
        self.assertFalse(bms_seite._writer_tick_stalled(50.0))
        bms_seite._tick_began = 10.0
        bms_seite._tick_finished = 0.0
        self.assertFalse(bms_seite._writer_tick_stalled(20.0))
        self.assertTrue(bms_seite._writer_tick_stalled(60.0))
        bms_seite._tick_began = 0.0
        bms_seite._tick_finished = 0.0

    def _purchase_settings(self, kw=0.36):
        return {
            "inverter": "deye_hybrid",
            "real_mode": True,
            "manual_off": False,
            "planning_hold": True,
            "surplus_charge_hold": True,
            "surplus_charge_kw": 1.1,
            "target_grid_kw": kw,
            "program_soc": [15] * 6,
            "program_power": [12000] * 6,
            "program_charging": [1] * 6,
            "program_time": [100, 500, 900, 1300, 1700, 2100],
            "modbus_host": "192.168.1.176",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "known_entry_ids": [],
            "install_max_charge_a": 240,
            "install_max_discharge_a": 240,
            "install_max_sell_w": 13180,
            "install_solar_sell": 1,
            "idle_grid_w": 20,
            "release_pending": True,
        }

    def _run_purchase(self, settings, live, plan_kw):
        captured = {}

        def send(_settings, _serial, writes, _raw):
            captured["writes"] = list(writes)
            for address, _name, value in writes:
                bms_seite._confirmed[int(address)] = int(value)
            return {"command_sent": True, "write_text": "Geschrieben und zurückgelesen: ok."}

        def remember(updates):
            settings.update(updates)
            return dict(settings)

        link = {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3", "serial": 5}
        with mock.patch("bms_handoff.register_writes_allowed", return_value=True), mock.patch.object(
            bms_seite, "resolve_ha_link", return_value=link
        ), mock.patch.object(bms_seite, "_read_peak_flags", return_value=0), mock.patch.object(
            bms_seite, "read_holding", return_value=0
        ), mock.patch.object(bms_seite, "_send_verified", side_effect=send), mock.patch.object(
            bms_seite, "save_settings", side_effect=remember
        ), mock.patch.object(bms_seite, "_persist_release_flag"):
            result = bms_seite.apply_write(settings, {"target_grid_kw": plan_kw}, live)
        return _by_addr(captured.get("writes") or []), result

    def test_export_around_one_kilowatt_keeps_the_purchase(self):
        """−0,8 bis −1,3 kW Einspeisung kippt einen geplanten Zukauf nicht in den Lade-Soll."""
        settings = self._purchase_settings(0.36)
        live = {
            "soc_percent": 40.0,
            "grid_kw": -1.1,
            "battery_kw": 2.0,
            "load_kw": 0.8,
            "sampled_at": time.time(),
        }
        bms_seite._confirmed.clear()
        bms_seite._peak_trim_w = 180
        _reset_hold(None)
        values, result = self._run_purchase(settings, live, 0.36)
        self.assertEqual(values[0x00BF], 360)
        self.assertEqual(values[0x0082], 1)
        self.assertNotIn("Lade-Soll", result.get("write_text") or "")
        self.assertFalse(settings.get("surplus_charge_hold"))
        self.assertTrue(result["command_sent"])

        live["grid_kw"] = 0.0
        bms_seite._peak_trim_w = 177
        _reset_hold(360)
        values, again = self._run_purchase(settings, live, 0.36)
        self.assertEqual(values.get(0x00BF, 360), 360)
        self.assertNotIn("Lade-Soll", again.get("write_text") or "")
        self.assertNotEqual(values.get(0x00BF), 537)

    def test_missing_soc_keeps_the_status_green(self):
        """Kurzer fehlender Ladestand graut den Zukauf nicht aus und schreibt nichts um."""
        settings = self._purchase_settings(0.36)
        live = {"grid_kw": -0.9, "battery_kw": 1.0, "sampled_at": time.time()}

        def remember(updates):
            settings.update(updates)
            return dict(settings)

        with mock.patch.object(
            bms_seite, "_send_verified", side_effect=AssertionError("kein Schreiben")
        ), mock.patch.object(
            bms_seite, "_write_surplus_charge", side_effect=AssertionError("kein Lade-Soll")
        ), mock.patch.object(bms_seite, "save_settings", side_effect=remember):
            result = bms_seite.apply_write(settings, {"target_grid_kw": 0.36}, live)
        self.assertTrue(result["command_sent"])
        self.assertIn("Zukauf gehalten", result["write_text"])

    def test_empty_reading_keeps_the_last_good_measurement(self):
        bms_seite._last_good_live = {
            "soc_percent": 41.0,
            "grid_kw": 0.03,
            "pv_kw": 0.4,
            "sampled_at": 1000.0,
        }
        held = bms_seite._hold_missing_measurements(
            {"soc_percent": None, "grid_kw": None, "battery_kw": None, "pv_kw": None},
            now=1030.0,
        )
        self.assertEqual(held["soc_percent"], 41.0)
        self.assertEqual(held["grid_kw"], 0.03)
        self.assertEqual(held["pv_kw"], 0.4)
        self.assertTrue(held["measurement_held"])
        expired = bms_seite._hold_missing_measurements(
            {"soc_percent": None, "grid_kw": None, "pv_kw": None},
            now=1000.0 + bms_seite.MEASUREMENT_HOLD_SEC + 1,
        )
        self.assertIsNone(expired["soc_percent"])
        self.assertIsNone(expired.get("pv_kw"))
        bms_seite._last_good_live = {}

    def test_off_target_export_forgets_a_stale_confirm(self):
        """Zähler auf Bezug, Register noch Lade-Soll: der Merker wird gelöscht."""
        bms_seite._confirmed.clear()
        bms_seite._confirmed[0x008F] = 3000
        bms_seite._confirmed[0x006C] = 240
        writes = [
            (0x006C, "Battery Max Charging Current", 240),
            (0x008E, "Work Mode", 0),
            (0x008F, "Export Surplus Power", 3000),
        ]
        settings = {"modbus_host": "10.0.0.8", "modbus_port": 8899, "modbus_unit": 1}

        def read(_host, _port, _unit, _serial, address):
            return {0x006C: 57, 0x008E: 2, 0x008F: 0}.get(int(address), 0)

        with mock.patch.object(bms_seite, "read_holding", side_effect=read):
            bms_seite._drop_stale_export_confirm(settings, 5, writes, {"grid_kw": 0.8}, -3000)
        self.assertEqual(bms_seite._confirmed, {})

    def test_export_on_target_keeps_the_confirm(self):
        bms_seite._confirmed.clear()
        bms_seite._confirmed[0x008F] = 3000
        with mock.patch.object(bms_seite, "read_holding", side_effect=AssertionError("kein Lesen")):
            bms_seite._drop_stale_export_confirm(
                {"modbus_host": "10.0.0.8", "modbus_port": 8899, "modbus_unit": 1},
                5,
                [(0x008F, "Export Surplus Power", 3000)],
                {"grid_kw": -3.0},
                -3000,
            )
        self.assertEqual(bms_seite._confirmed[0x008F], 3000)

    def test_surplus_charge_stays_off_during_commanded_export(self):
        settings = {"real_mode": True, "manual_off": False, "target_grid_kw": -3.0}
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "_write_surplus_charge", side_effect=AssertionError("Lade-Soll darf den Verkauf nicht überschreiben")
        ):
            result = bms_seite.apply_surplus_charge(3.0)
        self.assertFalse(result["accepted"])
        self.assertIn("Einspeise-Soll", result["message"])

    def test_surplus_charge_stays_off_during_purchase_hold(self):
        """0,33 kW Zukauf: der Lade-Soll darf 0x006C, Netzladen und Programmleistung nicht überschreiben."""
        settings = {"real_mode": True, "manual_off": False, "target_grid_kw": 0.33, "planning_hold": True}
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "save_settings", side_effect=AssertionError("kein Lade-Soll-Merker")
        ), mock.patch.object(
            bms_seite, "_write_surplus_charge", side_effect=AssertionError("Lade-Soll darf den Zukauf nicht überschreiben")
        ):
            result = bms_seite.apply_surplus_charge(1.36)
        self.assertFalse(result["accepted"])
        self.assertIn("Zukauf-Halt", result["message"])

    def test_surplus_charge_allowed_below_planning_threshold(self):
        settings = {"real_mode": True, "manual_off": False, "target_grid_kw": 0.1}
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch(
            "bms_handoff.register_writes_allowed", return_value=True
        ), mock.patch.object(
            bms_seite, "save_settings", return_value=settings
        ), mock.patch.object(
            bms_seite, "_write_surplus_charge", return_value={"accepted": True, "write_text": "ok"}
        ) as write:
            result = bms_seite.apply_surplus_charge(1.0)
        write.assert_called_once()
        self.assertTrue(result["accepted"])

    def test_missed_purchase_forgets_foreign_charge_limit_and_program_power(self):
        """Zähler unter dem Soll, Wechselrichter hat 7 A und 0 W vom Lade-Soll: Merker weg."""
        bms_seite._confirmed.clear()
        bms_seite._confirmed[0x006C] = 240
        bms_seite._confirmed[0x009A] = 12000
        bms_seite._confirmed[0x0082] = 1
        writes = [
            (0x006C, "Battery Max Charging Current", 240),
            (0x009A, "Program 1 Power", 12000),
            (0x0082, "Battery Grid Charging", 1),
        ]
        settings = {"modbus_host": "10.0.0.8", "modbus_port": 8899, "modbus_unit": 1, "program_power": [12000] * 6}

        def read(_host, _port, _unit, _serial, address):
            return {0x006C: 7, 0x009A: 0, 0x0082: 1}.get(int(address), 0)

        with mock.patch.object(bms_seite, "read_holding", side_effect=read), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ):
            bms_seite._drop_stale_import_confirm(settings, 0, writes)
        self.assertEqual(bms_seite._confirmed, {})

    def test_missed_purchase_keeps_confirm_when_registers_match(self):
        bms_seite._confirmed.clear()
        bms_seite._confirmed[0x006C] = 240
        writes = [(0x006C, "Battery Max Charging Current", 240), (0x009A, "Program 1 Power", 12000)]
        settings = {"modbus_host": "10.0.0.8", "modbus_port": 8899, "modbus_unit": 1, "program_power": [12000] * 6}

        def read(_host, _port, _unit, _serial, address):
            return {0x006C: 240, 0x009A: 12000}.get(int(address), 0)

        with mock.patch.object(bms_seite, "read_holding", side_effect=read), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ):
            bms_seite._drop_stale_import_confirm(settings, 0, writes)
        self.assertEqual(bms_seite._confirmed[0x006C], 240)

    def test_collapsed_purchase_keeps_the_needed_charge_current(self):
        """0,33 kW Soll ergibt 9 A. Der Bedarf des Takts (60 A) darf davon nicht überschrieben werden."""
        writes = []
        settings = {"install_max_charge_a": 240}
        bms_seite._append_purchase_hold(writes, _item(), 330, None, settings, replace=True, min_amps=60)
        self.assertEqual(_by_addr(writes)[0x0080], 60)
        writes = []
        bms_seite._append_purchase_hold(writes, _item(), 330, None, settings, replace=True)
        self.assertEqual(_by_addr(writes)[0x0080], bms_seite._grid_charge_amps(330, 240))
        writes = []
        bms_seite._append_purchase_hold(writes, _item(), 330, None, settings, replace=True, min_amps=999)
        self.assertEqual(_by_addr(writes)[0x0080], 240)
        writes = []
        bms_seite._append_purchase_hold(writes, _item(), 2700, None, settings, replace=True, min_amps=28)
        self.assertEqual(_by_addr(writes)[0x0080], 28)
        self.assertLess(_by_addr(writes)[0x0080], 110)

    def test_empty_battery_legacy_switch_writes_zero_amps(self):
        rows, _soc, _charging = _feed_writes(
            _item(),
            2000,
            {"grid_kw": 0.0, "battery_kw": 0.0, "soc_percent": 9.0},
            {"discharge_throttle_via_tou": False},
        )
        self.assertEqual(_by_addr(rows)[0x006D], 0)
        self.assertIsNone(bms_seite._tou_throttle_w)


class ProgramAndReleaseTests(unittest.TestCase):
    def test_covers_export_writes_charge_setpoint_not_electrician_limits(self):
        """Nicht voller Akku und Einspeisung: Lade-Soll, nie 13180 W / 240 A / Solar Sell an."""
        captured = {}

        def send(_settings, _serial, writes, _raw):
            captured["writes"] = list(writes)
            for address, _name, value in writes:
                bms_seite._confirmed[int(address)] = int(value)
            return {"command_sent": True, "write_text": "Geschrieben und zurückgelesen: ok."}

        settings = {
            "inverter": "deye_hybrid",
            "real_mode": False,
            "manual_off": False,
            "surplus_charge_hold": False,
            "surplus_charge_kw": 0.0,
            "modbus_host": "192.168.1.176",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "known_entry_ids": [],
            "install_max_charge_a": 240,
            "install_max_discharge_a": 240,
            "install_max_sell_w": 13180,
            "install_solar_sell": 1,
        }
        live = {"soc_percent": 50.0, "grid_kw": -4.2, "battery_kw": 1.0, "sampled_at": time.time()}
        link = {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3", "serial": 5}
        bms_seite._confirmed.clear()
        with mock.patch.object(bms_seite, "resolve_ha_link", return_value=link), mock.patch.object(
            bms_seite, "_send_verified", side_effect=send
        ), mock.patch.object(bms_seite, "save_settings", side_effect=lambda updates: {**settings, **updates}), mock.patch.object(
            bms_seite, "_release_writes", side_effect=AssertionError("Elektrikerwerte dürfen nicht darüber geschrieben werden")
        ):
            result = bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
        values = _by_addr(captured["writes"])
        self.assertNotIn(13180, values.values())
        self.assertEqual(values[0x008F], 0)
        self.assertEqual(values[0x006D], 240)
        self.assertEqual(values[0x009A], 0)
        self.assertEqual(values[0x0091], 0)
        self.assertGreater(values[0x006C], 0)
        self.assertTrue(result["accepted"])
        self.assertTrue(
            bms_seite._surplus_accepted(
                {"max_export_w": "0", "max_discharge_a": "240", "solar_sell": "off"}, settings
            )
        )
        self.assertTrue(
            bms_seite._surplus_accepted(
                {"max_export_w": "0", "max_discharge_a": "0", "solar_sell": "off"},
                {"discharge_throttle_via_tou": False},
            )
        )

    def test_tou_program_rows(self):
        values = _by_addr(_tou_program_writes(_item(), 100, 1, with_power=True))
        self.assertEqual(values[0x00A6], 100)
        self.assertEqual(values[0x00AB], 100)
        self.assertEqual(values[0x009A], TOU_HOLD_POWER_W)
        self.assertEqual(values[0x00AC], 1)
        self.assertEqual(values[0x00B1], 1)

    def test_release_sets_zero_export_to_20_never_zero(self):
        values = _by_addr(_release_writes(_item()))
        self.assertEqual(values[0x0068], ZERO_EXPORT_IDLE_W)
        self.assertEqual(ZERO_EXPORT_IDLE_W, 20)
        self.assertEqual(values[0x008E], WORK_MODE_ZERO_EXPORT_CT)
        self.assertEqual(values[0x008D], ENERGY_PATTERN_LOAD_FIRST)
        self.assertNotIn(0x00A6, values)
        self.assertNotIn(0x00AC, values)
        self.assertNotIn(0x009A, values)
        self.assertEqual(values[0x0080], 0)
        self.assertEqual(values[0x0082], 0)
        self.assertEqual(values[0x00BF], 8000)
        self.assertEqual(values[0x0091], 1)
        self.assertEqual(values[0x0084], 0)
        self.assertEqual(values[0x008F], 13180)
        self.assertEqual(values[0x00E9], 800)
        self.assertEqual(values[0x006C], 240)
        self.assertEqual(values[0x006D], 240)
        self.assertEqual(values[0x0073], 9)

    def test_release_uses_configured_idle_state(self):
        values = _by_addr(
            _release_writes(
                _item(),
                {
                    "idle_grid_w": 35,
                    "idle_work_mode": WORK_MODE_EXPORT_FIRST,
                    "idle_energy_pattern": 0,
                    "idle_peak_w": 5000,
                    "idle_tou_soc": 40,
                    "idle_tou_charging": 0,
                    "idle_tou_power_w": 2000,
                    "install_max_discharge_a": 150,
                    "install_max_import_w": 6000,
                },
            )
        )
        self.assertEqual(values[0x0068], 35)
        self.assertEqual(values[0x008E], WORK_MODE_EXPORT_FIRST)
        self.assertEqual(values[0x00BF], 5000)
        self.assertEqual(values[0x00E9], 600)
        self.assertEqual(values[0x006D], 150)
        self.assertNotIn(0x00A6, values)
        self.assertNotIn(0x00AC, values)
        self.assertNotIn(0x009F, values)

    def test_release_restores_saved_program_instead_of_tou_hold(self):
        values = _by_addr(
            _release_writes(
                _item(),
                {
                    "program_soc": [35, 35, 35, 35, 35, 28],
                    "program_power": [1500, 1500, 1500, 1500, 1500, 1500],
                    "program_charging": [0, 0, 0, 0, 0, 0],
                    "idle_tou_soc": 40,
                },
            )
        )
        self.assertEqual(values[0x00A6], 35)
        self.assertEqual(values[0x00AB], 28)
        self.assertEqual(values[0x009F], 1500)
        self.assertEqual(values[0x00AC], 0)
        self.assertNotEqual(values[0x00A6], 40)
        self.assertNotEqual(values[0x00A6], TOU_HOLD_SOC)

    def test_release_clears_micro_export_cutoff_and_keeps_peak_shaving(self):
        # Bit 0 gesetzt, Bit 4 aus: Abschaltung aus, Kappung an -> nur Bit 4.
        rows = bms_seite._release_flag_row(_item(), 0x0001)
        self.assertEqual(_by_addr(rows)[0x00B2], 1 << bms_seite.GRID_PEAK_ENABLE_BIT)
        self.assertEqual(bms_seite._release_flag_row(_item(), 1 << bms_seite.GRID_PEAK_ENABLE_BIT), [])
        self.assertEqual(bms_seite._release_flag_row(_item(), None), [])

    def test_solarman_wait_timeout_is_one_missing_reply(self):
        sock = mock.Mock()
        sock.recv.side_effect = TimeoutError("timed out")
        modbus = bms_seite._modbus_read_request(1, 0x006C, 2)
        with self.assertRaises(OSError) as caught:
            bms_seite._solarman_exchange(
                "127.0.0.1", 8899, 1, modbus, bms_seite._accept_read(1, 2), sock=sock
            )
        self.assertEqual(str(caught.exception), "keine passende Logger-Antwort")
        sock.recv.assert_called_once()

    def test_reply_after_a_stray_frame_start_is_still_accepted(self):
        """Ein 0xA5 mitten in fremdem Verkehr darf die eigene Antwort nicht verschlucken."""
        sent = {}

        class Sock:
            def sendall(self, data):
                sent["frame"] = data

            def settimeout(self, _timeout):
                return None

            def recv(self, _size):
                if sent.get("done"):
                    raise TimeoutError("timed out")
                sent["done"] = True
                reply = bytearray.fromhex(
                    "a515001015dafb30dac6b002014e8ce403650b000059e216670103020014b84b9815"
                )
                reply[5] = sent["frame"][5]
                reply[-2] = sum(reply[1:-2]) & 0xFF
                # Länge 0x0FFF wäre über 600 und hat früher den Rest der Wartezeit blockiert.
                return bytes.fromhex("a5ff0f") + bytes(reply)

            def close(self):
                return None

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with mock.patch.object(bms_seite, "_unicast_discover", return_value=None), mock.patch(
            "bms_seite.socket.create_connection", return_value=Sock()
        ):
            words = bms_seite.read_solarman_span("10.2.2.8", 8899, 1, 818181, 0x0068, 1)
        self.assertEqual(words, [20])

    def test_reread_uses_the_logger_announced_at_that_ip(self):
        """Nicht die feste Nummer aus einem anderen Netz, sondern die des Loggers an der IP."""
        other_host = "10.8.0.20"
        other_serial = 555001
        sent = {}

        class Sock:
            def sendall(self, data):
                sent["frame"] = data

            def settimeout(self, _timeout):
                return None

            def recv(self, _size):
                if sent.get("done"):
                    raise TimeoutError("timed out")
                sent["done"] = True
                reply = bytearray.fromhex(
                    "a515001015dafb30dac6b002014e8ce403650b000059e216670103020014b84b9815"
                )
                reply[5] = sent["frame"][5]
                reply[-2] = sum(reply[1:-2]) & 0xFF
                return bytes(reply)

            def close(self):
                return None

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        bms_seite._logger_serial_cache.clear()
        discovered = {
            "ip": other_host,
            "mac": "aa:bb:cc:dd:ee:11",
            "serial": other_serial,
            "port": 8899,
        }
        with mock.patch.object(bms_seite, "_unicast_discover", return_value=discovered), mock.patch(
            "bms_seite.socket.create_connection", return_value=Sock()
        ):
            words = bms_seite.read_solarman_span(other_host, 8899, 1, 2405169065, 0x0068, 1)
        self.assertEqual(words, [20])
        packed = struct.unpack_from("<I", sent["frame"], 7)[0]
        self.assertEqual(packed, other_serial)
        self.assertNotEqual(packed, 2965822000)
        self.assertNotEqual(packed, 2405169065)

    def test_span_retries_when_the_first_socket_stays_silent(self):
        """Ein stiller erster Versuch wird auf einer neuen Verbindung wiederholt. Andere IP, andere Nummer."""
        host = "10.9.9.40"
        serial = 777001
        sockets = []

        class Sock:
            def __init__(self, answer: bool):
                self.answer = answer
                self.sent = b""
                self.used = False

            def sendall(self, data):
                self.sent += data

            def settimeout(self, _timeout):
                return None

            def recv(self, _size):
                if not self.answer or self.used:
                    raise TimeoutError("timed out")
                self.used = True
                reply = bytearray.fromhex(
                    "a515001015dafb30dac6b002014e8ce403650b000059e216670103020014b84b9815"
                )
                reply[5] = self.sent[5]
                reply[-2] = sum(reply[1:-2]) & 0xFF
                return bytes(reply)

            def close(self):
                return None

        def connect(*_args, **_kwargs):
            sock = Sock(answer=True)
            sockets.append(sock)
            return sock

        link = bms_seite._LoggerRead(Sock(answer=False), host, 8899, 1, serial)
        with mock.patch("bms_seite.socket.create_connection", side_effect=connect):
            words = link.read_span(0x0068, 1, attempts=2, timeout=0.2)
        self.assertEqual(words, [20])
        self.assertEqual(len(sockets), 1)
        self.assertEqual(link.host, host)
        self.assertEqual(link.serial, serial)

    def test_capture_reads_whichever_inverter_is_configured(self):
        other_host = "10.4.4.12"
        other_serial = 424242
        settings = {
            "modbus_host": other_host,
            "modbus_port": 8899,
            "modbus_unit": 1,
            "logger_ip": other_host,
            "logger_serial": 2965822000,
            "inverter": "deye_hybrid",
            "real_mode": True,
            "known_entry_ids": [],
            "tracked_inverters": [{"ip": other_host, "serial": 2965822000, "control": True}],
        }
        seen = {}

        class Link:
            def __init__(self, _sock, host, _port, _unit, serial):
                seen["host"] = host
                seen["serial"] = serial

            def close(self):
                return None

            def read_span(self, address, count):
                return [1] * count

        bms_seite._logger_serial_cache.clear()
        discovered = {"ip": other_host, "mac": "aa:bb:cc:dd:ee:22", "serial": other_serial, "port": 8899}
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "_unicast_discover", return_value=discovered
        ), mock.patch.object(
            bms_seite, "resolve_ha_link", return_value={"serial": 2405169065, "host": other_host}
        ), mock.patch.object(
            bms_seite._LoggerRead, "connect", side_effect=lambda *_args, **_kwargs: Link(None, other_host, 8899, 1, other_serial)
        ) as connect, mock.patch.object(bms_seite, "save_settings") as save:
            # connect is mocked, so assert the serial capture would pass in.
            result = bms_seite.capture_install_from_inverter()
        self.assertTrue(result["ok"], result.get("message"))
        save.assert_not_called()
        connect.assert_called_once()
        self.assertEqual(connect.call_args.args[1], other_serial)
        self.assertNotEqual(connect.call_args.args[1], 2965822000)
        self.assertEqual(result["settings"]["install_captured_serial"], other_serial)

    def test_readback_reports_a_mismatch(self):
        self.assertIsNone(bms_seite.readback_diff(0x0091, "Solar Sell", 0, 0))
        text = bms_seite.readback_diff(0x0091, "Solar Sell", 0, 1)
        self.assertIn("Solar Sell", text)
        self.assertIn("gelesen 1", text)

    def test_normalbetrieb_drift_detects_solar_sell_mismatch_and_peak(self):
        # Elektriker-Soll an: "on" passt, "off" driftet. Exportgrenze und Entladestrom ebenso.
        matching = {"solar_sell": "on", "max_export_w": "13180", "max_discharge_a": "240"}
        with mock.patch(
            "bms_seite.read_register_state",
            return_value={"solar_sell": "off", "max_export_w": "13180", "max_discharge_a": "240"},
        ):
            self.assertTrue(
                bms_seite._normalbetrieb_drift({"install_max_sell_w": 13180, "install_max_discharge_a": 240, "install_solar_sell": 1})
            )
        with mock.patch("bms_seite.read_register_state", return_value=matching):
            self.assertFalse(
                bms_seite._normalbetrieb_drift({"install_max_sell_w": 13180, "install_max_discharge_a": 240, "install_solar_sell": 1})
            )
        with mock.patch(
            "bms_seite.read_register_state",
            return_value={"solar_sell": "on", "max_export_w": "12000", "max_discharge_a": "240"},
        ):
            self.assertTrue(
                bms_seite._normalbetrieb_drift({"install_max_sell_w": 13180, "install_max_discharge_a": 240, "install_solar_sell": 1})
            )
        with mock.patch(
            "bms_seite.read_register_state",
            return_value={"solar_sell": "off", "max_export_w": "13180", "max_discharge_a": "240"},
        ):
            self.assertFalse(
                bms_seite._normalbetrieb_drift({"install_max_sell_w": 13180, "install_max_discharge_a": 240, "install_solar_sell": 0})
            )

    def test_surplus_charge_rows_close_export_and_keep_charge_amps(self):
        rows = bms_seite.surplus_charge_rows(_item(), {"install_max_charge_a": 240}, 4.2)
        values = _by_addr(rows)
        self.assertEqual(values[0x008F], 0)
        self.assertEqual(values[0x006D], 240)
        for index in range(6):
            self.assertEqual(values[0x009A + index], 0)
        self.assertEqual(values[0x0091], 0)
        self.assertGreater(values[0x006C], 0)
        self.assertEqual(values[0x0082], 0)

    def test_surplus_charge_rows_legacy_switch_holds_with_zero_amps(self):
        settings = {"install_max_charge_a": 240, "discharge_throttle_via_tou": False}
        values = _by_addr(bms_seite.surplus_charge_rows(_item(), settings, 4.2))
        self.assertEqual(values[0x006D], 0)
        self.assertNotIn(0x009A, values)

    def test_read_register_state_uses_direct_cache_not_home_assistant(self):
        cached = {
            "max_export_w": "0",
            "max_discharge_a": "0",
            "solar_sell": "off",
            "source": "direct",
        }
        with mock.patch.dict(bms_seite._direct_registers, cached, clear=True), mock.patch(
            "bms_seite._read_register_state_ha",
            side_effect=AssertionError("Home Assistant darf nicht gefragt werden"),
        ):
            got = bms_seite.read_register_state()
        self.assertEqual(got["max_export_w"], "0")
        self.assertEqual(got["solar_sell"], "off")
        self.assertEqual(got["source"], "direct")

    def test_saved_soc_below_20_is_kept_and_written_back(self):
        self.assertEqual(bms_seite._idle_tou_soc({"idle_tou_soc": 13}), 13)
        values = _by_addr(
            _release_writes(
                _item(),
                {
                    "program_soc": [13, 13, 13, 13, 13, 13],
                    "program_power": [900] * 6,
                    "program_charging": [0] * 6,
                    "install_grid_charge": 1,
                    "install_grid_charge_a": 15,
                    "install_microinverter": 1,
                    "install_time_of_use": 0,
                },
            )
        )
        self.assertEqual(values[0x00A6], 13)
        self.assertEqual(values[0x0080], 15)
        self.assertEqual(values[0x0082], 1)
        self.assertEqual(values[0x0084], 1)
        self.assertEqual(values[0x0092], 0)

    def test_planning_stop_turns_register_writes_off(self):
        settings = {"real_mode": True, "planning_hold": True, "community_hold": False, "exchange_hold": False}
        with mock.patch("energie_steuerung.load_settings", return_value={"algorithmische_planung": False}), mock.patch.object(
            bms_seite, "save_settings", side_effect=lambda updates: {**settings, **updates}
        ) as save:
            result = bms_seite.apply_planning_hold(settings)
        save.assert_called_once_with({"real_mode": False, "planning_hold": False})
        self.assertFalse(result["real_mode"])

    def test_runner_stays_quiet_until_one_planner_is_on(self):
        """Alle drei aus und Schreiben aus: kein Schreiben, der Handwert im Aufruf bleibt unberührt."""
        settings = {"real_mode": False, "target_grid_kw": 3.0, "manual_off": False}
        plan = {"target_grid_kw": 3.0}
        live = {"grid_kw": 1.0, "battery_kw": 0.0, "soc_percent": 70.0}
        off = {
            "algorithmische_planung": False,
            "gemeinschaft_nutzen": False,
            "boersentarif_nutzen": False,
        }
        with mock.patch("energie_steuerung.load_settings", return_value=off), mock.patch.object(
            bms_seite, "apply_write", side_effect=AssertionError("Register dürfen nicht beschrieben werden")
        ):
            result = bms_seite.runner_write(settings, plan, live)
        self.assertFalse(result["command_sent"])
        self.assertIn("bleiben stehen", result["write_text"])
        self.assertEqual(settings["target_grid_kw"], 3.0)
        for flag in ("algorithmische_planung", "gemeinschaft_nutzen", "boersentarif_nutzen"):
            with self.subTest(flag=flag):
                data = dict(off)
                data[flag] = True
                with mock.patch("energie_steuerung.load_settings", return_value=data), mock.patch.object(
                    bms_seite, "apply_write", return_value={"command_sent": True, "write_text": "geschrieben"}
                ) as write:
                    result = bms_seite.runner_write(settings, plan, live)
                write.assert_called_once_with(settings, plan, live)
                self.assertTrue(result["command_sent"])

    def test_manual_bms_target_is_written_with_all_planners_off(self):
        """Ins Register schreiben von Hand an: der eingetragene Zukauf geht ins Register."""
        settings = {"real_mode": True, "target_grid_kw": 10.0, "manual_off": False}
        plan = {"target_grid_kw": 10.0}
        off = {
            "algorithmische_planung": False,
            "gemeinschaft_nutzen": False,
            "boersentarif_nutzen": False,
        }
        with mock.patch("energie_steuerung.load_settings", return_value=off), mock.patch.object(
            bms_seite, "apply_write", return_value={"command_sent": True, "write_text": "geschrieben"}
        ) as write:
            result = bms_seite.runner_write(settings, plan, live=None)
        write.assert_called_once()
        self.assertTrue(result["command_sent"])

    def test_purchase_restores_max_charge_and_lets_import_reach_install_cap(self):
        live = {"grid_kw": 3.0, "battery_kw": -3.2, "soc_percent": 69.0}
        settings = {"install_max_charge_a": 240, "install_max_import_w": 12000}
        rows, _soc, _charging = _import_writes(_item(), 10000, live, 16, settings=settings)
        values = _by_addr(rows)
        self.assertEqual(values[0x006C], 240)
        self.assertEqual(values[0x00BF], 10000)
        self.assertGreater(values[0x00E9], 800)
        self.assertLessEqual(values[0x00E9], 1200)

    def test_release_restores_saved_solar_sell(self):
        values = _by_addr(_release_writes(_item(), {"install_solar_sell": 1}))
        self.assertEqual(values[0x0091], 1)
        values = _by_addr(_release_writes(_item(), {"install_solar_sell": 0}))
        self.assertEqual(values[0x0091], 0)

    def test_import_writes_saved_solar_sell(self):
        rows, _soc, _ch = _import_writes(
            _item(),
            2000,
            {"grid_kw": 0.5, "battery_kw": 0.0, "soc_percent": 80.0},
            16,
            settings={"install_solar_sell": 1},
        )
        self.assertEqual(_by_addr(rows)[0x0091], 1)
        rows, _soc, _ch = _import_writes(
            _item(),
            2000,
            {"grid_kw": 0.5, "battery_kw": 0.0, "soc_percent": 80.0},
            16,
            settings={"install_solar_sell": 0},
        )
        self.assertEqual(_by_addr(rows)[0x0091], 0)

    def test_queue_release_if_drift_sets_pending_once(self):
        bms_seite._last_drift_release = 0.0
        bms_seite._last_drift_check = 0.0
        bms_seite._release_cooldown_until = 0.0
        bms_seite._release_sent = True
        settings = {
            "real_mode": False,
            "release_pending": False,
            "install_max_sell_w": 13180,
            "install_max_discharge_a": 240,
            "install_solar_sell": 1,
        }
        fresh = dict(settings)
        with mock.patch(
            "bms_seite.read_register_state",
            return_value={"solar_sell": "on", "max_export_w": "12000", "max_discharge_a": "240"},
        ), mock.patch.object(bms_seite, "load_settings", return_value=fresh), mock.patch(
            "bms_seite._persist_settings"
        ) as persist:
            self.assertTrue(bms_seite._queue_release_if_drift(settings))
            self.assertTrue(settings["release_pending"])
            self.assertFalse(bms_seite._release_sent)
            persist.assert_called()
            self.assertFalse(bms_seite._queue_release_if_drift(settings))


class SocWindowTests(unittest.TestCase):
    def _settings(self, sock=13):
        return {
            "soc_stop": True,
            "program_soc": [sock] * 6,
            "program_time": [0, 600, 1200, 1800, 2200, 2300],
            "program_power": [1000] * 6,
            "program_charging": [1] * 6,
        }

    def _mixed_settings(self):
        return {
            "soc_stop": True,
            "program_soc": [40, 20, 30, 25, 20, 35],
            "program_time": [0, 600, 1200, 1800, 2200, 2300],
            "program_power": [1000] * 6,
            "program_charging": [1] * 6,
        }

    def test_floor_is_the_lowest_of_the_six_windows(self):
        self.assertEqual(bms_seite._program_soc_floor(self._mixed_settings()), 20)

    def test_stop_limit_is_the_uniform_sock_percent(self):
        settings = self._settings(13)
        afternoon = bms_seite.datetime(2026, 11, 11, 13, 0, tzinfo=bms_seite.TZ)
        self.assertEqual(bms_seite._electrician_soc_limit(settings, afternoon), 13)
        self.assertEqual(bms_seite.sock_soc_status(settings)["sock_soc"], 13)

    def test_mixed_sock_percent_is_rejected_with_message(self):
        settings = self._mixed_settings()
        status = bms_seite.sock_soc_status(settings)
        self.assertFalse(status["ok"])
        self.assertIsNone(status["sock_soc"])
        self.assertIn("denselben Sock%-Wert", status["message"])
        self.assertIsNone(bms_seite._electrician_soc_limit(settings))

    def test_active_slot_follows_the_clock_and_wraps(self):
        settings = self._mixed_settings()
        morning = bms_seite.datetime(2026, 11, 11, 10, 0, tzinfo=bms_seite.TZ)
        afternoon = bms_seite.datetime(2026, 11, 11, 13, 0, tzinfo=bms_seite.TZ)
        after_midnight = bms_seite.datetime(2026, 11, 11, 1, 0, tzinfo=bms_seite.TZ)
        self.assertEqual(bms_seite._active_program_index(settings, morning), 1)
        self.assertEqual(bms_seite._active_program_soc(settings, morning), 20)
        self.assertEqual(bms_seite._active_program_index(settings, afternoon), 2)
        self.assertEqual(bms_seite._active_program_soc(settings, afternoon), 30)
        self.assertEqual(bms_seite._active_program_index(settings, after_midnight), 0)
        later = {"program_time": [600, 800, 1200, 1800, 2200, 2300]}
        self.assertEqual(bms_seite._active_program_index(later, after_midnight), 5)

    def test_equal_start_times_use_the_highest_index(self):
        settings = {"program_time": [0, 0, 0, 0, 0, 0]}
        now = bms_seite.datetime(2026, 11, 11, 15, 0, tzinfo=bms_seite.TZ)
        self.assertEqual(bms_seite._active_program_index(settings, now), 5)

    def test_stop_at_or_below_sock_and_when_soc_is_missing(self):
        settings = self._settings(13)
        self.assertTrue(bms_seite._soc_floor_hit(settings, {"soc_percent": 13}))
        self.assertTrue(bms_seite._soc_floor_hit(settings, {"soc_percent": 10}))
        self.assertFalse(bms_seite._soc_floor_hit(settings, {"soc_percent": 14}))
        self.assertTrue(bms_seite._soc_floor_hit(settings, {"soc_percent": None}))
        self.assertTrue(bms_seite._soc_floor_hit({}, {"soc_percent": 80}))

    def test_resume_needs_soc_above_sock_and_planning(self):
        settings = self._settings(13)
        with mock.patch.object(bms_seite, "_planning_enabled", return_value=True):
            self.assertFalse(bms_seite._resume_ready(settings, {"soc_percent": 13}))
            self.assertTrue(bms_seite._resume_ready(settings, {"soc_percent": 14}))
            self.assertFalse(bms_seite._resume_ready(settings, {"soc_percent": None}))
        with mock.patch.object(bms_seite, "_planning_enabled", return_value=False):
            self.assertFalse(bms_seite._resume_ready(settings, {"soc_percent": 80}))
        stopped = dict(settings)
        stopped["soc_stop"] = False
        with mock.patch.object(bms_seite, "_planning_enabled", return_value=True):
            self.assertFalse(bms_seite._resume_ready(stopped, {"soc_percent": 80}))

    def test_gate_clears_soc_stop_only_above_sock_while_planning_stays_on(self):
        settings = self._settings(13)
        settings["real_mode"] = False
        settings["release_pending"] = False

        def remember(updates):
            merged = dict(settings)
            merged.update(updates)
            return merged

        with mock.patch.object(bms_seite, "_planning_enabled", return_value=True), mock.patch.object(
            bms_seite, "save_settings", side_effect=remember
        ) as save:
            resumed = bms_seite.apply_soc_gate(settings, {"soc_percent": 14})
        self.assertFalse(resumed["soc_stop"])
        save.assert_called_once_with({"soc_stop": False})

        with mock.patch.object(bms_seite, "_planning_enabled", return_value=True), mock.patch.object(
            bms_seite, "save_settings", side_effect=remember
        ) as save:
            held = bms_seite.apply_soc_gate(settings, {"soc_percent": 13})
        self.assertTrue(held["soc_stop"])
        save.assert_not_called()

        with mock.patch.object(bms_seite, "_planning_enabled", return_value=False), mock.patch.object(
            bms_seite, "save_settings", side_effect=remember
        ) as save:
            parked = bms_seite.apply_soc_gate(settings, {"soc_percent": 80})
        self.assertTrue(parked["soc_stop"])
        save.assert_not_called()

    def test_hold_tou_soc_uses_electrician_sock_not_fixed_twenty(self):
        settings = self._settings(13)
        self.assertEqual(bms_seite._bms_hold_tou_soc(settings), 13)
        rows = _tou_program_writes(_item(), 13, 0, with_power=False)
        self.assertEqual(_by_addr(rows)[0x00A6], 13)

    def test_planning_restarts_writes_after_the_soc_stop_lifts(self):
        base = {
            "soc_stop": False,
            "planning_hold": True,
            "real_mode": False,
            "community_hold": False,
            "exchange_hold": False,
            "target_grid_kw": 1.0,
            "program_soc": [20] * 6,
            "program_time": [0, 600, 1200, 1800, 2200, 2300],
        }

        def remember(updates):
            merged = dict(base)
            merged.update(updates)
            return merged

        with mock.patch("energie_steuerung.load_settings", return_value={"algorithmische_planung": True}), mock.patch(
            "grundverbrauch_rechner.recommended_import_kw", return_value=1.2
        ), mock.patch.object(bms_seite, "save_settings", side_effect=remember) as save:
            started = bms_seite.apply_planning_hold(base, {"soc_percent": 21})
        self.assertTrue(started["real_mode"])
        self.assertTrue(started["planning_hold"])
        self.assertEqual(started["target_grid_kw"], 1.2)
        save.assert_called_once()

        blocked = dict(base)
        blocked["soc_stop"] = True
        with mock.patch("energie_steuerung.load_settings", return_value={"algorithmische_planung": True}), mock.patch(
            "grundverbrauch_rechner.recommended_import_kw", return_value=1.2
        ), mock.patch.object(bms_seite, "save_settings", side_effect=remember) as save:
            restarted = bms_seite.apply_planning_hold(blocked, {"soc_percent": 21})
        self.assertFalse(restarted["soc_stop"])
        self.assertTrue(restarted["real_mode"])
        self.assertEqual(restarted["target_grid_kw"], 1.2)
        save.assert_called_once_with(
            {"real_mode": True, "target_grid_kw": 1.2, "planning_hold": True, "soc_stop": False}
        )

        running = dict(base)
        running["real_mode"] = True
        running["target_grid_kw"] = 1.2

        def remember_running(updates):
            merged = dict(running)
            merged.update(updates)
            return merged

        with mock.patch("energie_steuerung.load_settings", return_value={"algorithmische_planung": True}), mock.patch(
            "grundverbrauch_rechner.recommended_import_kw", return_value=1.2
        ), mock.patch.object(bms_seite, "save_settings", side_effect=remember_running) as save:
            stopped = bms_seite.apply_planning_hold(running, {"soc_percent": 19})
        self.assertFalse(stopped["real_mode"])
        self.assertTrue(stopped["soc_stop"])
        save.assert_called_once_with({"real_mode": False, "soc_stop": True})

    def test_autocapture_only_on_a_new_control_serial(self):
        self.assertTrue(bms_seite._should_autocapture(0, 123, {"install_captured": False}))
        self.assertFalse(
            bms_seite._should_autocapture(123, 123, {"install_captured": False, "install_captured_serial": 0})
        )
        self.assertFalse(
            bms_seite._should_autocapture(123, 123, {"install_captured": True, "install_captured_serial": 123})
        )
        self.assertTrue(
            bms_seite._should_autocapture(123, 456, {"install_captured": True, "install_captured_serial": 123})
        )

    def test_missing_sock_values_turn_writes_off(self):
        settings = {
            "real_mode": True,
            "soc_stop": False,
            "release_pending": True,
            "program_soc": [],
            "program_time": [],
            "program_power": [],
            "program_charging": [],
        }

        def remember(updates):
            merged = dict(settings)
            merged.update(updates)
            return merged

        with mock.patch.object(bms_seite, "save_settings", side_effect=remember) as save:
            stopped = bms_seite.apply_soc_gate(settings, {"soc_percent": 55})
        self.assertFalse(stopped["real_mode"])
        self.assertTrue(stopped["soc_stop"])
        save.assert_called_once_with({"real_mode": False, "soc_stop": True})

    def test_missing_soc_does_not_uncheck_or_latch(self):
        settings = self._settings()
        settings["real_mode"] = True
        settings["soc_stop"] = False
        settings["release_pending"] = False
        with mock.patch.object(bms_seite, "save_settings") as save:
            kept = bms_seite.apply_soc_gate(settings, {"soc_percent": None})
        self.assertTrue(kept["real_mode"])
        self.assertFalse(kept["soc_stop"])
        save.assert_not_called()

    def test_real_window_still_turns_the_checkbox_off(self):
        settings = self._settings(13)
        settings["real_mode"] = True
        settings["soc_stop"] = False
        settings["release_pending"] = False

        def remember(updates):
            merged = dict(settings)
            merged.update(updates)
            return merged

        with mock.patch.object(bms_seite, "save_settings", side_effect=remember) as save:
            stopped = bms_seite.apply_soc_gate(settings, {"soc_percent": 13})
        self.assertFalse(stopped["real_mode"])
        self.assertTrue(stopped["soc_stop"])
        save.assert_called_once_with({"real_mode": False, "soc_stop": True})

    def test_release_pending_does_not_block_resume_above_the_sock(self):
        settings = self._settings(13)
        settings["real_mode"] = True
        settings["soc_stop"] = True
        settings["release_pending"] = True

        def remember(updates):
            merged = dict(settings)
            merged.update(updates)
            return merged

        with mock.patch.object(bms_seite, "_planning_enabled", return_value=True), mock.patch.object(
            bms_seite, "save_settings", side_effect=remember
        ) as save:
            resumed = bms_seite.apply_soc_gate(settings, {"soc_percent": 14})
        self.assertTrue(resumed["real_mode"])
        self.assertFalse(resumed["soc_stop"])
        save.assert_called_once_with({"soc_stop": False})

    def test_enabling_with_invalid_sock_keeps_writes_off(self):
        data = bms_seite.default_settings()
        data["real_mode"] = False
        data["soc_stop"] = True
        data["modbus_host"] = ""
        data["program_soc"] = []
        with mock.patch.object(bms_seite, "load_settings", return_value=data), mock.patch.object(
            bms_seite, "_persist_settings"
        ) as persist, mock.patch.object(bms_seite, "_apply_ha_link", side_effect=lambda item: item), mock.patch.object(
            bms_seite, "_live_soc", return_value=40.0
        ):
            saved = bms_seite.save_settings({"real_mode": True})
        self.assertFalse(saved["real_mode"])
        self.assertTrue(saved["soc_stop"])
        persist.assert_called_once()


class InstallAutocaptureTests(unittest.TestCase):
    def setUp(self):
        bms_seite._reset_install_autocapture()

    def _programs(self):
        return {
            "program_soc": [40, 20, 30, 25, 20, 35],
            "program_power": [1000] * 6,
            "program_charging": [1] * 6,
            "program_time": [0, 600, 1200, 1800, 2200, 2300],
        }

    def _valid(self, serial=123):
        data = {
            "logger_serial": serial,
            "install_captured": True,
            "install_captured_serial": serial,
            "real_mode": False,
            "release_pending": False,
            "soc_stop": False,
        }
        data.update(self._programs())
        return data

    def _missing(self, serial=123):
        return {
            "logger_serial": serial,
            "install_captured": False,
            "install_captured_serial": 0,
            "real_mode": False,
            "release_pending": False,
            "soc_stop": False,
            "program_soc": [],
            "program_power": [],
            "program_charging": [],
            "program_time": [],
        }

    def test_no_autocapture_when_the_same_serial_is_already_captured(self):
        settings = self._valid()
        with mock.patch.object(bms_seite, "capture_install_from_inverter") as capture, mock.patch.object(
            bms_seite, "load_settings"
        ) as load:
            result = bms_seite.maybe_autocapture_install(settings)
        capture.assert_not_called()
        load.assert_not_called()
        self.assertTrue(bms_seite._install_snapshot_valid(result))

    def test_saved_snapshot_is_not_read_again_from_stale_memory(self):
        saved = self._valid(2965822000)
        with mock.patch.object(bms_seite, "load_settings", return_value=saved), mock.patch.object(
            bms_seite, "capture_install_from_inverter"
        ) as capture:
            result = bms_seite.maybe_autocapture_install(self._missing(2965822000))
        capture.assert_not_called()
        self.assertTrue(bms_seite._install_snapshot_valid(result))
        self.assertEqual(result["install_captured_serial"], 2965822000)

    def test_one_autocapture_when_the_snapshot_is_missing_and_bms_is_idle(self):
        missing = self._missing()
        saved = self._valid()
        with mock.patch.object(bms_seite, "load_settings", return_value=dict(missing)), mock.patch.object(
            bms_seite, "capture_install_from_inverter", return_value={"ok": True, "settings": saved}
        ) as capture:
            first = bms_seite.maybe_autocapture_install(dict(missing))
            second = bms_seite.maybe_autocapture_install(first)
        self.assertEqual(capture.call_count, 1)
        self.assertTrue(bms_seite._install_snapshot_valid(second))

    def test_incomplete_or_wrong_serial_counts_as_missing(self):
        wrong_serial = self._valid()
        wrong_serial["install_captured_serial"] = 999
        incomplete = self._valid()
        incomplete["program_soc"] = [20, 20]
        self.assertFalse(bms_seite._install_snapshot_valid(wrong_serial))
        self.assertFalse(bms_seite._install_snapshot_valid(incomplete))
        self.assertFalse(bms_seite._install_snapshot_valid(self._missing()))

    def test_locked_release_does_not_block_reread(self):
        bms_seite._reset_install_autocapture()
        bms_seite._clear_release_block()
        settings = self._missing()
        settings["release_pending"] = True
        settings["real_mode"] = False
        bms_seite._release_block_key = bms_seite._release_settings_key(settings)
        bms_seite._release_block_gap = ("on", "12880")
        self.assertFalse(bms_seite._bms_is_writing(settings))
        with mock.patch.object(
            bms_seite, "capture_install_from_inverter", return_value={"ok": False, "message": "später"}
        ) as capture, mock.patch.object(bms_seite, "load_settings", return_value=dict(settings)):
            bms_seite.maybe_autocapture_install(dict(settings))
        capture.assert_called_once()
        bms_seite._clear_release_block()

    def test_no_read_while_real_mode_or_release_pending(self):
        bms_seite._clear_release_block()
        for flag in ("real_mode", "release_pending"):
            bms_seite._reset_install_autocapture()
            settings = self._missing()
            settings[flag] = True
            with mock.patch.object(bms_seite, "capture_install_from_inverter") as capture, mock.patch.object(
                bms_seite, "load_settings"
            ) as load:
                result = bms_seite.maybe_autocapture_install(settings)
            capture.assert_not_called()
            load.assert_not_called()
            self.assertTrue(result[flag])

        blocked = self._missing()
        blocked["real_mode"] = True
        blocked["modbus_host"] = "192.168.1.176"
        blocked["logger_serial"] = 123

        class _FakeLink:
            def __init__(self):
                self.calls = 0

            def read_span(self, address, count):
                self.calls += 1
                return [
                    13 if address + offset == bms_seite.REG_PROGRAM_SOC else 1
                    for offset in range(count)
                ]

            def close(self):
                return None

        fake = _FakeLink()
        with mock.patch.object(bms_seite, "load_settings", return_value=blocked), mock.patch.object(
            bms_seite._LoggerRead, "connect", return_value=fake
        ), mock.patch.object(bms_seite, "save_settings") as save:
            result = bms_seite.capture_install_from_inverter()
        self.assertGreater(fake.calls, 1)
        save.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertFalse(result["saved"])
        self.assertEqual(result["settings"]["program_soc"][0], 13)

    def test_reread_fills_every_electrician_field(self):
        blocked = self._missing()
        blocked["real_mode"] = True
        blocked["modbus_host"] = "192.168.1.176"
        blocked["logger_serial"] = 123
        words = {
            0x0068: 20,
            0x006C: 240,
            0x006D: 240,
            0x0073: 9,
            0x0074: 10,
            0x0075: 11,
            0x0080: 40,
            0x0081: 0,
            0x0082: 1,
            0x0083: 0,
            0x0084: 0,
            0x008D: 1,
            0x008E: 2,
            0x008F: 13180,
            0x0090: 0,
            0x0091: 1,
            0x0092: 255,
            0x00B2: 1 << bms_seite.GRID_PEAK_ENABLE_BIT,
            0x00BF: 8000,
            0x00E9: 800,
        }
        for index in range(6):
            words[bms_seite.REG_PROGRAM_TIME + index] = 100 + index
            words[bms_seite.REG_PROGRAM_POWER + index] = 5000 + index
            words[bms_seite.REG_PROGRAM_SOC + index] = 20
            words[bms_seite.REG_PROGRAM_CHARGE + index] = index

        class _FakeLink:
            def read_span(self, address, count):
                return [words[address + offset] for offset in range(count)]

            def close(self):
                return None

        with mock.patch.object(bms_seite, "load_settings", return_value=blocked), mock.patch.object(
            bms_seite._LoggerRead, "connect", return_value=_FakeLink()
        ), mock.patch.object(bms_seite, "save_settings") as save:
            result = bms_seite.capture_install_from_inverter()
        save.assert_not_called()
        shown = result["settings"]
        self.assertEqual(shown["idle_grid_w"], 20)
        self.assertEqual(shown["idle_work_mode"], 2)
        self.assertEqual(shown["idle_energy_pattern"], 1)
        self.assertEqual(shown["idle_peak_w"], 8000)
        self.assertEqual(shown["install_max_charge_a"], 240)
        self.assertEqual(shown["install_max_discharge_a"], 240)
        self.assertEqual(shown["install_max_sell_w"], 13180)
        self.assertEqual(shown["install_max_import_w"], 8000)
        self.assertEqual(shown["install_solar_sell"], 1)
        self.assertEqual(shown["install_shutdown_soc"], 9)
        self.assertEqual(shown["install_restart_soc"], 10)
        self.assertEqual(shown["install_low_soc"], 11)
        self.assertEqual(shown["install_time_of_use"], 255)
        self.assertEqual(shown["install_grid_charge"], 1)
        self.assertEqual(shown["install_grid_charge_a"], 40)
        self.assertEqual(shown["install_microinverter"], 0)
        self.assertEqual(shown["install_peak_shaving"], 1)
        self.assertEqual(shown["install_export_cutoff"], 0)
        self.assertEqual(shown["program_soc"], [20, 20, 20, 20, 20, 20])
        self.assertEqual(shown["program_power"], [5000, 5001, 5002, 5003, 5004, 5005])
        self.assertEqual(shown["program_charging"], [0, 1, 2, 3, 4, 5])

    def test_failed_read_retries_once_later_not_every_tick(self):
        missing = self._missing()
        clock = {"now": 1000.0}
        with mock.patch.object(bms_seite, "load_settings", return_value=dict(missing)), mock.patch.object(
            bms_seite, "capture_install_from_inverter", return_value={"ok": False, "message": "timeout"}
        ) as capture, mock.patch.object(bms_seite.time, "monotonic", side_effect=lambda: clock["now"]):
            bms_seite.maybe_autocapture_install(dict(missing))
            bms_seite.maybe_autocapture_install(dict(missing))
            self.assertEqual(capture.call_count, 1)
            clock["now"] = 1000.0 + bms_seite.AUTOCAPTURE_RETRY_SEC
            bms_seite.maybe_autocapture_install(dict(missing))
            self.assertEqual(capture.call_count, 2)
            clock["now"] = 1000.0 + 4 * bms_seite.AUTOCAPTURE_RETRY_SEC
            bms_seite.maybe_autocapture_install(dict(missing))
            self.assertEqual(capture.call_count, 2)


class InstallerCeilingTests(unittest.TestCase):
    def setUp(self):
        _reset_hold(None)

    def test_writes_never_exceed_installer_values(self):
        settings = {
            "install_max_charge_a": 100,
            "install_max_discharge_a": 120,
            "install_max_sell_w": 4000,
            "install_max_import_w": 5000,
        }
        rows = [
            (0x0080, "Battery Grid Charging Current", 240),
            (0x006D, "Battery Max Discharging Current", 240),
            (0x008F, "Export Surplus Power", 6000),
            (0x00BF, "Grid Peak shaving", 6000),
            (0x00E9, "Grid Max Import power", 800),
            (0x0068, "Zero Export power", 20),
        ]
        values = _by_addr(bms_seite._cap_rows(rows, settings))
        self.assertEqual(values[0x0080], 100)
        self.assertEqual(values[0x006D], 120)
        self.assertEqual(values[0x008F], 4000)
        self.assertEqual(values[0x00BF], 5000)
        self.assertEqual(values[0x00E9], 500)
        self.assertEqual(values[0x0068], 20)
        soc_rows = [
            (0x0073, "Battery Shutdown SOC", 40),
            (0x0074, "Battery Restart SOC", 40),
            (0x0075, "Battery Low SOC", 40),
            (0x009A, "Program 1 Power", 20000),
            (0x0068, "Zero Export power", 9000),
        ]
        soc_settings = dict(settings)
        soc_settings.update(
            {
                "install_shutdown_soc": 9,
                "install_restart_soc": 11,
                "install_low_soc": 11,
                "program_power": [12000, 12000, 12000, 12000, 12000, 12000],
            }
        )
        soc_values = _by_addr(bms_seite._cap_rows(soc_rows, soc_settings))
        self.assertEqual(soc_values[0x0073], 9)
        self.assertEqual(soc_values[0x0074], 11)
        self.assertEqual(soc_values[0x0075], 11)
        self.assertEqual(soc_values[0x009A], 12000)
        self.assertEqual(soc_values[0x0068], 5000)

    def test_feed_sell_cap_is_the_target_without_trim(self):
        live = {"grid_kw": -2.6, "battery_kw": -3.0, "soc_percent": 80.0}
        rows, _soc, _charging = _feed_writes(_item(), 3000, live, {})
        self.assertEqual(_by_addr(rows)[0x008F], 3000)

    def test_planning_skips_values_below_a_fifth_of_a_kilowatt(self):
        self.assertIsNone(bms_seite.planning_write_kw(0.02))
        self.assertIsNone(bms_seite.planning_write_kw(0.018))
        self.assertIsNone(bms_seite.planning_write_kw(0.19))
        self.assertEqual(bms_seite.planning_write_kw(0.2), 0.2)
        self.assertEqual(bms_seite.planning_write_kw(1.25), 1.25)

    def test_peak_cap_follows_target_automatically(self):
        self.assertEqual(bms_seite._auto_peak_kw({"target_grid_kw": 2.0, "idle_peak_w": 8000}), 2.0)
        self.assertEqual(bms_seite._auto_peak_kw({"target_grid_kw": -3.0, "idle_peak_w": 8000}), 8.0)


class SocImportRampTests(unittest.TestCase):
    def setUp(self):
        bms_seite.reset_netzbezug_ramp_state()

    def _settings(self, max_import_w, target_kw=0.4):
        return {
            "real_mode": True,
            "planning_hold": False,
            "community_hold": False,
            "exchange_hold": False,
            "soc_stop": False,
            "release_pending": True,
            "install_captured": True,
            "install_captured_serial": 2965822000,
            "target_grid_kw": target_kw,
            "install_max_import_w": max_import_w,
            "program_soc": [40, 20, 30, 25, 20, 35],
            "program_time": [0, 600, 1200, 1800, 2200, 2300],
            "program_power": [1000] * 6,
            "program_charging": [1] * 6,
        }

    def _settings_sockel(self, max_import_w, sockel, target_kw=0.4):
        settings = self._settings(max_import_w, target_kw=target_kw)
        settings["program_soc"] = [sockel] * 6
        return settings

    def _enter_falling(self, sockel, max_import_w, above=None):
        """Von oberhalb der Schwelle ins Fenster fallen, damit die Rampe aktiv wird."""
        schwelle = bms_seite.netzbezug_rampe_schwelle(sockel)
        start = schwelle + 1 if above is None else above
        self.assertIsNone(bms_seite.netzbezug_soc_rampe_kw(start, sockel, max_import_w))

    def test_threshold_is_sockel_plus_ten(self):
        self.assertEqual(bms_seite.netzbezug_rampe_schwelle(20), 30)
        self.assertEqual(bms_seite.netzbezug_rampe_schwelle(30), 40)
        self.assertEqual(bms_seite.netzbezug_rampe_schwelle(35), 45)
        self.assertEqual(bms_seite.netzbezug_rampe_schwelle(None), 30)
        settings = self._settings_sockel(8000, sockel=20)
        self.assertEqual(bms_seite._electrician_soc_limit(settings), 20)
        self.assertEqual(
            bms_seite.netzbezug_rampe_schwelle(bms_seite._electrician_soc_limit(settings)),
            30,
        )
        settings30 = self._settings_sockel(8000, sockel=30)
        self.assertEqual(bms_seite._electrician_soc_limit(settings30), 30)
        self.assertEqual(
            bms_seite.netzbezug_rampe_schwelle(bms_seite._electrician_soc_limit(settings30)),
            40,
        )

    def test_ramp_scales_with_the_saved_peak_inside_the_window(self):
        """10 % am oberen Rand, 50 % in der Mitte, voller Zukauf auf oder unter dem Sockel."""
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(30, 20, 12000), 1.2)
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(25, 20, 12000), 6.0)
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(21, 20, 12000), 10.8)
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(22, 20, 8000), 6.4)
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(22, 20, 3000), 2.4)
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(40, 30, 12000), 1.2)
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(35, 30, 12000), 6.0)
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(45, 35, 8000), 0.8)
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(20, 20, 12000), 12.0)
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(19, 20, 12000), 12.0)
        self.assertIsNone(bms_seite.netzbezug_soc_rampe_kw(31, 20, 12000))
        self.assertIsNone(bms_seite.netzbezug_soc_rampe_kw(46, 35, 8000))

    def test_planner_stays_the_only_setpoint_inside_the_old_ramp_window(self):
        morning = bms_seite.datetime(2026, 11, 14, 10, 0, tzinfo=bms_seite.TZ)
        afternoon = bms_seite.datetime(2026, 11, 14, 13, 0, tzinfo=bms_seite.TZ)
        cases = (
            (self._settings_sockel(12000, sockel=20, target_kw=0.4), 25, morning, 0.4),
            (self._settings_sockel(12000, sockel=20, target_kw=0.4), 22, morning, 0.4),
            (self._settings_sockel(8000, sockel=20, target_kw=0.2), 22, morning, 0.2),
            (self._settings_sockel(3000, sockel=20, target_kw=0.2), 22, morning, 0.2),
            (self._settings_sockel(12000, sockel=30, target_kw=0.5), 40, morning, 0.5),
            (self._settings_sockel(12000, sockel=30, target_kw=0.5), 35, morning, 0.5),
            (self._settings_sockel(12000, sockel=30, target_kw=0.5), 30, morning, 0.5),
            (self._settings_sockel(12000, sockel=20, target_kw=3.0), 30, morning, 3.0),
            (self._settings_sockel(12000, sockel=20, target_kw=0.4), 21, morning, 0.4),
            (self._settings(8000, target_kw=0.5), 39, afternoon, 0.5),
            (self._settings_sockel(8000, sockel=20, target_kw=2.0), 31, morning, 2.0),
        )
        for settings, soc, now, expected in cases:
            kw = bms_seite.soll_netzbezug_kw(
                settings, {"soc_percent": soc}, planning_on=True, now=now
            )
            self.assertEqual(kw, expected)
            self.assertNotEqual(kw, 12.0)
            self.assertLess(kw, 12.0)

    def test_planning_off_blocks_grid_import(self):
        morning = bms_seite.datetime(2026, 11, 14, 10, 0, tzinfo=bms_seite.TZ)
        settings = self._settings_sockel(12000, sockel=20, target_kw=0.4)
        settings["real_mode"] = False
        settings["planning_hold"] = False
        settings["community_hold"] = False
        settings["exchange_hold"] = False
        with mock.patch.object(bms_seite, "save_settings") as save, mock.patch.object(
            bms_seite, "capture_install_from_inverter"
        ) as capture, mock.patch.object(bms_seite, "load_settings") as load:
            off_above = bms_seite.soll_netzbezug_kw(
                settings, {"soc_percent": 50}, planning_on=False, now=morning
            )
            off_low = bms_seite.soll_netzbezug_kw(
                settings, {"soc_percent": 25}, planning_on=False, now=morning
            )
            on_low = bms_seite.soll_netzbezug_kw(
                settings, {"soc_percent": 25}, planning_on=True, now=morning
            )
        self.assertEqual(off_above, 0.0)
        self.assertEqual(off_low, 0.0)
        self.assertEqual(on_low, 0.4)
        self.assertEqual(settings["target_grid_kw"], 0.4)
        save.assert_not_called()
        capture.assert_not_called()
        load.assert_not_called()

    def test_active_write_keeps_target_when_planning_switch_is_off(self):
        morning = bms_seite.datetime(2026, 11, 14, 10, 0, tzinfo=bms_seite.TZ)
        settings = self._settings_sockel(12000, sockel=20, target_kw=1.5)
        settings["real_mode"] = True
        settings["planning_hold"] = True
        kw = bms_seite.soll_netzbezug_kw(
            settings, {"soc_percent": 50}, planning_on=False, now=morning
        )
        self.assertEqual(kw, 1.5)

    def test_planning_hold_starts_from_grundverbrauch_when_write_was_off(self):
        settings = {
            "real_mode": False,
            "planning_hold": False,
            "community_hold": False,
            "exchange_hold": False,
            "manual_off": False,
            "soc_stop": False,
            "target_grid_kw": 0.0,
        }

        def remember(updates):
            merged = dict(settings)
            merged.update(updates)
            settings.update(merged)
            return merged

        with mock.patch(
            "energie_steuerung.load_settings", return_value={"algorithmische_planung": True}
        ), mock.patch(
            "grundverbrauch_rechner.recommended_import_kw", return_value=1.5
        ), mock.patch.object(bms_seite, "save_settings", side_effect=remember) as save:
            started = bms_seite.apply_planning_hold(settings, {"soc_percent": 50})
        save.assert_called_once_with(
            {"real_mode": True, "target_grid_kw": 1.5, "planning_hold": True}
        )
        self.assertTrue(started["real_mode"])
        self.assertTrue(started["planning_hold"])
        self.assertEqual(started["target_grid_kw"], 1.5)

    def test_planning_clears_manual_off_so_grundverbrauch_can_write(self):
        """Planung an und Manuell aus: der Grundverbrauchszukauf darf nicht still stehen bleiben."""
        settings = {
            "real_mode": False,
            "planning_hold": False,
            "community_hold": False,
            "exchange_hold": False,
            "manual_off": True,
            "soc_stop": False,
            "target_grid_kw": 0.0,
        }

        def remember(updates):
            merged = dict(settings)
            merged.update(updates)
            if merged.get("manual_off"):
                merged["real_mode"] = False
                merged["planning_hold"] = False
            settings.update(merged)
            return merged

        with mock.patch(
            "energie_steuerung.load_settings", return_value={"algorithmische_planung": True}
        ), mock.patch(
            "grundverbrauch_rechner.recommended_import_kw", return_value=0.44
        ), mock.patch.object(bms_seite, "save_settings", side_effect=remember) as save:
            started = bms_seite.apply_planning_hold(settings, {"soc_percent": 50})
        self.assertFalse(started["manual_off"])
        self.assertTrue(started["real_mode"])
        self.assertTrue(started["planning_hold"])
        self.assertEqual(started["target_grid_kw"], 0.44)
        self.assertEqual(
            save.call_args_list[0].args[0],
            {"manual_off": False},
        )

    def _remember(self, settings):
        def remember(updates):
            merged = dict(settings)
            merged.update(updates)
            settings.update(merged)
            return merged

        return remember

    def test_button_off_does_not_buy(self):
        settings = self._settings_sockel(12000, sockel=20, target_kw=0.4)
        settings["linear_zukauf"] = False
        settings["linear_hold"] = False
        with mock.patch.object(bms_seite, "save_settings") as save:
            stayed = bms_seite.apply_linear_zukauf(settings, {"soc_percent": 25})
        save.assert_not_called()
        self.assertEqual(stayed["target_grid_kw"], 0.4)

    def test_button_on_buys_half_peak_at_the_midpoint(self):
        settings = self._settings_sockel(12000, sockel=20, target_kw=0.4)
        settings["linear_zukauf"] = True
        settings["linear_hold"] = False
        with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=None), mock.patch.object(
            bms_seite, "save_settings", side_effect=self._remember(settings)
        ) as save:
            bought = bms_seite.apply_linear_zukauf(settings, {"soc_percent": 25})
        save.assert_called_once_with({"real_mode": True, "target_grid_kw": 6.0, "linear_hold": True})
        self.assertEqual(bought["target_grid_kw"], 6.0)

    def test_button_on_starts_at_ten_percent_of_peak(self):
        settings = self._settings_sockel(12000, sockel=20, target_kw=0.4)
        settings["linear_zukauf"] = True
        with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=None), mock.patch.object(
            bms_seite, "save_settings", side_effect=self._remember(settings)
        ) as save:
            bought = bms_seite.apply_linear_zukauf(settings, {"soc_percent": 30})
        save.assert_called_once_with({"real_mode": True, "target_grid_kw": 1.2, "linear_hold": True})
        self.assertEqual(bought["target_grid_kw"], 1.2)

    def test_linear_uses_grundverbrauch_when_ramp_is_below_the_floor(self):
        """Sockel 20 %, nahe am oberen Rand: Gerade nur 1,2 kW, Empfehlung 2,5 kW."""
        settings = self._settings_sockel(12000, sockel=20, target_kw=0.4)
        settings["linear_zukauf"] = True
        settings["linear_hold"] = False
        with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=2.5), mock.patch.object(
            bms_seite, "save_settings", side_effect=self._remember(settings)
        ) as save:
            bought = bms_seite.apply_linear_zukauf(settings, {"soc_percent": 29})
        save.assert_called_once_with({"real_mode": True, "target_grid_kw": 2.5, "linear_hold": True})
        self.assertEqual(bought["target_grid_kw"], 2.5)
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(29, 20, 12000), 1.2)

    def test_linear_keeps_ramp_when_above_grundverbrauch(self):
        settings = self._settings_sockel(12000, sockel=20, target_kw=0.4)
        settings["linear_zukauf"] = True
        settings["linear_hold"] = False
        with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=1.5), mock.patch.object(
            bms_seite, "save_settings", side_effect=self._remember(settings)
        ) as save:
            bought = bms_seite.apply_linear_zukauf(settings, {"soc_percent": 25})
        save.assert_called_once_with({"real_mode": True, "target_grid_kw": 6.0, "linear_hold": True})
        self.assertEqual(bought["target_grid_kw"], 6.0)

    def test_at_or_below_floor_linear_writes_full_peak(self):
        settings = self._settings_sockel(12000, sockel=20, target_kw=6.0)
        settings["linear_zukauf"] = True
        settings["linear_hold"] = True
        settings["real_mode"] = True
        with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=None), mock.patch.object(
            bms_seite, "save_settings", side_effect=self._remember(settings)
        ) as save:
            held = bms_seite.apply_linear_zukauf(settings, {"soc_percent": 20})
        save.assert_called_once_with({"real_mode": True, "target_grid_kw": 12.0, "linear_hold": True})
        self.assertTrue(held["real_mode"])
        self.assertTrue(held["linear_hold"])
        self.assertEqual(held["target_grid_kw"], 12.0)

    def test_soc_gate_keeps_writing_when_linear_button_is_on_at_floor(self):
        settings = self._settings_sockel(12000, sockel=20, target_kw=6.0)
        settings["linear_zukauf"] = True
        settings["linear_hold"] = True
        settings["real_mode"] = True
        settings["soc_stop"] = False
        with mock.patch.object(bms_seite, "save_settings", side_effect=self._remember(settings)) as save:
            kept = bms_seite.apply_soc_gate(settings, {"soc_percent": 19})
        save.assert_not_called()
        self.assertTrue(kept["real_mode"])
        self.assertFalse(kept["soc_stop"])

    def test_planning_hold_yields_to_ramp_inside_window(self):
        """Sockel 15 %, SoC 19 %, Planung 0,75 kW: Linearzukauf hebt auf die Rampe (~4,8 kW)."""
        settings = self._settings_sockel(8000, sockel=15, target_kw=0.75)
        settings["linear_zukauf"] = True
        settings["linear_hold"] = False
        settings["planning_hold"] = True
        settings["real_mode"] = True
        ramp = bms_seite.netzbezug_soc_rampe_kw(19, 15, 8000)
        self.assertEqual(ramp, 4.8)
        with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=None), mock.patch.object(
            bms_seite, "save_settings", side_effect=self._remember(settings)
        ) as save:
            held = bms_seite.apply_linear_zukauf(settings, {"soc_percent": 19})
        save.assert_called_once_with({"real_mode": True, "target_grid_kw": 4.8, "linear_hold": True})
        self.assertTrue(held["linear_hold"])
        self.assertTrue(held["planning_hold"])
        self.assertEqual(held["target_grid_kw"], 4.8)

    def test_at_and_below_sockel_full_import_clears_soc_stop(self):
        for soc in (15, 10):
            settings = self._settings_sockel(8000, sockel=15, target_kw=0.75)
            settings["linear_zukauf"] = True
            settings["linear_hold"] = False
            settings["planning_hold"] = True
            settings["real_mode"] = False
            settings["soc_stop"] = True
            with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=None), mock.patch.object(
                bms_seite, "save_settings", side_effect=self._remember(settings)
            ):
                gated = bms_seite.apply_soc_gate(settings, {"soc_percent": soc})
                held = bms_seite.apply_linear_zukauf(gated, {"soc_percent": soc})
            self.assertFalse(gated["soc_stop"], msg=f"soc={soc}")
            self.assertTrue(held["real_mode"], msg=f"soc={soc}")
            self.assertTrue(held["linear_hold"], msg=f"soc={soc}")
            self.assertFalse(held["soc_stop"], msg=f"soc={soc}")
            self.assertEqual(held["target_grid_kw"], 8.0, msg=f"soc={soc}")
            self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(soc, 15, 8000), 8.0)

    def test_below_sockel_without_linear_keeps_soc_stop(self):
        settings = self._settings_sockel(8000, sockel=15, target_kw=0.75)
        settings["linear_zukauf"] = False
        settings["linear_hold"] = False
        settings["real_mode"] = True
        settings["soc_stop"] = False
        with mock.patch.object(bms_seite, "save_settings", side_effect=self._remember(settings)) as save:
            stopped = bms_seite.apply_soc_gate(settings, {"soc_percent": 10})
        save.assert_called_once_with({"real_mode": False, "soc_stop": True})
        self.assertFalse(stopped["real_mode"])
        self.assertTrue(stopped["soc_stop"])

    def test_above_window_clears_linear_hold_keeps_planning(self):
        settings = self._settings_sockel(8000, sockel=15, target_kw=0.75)
        settings["linear_zukauf"] = True
        settings["linear_hold"] = True
        settings["planning_hold"] = True
        settings["real_mode"] = True
        with mock.patch.object(bms_seite, "save_settings", side_effect=self._remember(settings)) as save:
            released = bms_seite.apply_linear_zukauf(settings, {"soc_percent": 33})
        save.assert_called_once_with({"linear_hold": False})
        self.assertFalse(released["linear_hold"])
        self.assertTrue(released["planning_hold"])
        self.assertTrue(released["real_mode"])
        self.assertEqual(released["target_grid_kw"], 0.75)

    def test_night_of_15_dec_ramp_then_full_under_sockel(self):
        """Ablauf 01:52→03:20: Rampe im Fenster, unter 15 % voller Zukauf mit Schreiben an."""
        steps = (
            (25, 0.8),
            (23, 1.6),
            (21, 3.2),
            (20, 4.0),
            (19, 4.8),
            (17, 6.4),
            (15, 8.0),
            (10, 8.0),
        )
        settings = self._settings_sockel(8000, sockel=15, target_kw=0.75)
        settings["linear_zukauf"] = True
        settings["linear_hold"] = False
        settings["planning_hold"] = True
        settings["real_mode"] = True
        settings["soc_stop"] = False
        with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=None), mock.patch.object(
            bms_seite, "save_settings", side_effect=self._remember(settings)
        ):
            for soc, expected in steps:
                gated = bms_seite.apply_soc_gate(settings, {"soc_percent": soc})
                held = bms_seite.apply_linear_zukauf(gated, {"soc_percent": soc})
                self.assertTrue(held["real_mode"], msg=f"soc={soc}")
                self.assertTrue(held["linear_hold"], msg=f"soc={soc}")
                self.assertFalse(held["soc_stop"], msg=f"soc={soc}")
                self.assertEqual(held["target_grid_kw"], expected, msg=f"soc={soc}")
                self.assertNotEqual(held["target_grid_kw"], 0.75, msg=f"soc={soc}")

    def test_soc_22_ramp_overrides_planning_075_and_rest_039(self):
        """Live 15.12. ~10:15: SoC 22 %, Sockel 15 %, Planung 0,75 / Rest 0,39 → Rampe 2,4 kW."""
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(22, 15, 8000), 2.4)
        settings = self._settings_sockel(8000, sockel=15, target_kw=0.75)
        settings["linear_zukauf"] = True
        settings["linear_hold"] = False
        settings["planning_hold"] = True
        settings["real_mode"] = True
        settings["soc_stop"] = False
        live = {"soc_percent": 22}
        with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=0.39), mock.patch(
            "energie_steuerung.load_settings", return_value={"algorithmische_planung": True}
        ), mock.patch(
            "grundverbrauch_rechner.recommended_import_kw", return_value=0.393
        ), mock.patch.object(bms_seite, "save_settings", side_effect=self._remember(settings)):
            held = bms_seite._apply_hold_tick(settings, live)
        self.assertTrue(held["linear_hold"])
        self.assertTrue(held["real_mode"])
        self.assertEqual(held["target_grid_kw"], 2.4)
        self.assertNotEqual(held["target_grid_kw"], 0.75)
        self.assertNotEqual(held["target_grid_kw"], 0.39)
        self.assertEqual(
            bms_seite.soll_netzbezug_kw(held, live, planning_on=True),
            2.4,
        )

    def test_hold_tick_updates_ramp_even_when_write_gate_was_closed(self):
        """Früher continue bei register_writes_allowed False: Soll wurde still verworfen.

        Holds laufen jetzt vor dem Gate; ensure öffnet den alleinigen BMS-Weg.
        """
        import bms_handoff

        saved_handoff = bms_handoff.STATE_PATH.read_text(encoding="utf-8") if bms_handoff.STATE_PATH.is_file() else None
        bms_handoff.testing_allow_register_writes(False)
        try:
            with bms_handoff._lock:
                bms_handoff._state.update(
                    {
                        "manual_cutoff_confirmed": True,
                        "ha_register_writes_enabled": False,
                        "legacy_register_writes_enabled": False,
                        "direct_register_writes_enabled": False,
                    }
                )
                bms_handoff._persist()
            self.assertFalse(bms_handoff.register_writes_allowed())
            settings = self._settings_sockel(8000, sockel=15, target_kw=0.75)
            settings["linear_zukauf"] = True
            settings["linear_hold"] = False
            settings["planning_hold"] = True
            settings["real_mode"] = True
            live = {"soc_percent": 22}
            with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=None), mock.patch.object(
                bms_seite, "save_settings", side_effect=self._remember(settings)
            ), mock.patch.object(bms_seite, "maybe_autocapture_install", side_effect=lambda s: s):
                held = bms_seite._apply_hold_tick(settings, live)
                opened = bms_handoff.ensure_direct_writes_for_bms(held)
            self.assertTrue(held["linear_hold"])
            self.assertEqual(held["target_grid_kw"], 2.4)
            self.assertTrue(opened)
            self.assertTrue(bms_handoff.register_writes_allowed())
        finally:
            bms_handoff.testing_allow_register_writes(False)
            if saved_handoff is not None:
                bms_handoff.STATE_PATH.write_text(saved_handoff, encoding="utf-8")
                bms_handoff._load_disk()


class ReleaseLoopAndTrackerTests(unittest.TestCase):
    def tearDown(self):
        bms_seite._release_cooldown_until = 0.0
        bms_seite._release_pause_until = 0.0
        bms_seite._release_attempts = 0
        bms_seite._release_sent = False
        bms_seite._needs_release = False
        bms_seite._soc_floor_released = False
        bms_seite._last_drift_check = 0.0
        bms_seite._last_drift_release = 0.0
        bms_seite._clear_release_block()

    def test_drift_does_not_restart_a_failed_release(self):
        settings = {
            "real_mode": False,
            "release_pending": False,
            "install_max_sell_w": 13180,
            "install_max_discharge_a": 240,
            "install_solar_sell": 0,
        }
        regs = {"solar_sell": "on", "max_export_w": "13180", "max_discharge_a": "240"}
        bms_seite._release_block_key = bms_seite._release_settings_key(settings)
        bms_seite._release_block_gap = bms_seite._observed_gap(regs)
        bms_seite._last_drift_check = 0.0
        bms_seite._release_cooldown_until = 0.0
        with mock.patch("bms_seite.read_register_state", return_value=regs):
            self.assertFalse(bms_seite._queue_release_if_drift(settings))
        self.assertFalse(settings["release_pending"])

    def test_three_failures_pause_then_retry_until_verified(self):
        bms_seite._clear_release_block()
        bms_seite._release_attempts = 0
        bms_seite._release_sent = False
        bms_seite._needs_release = True
        bms_seite._release_pause_until = 0.0
        bms_seite._soc_floor_released = False
        clock = {"now": 1000.0}
        calls = {"n": 0}
        settings = {
            "real_mode": False,
            "release_pending": True,
            "soc_stop": True,
            "program_soc": [13] * 6,
            "install_grid_charge": 0,
            "install_grid_charge_a": 0,
            "inverter": "deye_hybrid",
            "modbus_host": "192.168.1.176",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "known_entry_ids": [],
            "idle_peak_w": 12000,
            "install_solar_sell": 0,
            "idle_work_mode": 2,
            "idle_energy_pattern": 1,
        }
        live = {"soc_percent": 13}

        def send(_settings, _serial, _writes, _raw):
            calls["n"] += 1
            if calls["n"] < 6:
                return {"command_sent": False, "write_text": "fehlgeschlagen"}
            return {"command_sent": True, "write_text": "Geschrieben und zurückgelesen: ok."}

        with mock.patch.object(bms_seite.time, "monotonic", side_effect=lambda: clock["now"]), mock.patch.object(
            bms_seite, "resolve_ha_link", return_value=None
        ), mock.patch.object(bms_seite, "_send_verified", side_effect=send), mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=1
        ), mock.patch.object(bms_seite, "_sync_ha_release", return_value=[]), mock.patch.object(
            bms_seite, "_persist_release_flag"
        ):
            for _ in range(3):
                failed = bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
            self.assertIn("Drei Versuche ohne Bestätigung", failed.get("write_text") or "")
            self.assertTrue(settings["release_pending"])
            self.assertEqual(bms_seite._release_attempts, 0)
            self.assertEqual(bms_seite._release_pause_until, clock["now"] + bms_seite.SAMPLE_GAP_SEC)
            self.assertEqual(calls["n"], 3)
            paused = bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
            self.assertIn("bestehenden Takt", paused.get("write_text") or "")
            self.assertEqual(calls["n"], 3)
            clock["now"] = bms_seite._release_pause_until
            bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
            bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
            self.assertEqual(bms_seite._release_attempts, 2)
            self.assertEqual(calls["n"], 5)
            verified = bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
            self.assertTrue(verified.get("command_sent"))
            self.assertFalse(settings["release_pending"])
            self.assertTrue(bms_seite._soc_floor_released)
            self.assertEqual(calls["n"], 6)
            quiet = bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
            self.assertIn("nichts geschrieben", quiet.get("write_text") or "")
            self.assertEqual(calls["n"], 6)

        data = bms_seite.default_settings()
        data["real_mode"] = True
        data["soc_stop"] = True
        data["release_pending"] = False
        data["program_soc"] = [13] * 6
        with mock.patch.object(bms_seite, "load_settings", return_value=data), mock.patch.object(
            bms_seite, "_persist_settings"
        ), mock.patch.object(bms_seite, "_apply_ha_link", side_effect=lambda item: item), mock.patch.object(
            bms_seite, "_live_soc", return_value=13.0
        ):
            saved = bms_seite.save_settings({"real_mode": False})
        self.assertFalse(saved["real_mode"])
        self.assertFalse(saved["release_pending"])

    def test_changed_setpoint_lets_drift_queue_again(self):
        bms_seite._clear_release_block()
        bms_seite._last_drift_check = 0.0
        bms_seite._release_sent = True
        locked = {
            "real_mode": False,
            "release_pending": False,
            "idle_peak_w": 12000,
            "install_max_sell_w": 13180,
            "install_max_discharge_a": 240,
            "install_solar_sell": 0,
        }
        regs = {"solar_sell": "on", "max_export_w": "13180", "max_discharge_a": "240"}
        bms_seite._release_block_key = bms_seite._release_settings_key(locked)
        bms_seite._release_block_gap = bms_seite._observed_gap(regs)
        changed = dict(locked)
        changed["idle_peak_w"] = 8000
        fresh = dict(changed)
        with mock.patch.object(bms_seite, "read_register_state", return_value=regs), mock.patch.object(
            bms_seite, "load_settings", return_value=fresh
        ), mock.patch.object(bms_seite, "_persist_settings"):
            self.assertTrue(bms_seite._queue_release_if_drift(changed))
        self.assertTrue(changed["release_pending"])

    def test_manual_off_clears_hold_flags(self):
        data = bms_seite.default_settings()
        data["real_mode"] = True
        data["manual_off"] = False
        data["planning_hold"] = True
        data["community_hold"] = True
        data["exchange_hold"] = True
        data["linear_hold"] = True
        data["modbus_host"] = ""
        with mock.patch.object(bms_seite, "load_settings", return_value=data), mock.patch.object(
            bms_seite, "_persist_settings"
        ), mock.patch.object(bms_seite, "_apply_ha_link", side_effect=lambda item: item):
            saved = bms_seite.save_settings({"real_mode": False, "manual_off": True})
        self.assertTrue(saved["manual_off"])
        self.assertFalse(saved["real_mode"])
        self.assertFalse(saved["planning_hold"])
        self.assertFalse(saved["community_hold"])
        self.assertFalse(saved["exchange_hold"])
        self.assertFalse(saved["linear_hold"])

    def test_drift_does_not_read_registers_every_tick(self):
        bms_seite._release_cooldown_until = 0.0
        bms_seite._last_drift_check = bms_seite.time.monotonic()
        settings = {"real_mode": False, "release_pending": False}
        with mock.patch("bms_seite.read_register_state") as read:
            self.assertFalse(bms_seite._queue_release_if_drift(settings))
        read.assert_not_called()

    def test_manual_off_keeps_writing_off(self):
        settings = {
            "manual_off": True,
            "real_mode": False,
            "planning_hold": True,
            "community_hold": False,
            "exchange_hold": False,
        }

        def remember(updates):
            merged = dict(settings)
            merged.update(updates)
            return merged

        with mock.patch(
            "energie_steuerung.load_settings", return_value={"algorithmische_planung": False}
        ), mock.patch.object(bms_seite, "save_settings", side_effect=remember) as save:
            result = bms_seite.apply_planning_hold(settings)
        save.assert_called_once_with(
            {
                "real_mode": False,
                "planning_hold": False,
                "community_hold": False,
                "exchange_hold": False,
                "linear_hold": False,
            }
        )
        self.assertFalse(result["real_mode"])
        self.assertFalse(result["planning_hold"])

    def test_missing_logger_does_not_drop_the_new_ip(self):
        settings = bms_seite.default_settings()
        settings["logger_ip"] = "10.0.0.10"
        settings["modbus_host"] = "10.0.0.10"
        settings["logger_mac"] = "74:e9:d8:3a:a0:fc"
        settings["tracked_inverters"] = [
            {
                "mac": "74:e9:d8:3a:a0:fc",
                "ip": "10.0.0.10",
                "serial": 1,
                "control": True,
                "tracked_at": "alt",
            }
        ]
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "discover_loggers", return_value=[]
        ), mock.patch.object(bms_seite, "discover_logger", return_value=None), mock.patch.object(
            bms_seite, "_persist_settings"
        ):
            result = bms_seite.refresh_tracked_inverters()
        self.assertEqual(settings["logger_ip"], "10.0.0.10")
        self.assertEqual(settings["modbus_host"], "10.0.0.10")
        self.assertEqual(settings["tracked_inverters"][0]["tracked_at"], "alt")
        self.assertEqual(result["missing"], ["74:e9:d8:3a:a0:fc"])
        self.assertFalse(result["ok"])

    def test_found_logger_ip_is_written_through(self):
        settings = bms_seite.default_settings()
        settings["logger_ip"] = "192.168.1.176"
        settings["modbus_host"] = "192.168.1.176"
        settings["logger_mac"] = "74:e9:d8:3a:a0:fc"
        settings["logger_serial"] = 5
        settings["tracked_inverters"] = [
            {
                "mac": "74:e9:d8:3a:a0:fc",
                "ip": "192.168.1.176",
                "serial": 5,
                "control": True,
                "tracked_at": "alt",
            }
        ]
        found = {"ip": "10.0.0.10", "mac": "74:e9:d8:3a:a0:fc", "serial": 5}
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "discover_loggers", return_value=[found]
        ), mock.patch.object(
            bms_seite, "sync_logger_to_ha", return_value={"ok": True, "message": "ok"}
        ), mock.patch.object(bms_seite, "_persist_settings"):
            result = bms_seite.refresh_tracked_inverters()
        self.assertTrue(result["changed_control"])
        self.assertEqual(settings["logger_ip"], "10.0.0.10")
        self.assertEqual(settings["modbus_host"], "10.0.0.10")
        self.assertEqual(settings["tracked_inverters"][0]["ip"], "10.0.0.10")

    def test_refresh_follows_serial_when_mac_and_ip_change(self):
        settings = bms_seite.default_settings()
        settings["logger_ip"] = "192.168.1.176"
        settings["modbus_host"] = "192.168.1.176"
        settings["logger_mac"] = "74:e9:d8:3a:a0:fc"
        settings["logger_serial"] = 5
        settings["tracked_inverters"] = [
            {
                "mac": "74:e9:d8:3a:a0:fc",
                "ip": "192.168.1.176",
                "serial": 5,
                "control": True,
                "tracked_at": "alt",
            }
        ]
        found = {"ip": "10.0.0.10", "mac": "aa:bb:cc:dd:ee:11", "serial": 5}
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "discover_loggers", return_value=[found]
        ), mock.patch.object(
            bms_seite, "sync_logger_to_ha", return_value={"ok": True, "message": "ok"}
        ) as sync, mock.patch.object(bms_seite, "_persist_settings"):
            result = bms_seite.refresh_tracked_inverters()
        self.assertTrue(result["changed_control"])
        self.assertEqual(settings["logger_ip"], "10.0.0.10")
        self.assertEqual(settings["logger_mac"], "aa:bb:cc:dd:ee:11")
        self.assertEqual(settings["logger_serial"], 5)
        sync.assert_called_once_with("10.0.0.10", "aa:bb:cc:dd:ee:11", 5)

    def test_sync_creates_solarman_entry_and_updates_host_by_serial(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "core.config_entries"
            devices = Path(folder) / "core.device_registry"
            with mock.patch.object(bms_seite, "_ha_config_entries_path", return_value=config), mock.patch.object(
                bms_seite, "_ha_device_registry_path", return_value=devices
            ), mock.patch.object(bms_seite, "_restart_home_assistant", return_value=True) as restart:
                created = bms_seite.sync_logger_to_ha("10.0.0.10", "aa:bb:cc:dd:ee:ff", 4242)
            self.assertTrue(created["ok"])
            self.assertTrue(created["created"])
            self.assertTrue(created["ha_restarted"])
            restart.assert_called_once()
            raw = json.loads(config.read_text(encoding="utf-8"))
            entries = raw["data"]["entries"]
            self.assertEqual(len(entries), 1)
            entry = entries[0]
            self.assertEqual(entry["domain"], "solarman")
            self.assertEqual(entry["version"], 2)
            self.assertEqual(entry["data"]["host"], "10.0.0.10")
            self.assertEqual(entry["data"]["serial"], 4242)
            self.assertEqual(entry["data"]["port"], 8899)
            self.assertEqual(entry["options"]["host"], "10.0.0.10")
            self.assertEqual(entry["options"]["lookup_file"], "deye_hybrid.yaml")
            self.assertFalse(devices.exists())
            with mock.patch.object(bms_seite, "_ha_config_entries_path", return_value=config), mock.patch.object(
                bms_seite, "_ha_device_registry_path", return_value=devices
            ), mock.patch.object(bms_seite, "_restart_home_assistant", return_value=True):
                updated = bms_seite.sync_logger_to_ha("10.0.0.20", "aa:bb:cc:dd:ee:ff", 4242)
            self.assertTrue(updated["ok"])
            self.assertFalse(updated.get("created"))
            raw = json.loads(config.read_text(encoding="utf-8"))
            entries = raw["data"]["entries"]
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["data"]["host"], "10.0.0.20")
            self.assertEqual(entries[0]["options"]["host"], "10.0.0.20")
            self.assertEqual(entries[0]["data"]["serial"], 4242)
            self.assertFalse(devices.exists())

    def test_save_keeps_the_old_ip_when_the_mac_is_not_confirmed(self):
        data = bms_seite.default_settings()
        data["modbus_host"] = "192.168.1.176"
        data["logger_ip"] = "192.168.1.176"
        data["logger_mac"] = "d4:27:87:0a:d7:b4"
        data["tracked_inverters"] = [
            {"control": True, "mac": "d4:27:87:0a:d7:b4", "ip": "192.168.1.176", "serial": 1}
        ]
        with mock.patch.object(bms_seite, "load_settings", return_value=data), mock.patch.object(
            bms_seite, "_apply_ha_link", side_effect=lambda item: item
        ), mock.patch.object(bms_seite, "_persist_settings"), mock.patch.object(
            bms_seite, "_confirm_logger_at_ip", return_value=None
        ), mock.patch.object(bms_seite, "sync_logger_to_ha") as sync, mock.patch.object(
            bms_seite, "track_logger", return_value={"ok": False}
        ) as track:
            saved = bms_seite.save_settings({"modbus_host": "10.0.0.10"})
        self.assertEqual(saved["modbus_host"], "192.168.1.176")
        self.assertEqual(saved["logger_mac"], "d4:27:87:0a:d7:b4")
        self.assertEqual(data["tracked_inverters"][0]["ip"], "192.168.1.176")
        sync.assert_not_called()
        track.assert_not_called()

    def test_confirm_uses_probe_or_arp_at_the_entered_ip(self):
        probed = {"ip": "10.0.0.10", "mac": "74:e9:d8:3a:a0:fc", "serial": 5, "port": 8899}
        with mock.patch.object(bms_seite, "_unicast_discover", return_value=probed), mock.patch.object(
            bms_seite, "_arp_mac_for_ip", return_value="74:e9:d8:3a:a0:fc"
        ):
            found = bms_seite._confirm_logger_at_ip("10.0.0.10")
        self.assertEqual(found["mac"], "74:e9:d8:3a:a0:fc")
        self.assertEqual(found["ip"], "10.0.0.10")
        with mock.patch.object(bms_seite, "_unicast_discover", return_value=None), mock.patch.object(
            bms_seite, "_arp_mac_for_ip", return_value="74:e9:d8:3a:a0:fc"
        ):
            found = bms_seite._confirm_logger_at_ip("10.0.0.10")
        self.assertEqual(found["mac"], "74:e9:d8:3a:a0:fc")
        with mock.patch.object(bms_seite, "_unicast_discover", return_value=probed), mock.patch.object(
            bms_seite, "_arp_mac_for_ip", return_value="d4:27:87:0a:d7:b4"
        ):
            self.assertIsNone(bms_seite._confirm_logger_at_ip("10.0.0.10"))
        with mock.patch.object(bms_seite, "_unicast_discover", return_value=None), mock.patch.object(
            bms_seite, "_arp_mac_for_ip", return_value=""
        ):
            self.assertIsNone(bms_seite._confirm_logger_at_ip("10.0.0.10"))

    def test_arp_lookup_reads_the_mac_for_that_ip_only(self):
        text = (
            "IP address       HW type     Flags       HW address            Mask     Device\n"
            "192.168.1.176    0x1         0x2         d4:27:87:0a:d7:b4     *        eth0\n"
            "10.0.0.10        0x1         0x0         00:00:00:00:00:00     *        eth0\n"
        )
        with mock.patch.object(bms_seite.Path, "read_text", return_value=text):
            self.assertEqual(bms_seite._arp_mac_for_ip("192.168.1.176"), "d4:27:87:0a:d7:b4")
            self.assertEqual(bms_seite._arp_mac_for_ip("10.0.0.10"), "")
            self.assertEqual(bms_seite._arp_mac_for_ip("10.0.0.11"), "")

    def test_entered_ip_is_stored_only_after_mac_and_ha_agree(self):
        settings = bms_seite.default_settings()
        settings["modbus_host"] = "192.168.1.176"
        settings["logger_ip"] = "192.168.1.176"
        settings["logger_mac"] = "d4:27:87:0a:d7:b4"
        settings["tracked_inverters"] = [
            {"control": True, "mac": "d4:27:87:0a:d7:b4", "ip": "192.168.1.176", "serial": 1}
        ]
        found = {"ip": "10.0.0.10", "mac": "74:e9:d8:3a:a0:fc", "serial": 5, "port": 8899}
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "_confirm_logger_at_ip", return_value=None
        ), mock.patch.object(bms_seite, "_persist_settings") as persist:
            refused = bms_seite.add_tracked_inverter("", "Wechselrichter", 0, host="10.0.0.10")
        self.assertFalse(refused["ok"])
        persist.assert_not_called()
        self.assertEqual(settings["logger_mac"], "d4:27:87:0a:d7:b4")
        self.assertEqual(settings["modbus_host"], "192.168.1.176")

        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "_confirm_logger_at_ip", return_value=found
        ), mock.patch.object(
            bms_seite, "sync_logger_to_ha", return_value={"ok": False, "message": "kein Eintrag"}
        ) as sync, mock.patch.object(bms_seite, "_persist_settings") as persist:
            blocked = bms_seite.add_tracked_inverter("", "Wechselrichter", 0, host="10.0.0.10")
        self.assertFalse(blocked["ok"])
        persist.assert_not_called()
        sync.assert_called_once_with("10.0.0.10", "74:e9:d8:3a:a0:fc", 5)
        self.assertEqual(settings["modbus_host"], "192.168.1.176")

        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "_confirm_logger_at_ip", return_value=found
        ), mock.patch.object(
            bms_seite, "sync_logger_to_ha", return_value={"ok": True, "message": "aktualisiert"}
        ) as sync, mock.patch.object(bms_seite, "_persist_settings") as persist:
            saved = bms_seite.add_tracked_inverter("", "Wechselrichter", 0, host="10.0.0.10")
        self.assertTrue(saved["ok"])
        persist.assert_called_once()
        sync.assert_called_once_with("10.0.0.10", "74:e9:d8:3a:a0:fc", 5)
        self.assertEqual(settings["modbus_host"], "10.0.0.10")
        self.assertEqual(settings["logger_ip"], "10.0.0.10")
        self.assertEqual(settings["logger_mac"], "74:e9:d8:3a:a0:fc")
        self.assertEqual(settings["tracked_inverters"][0]["ip"], "10.0.0.10")
        self.assertEqual(settings["tracked_inverters"][0]["mac"], "74:e9:d8:3a:a0:fc")


class LoggerResolveTests(unittest.TestCase):
    def test_publisher_does_not_scan(self):
        settings = bms_seite.default_settings()
        settings["modbus_host"] = "192.168.1.176"
        settings["logger_ip"] = "192.168.1.176"
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "_updates_are_published_here", return_value=True
        ), mock.patch.object(bms_seite, "discover_loggers") as scan:
            result = bms_seite.resolve_logger_address()
        scan.assert_not_called()
        self.assertTrue(result["skipped"])
        self.assertEqual(result["ip"], "192.168.1.176")

    def test_single_local_logger_is_written(self):
        settings = bms_seite.default_settings()
        settings["modbus_host"] = ""
        settings["logger_ip"] = ""
        settings["logger_mac"] = ""
        settings["tracked_inverters"] = []
        found = {"ip": "192.168.1.50", "mac": "aa:bb:cc:dd:ee:ff", "serial": 42}
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "_updates_are_published_here", return_value=False
        ), mock.patch.object(bms_seite, "discover_loggers", return_value=[found]), mock.patch.object(
            bms_seite, "sync_logger_to_ha", return_value={"ok": False, "message": "kein Eintrag"}
        ), mock.patch.object(bms_seite, "_persist_settings") as persist:
            result = bms_seite.resolve_logger_address()
        self.assertTrue(result["ok"])
        self.assertEqual(settings["modbus_host"], "192.168.1.50")
        self.assertEqual(settings["logger_ip"], "192.168.1.50")
        self.assertEqual(settings["logger_last_known_ip"], "192.168.1.50")
        self.assertEqual(settings["logger_mac"], "aa:bb:cc:dd:ee:ff")
        persist.assert_called_once()

    def test_several_loggers_keep_the_last_address(self):
        settings = bms_seite.default_settings()
        settings["modbus_host"] = "192.168.1.20"
        settings["logger_ip"] = "192.168.1.20"
        settings["logger_last_known_ip"] = "192.168.1.20"
        settings["logger_mac"] = ""
        items = [
            {"ip": "192.168.1.21", "mac": "aa:bb:cc:dd:ee:01", "serial": 1},
            {"ip": "192.168.1.22", "mac": "aa:bb:cc:dd:ee:02", "serial": 2},
        ]
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "_updates_are_published_here", return_value=False
        ), mock.patch.object(bms_seite, "_confirm_logger_at_ip", return_value=None), mock.patch.object(
            bms_seite, "discover_loggers", return_value=items
        ), mock.patch.object(bms_seite, "_persist_settings") as persist:
            result = bms_seite.resolve_logger_address()
        self.assertFalse(result["ok"])
        self.assertEqual(result["ip"], "192.168.1.20")
        self.assertEqual(settings["modbus_host"], "192.168.1.20")
        persist.assert_not_called()
        self.assertTrue(any("Mehrere Logger" in line for line in bms_seite._logger_resolve_messages))

    def test_search_error_keeps_the_last_address_and_does_not_raise(self):
        settings = bms_seite.default_settings()
        settings["modbus_host"] = "192.168.1.20"
        settings["logger_ip"] = "192.168.1.20"
        settings["logger_last_known_ip"] = "192.168.1.20"
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "_updates_are_published_here", return_value=False
        ), mock.patch.object(bms_seite, "_confirm_logger_at_ip", side_effect=OSError("netz weg")), mock.patch.object(
            bms_seite, "discover_loggers", side_effect=OSError("broadcast tot")
        ), mock.patch.object(bms_seite, "_persist_settings") as persist:
            result = bms_seite.resolve_logger_address()
        self.assertFalse(result["ok"])
        self.assertEqual(result["ip"], "192.168.1.20")
        self.assertEqual(settings["modbus_host"], "192.168.1.20")
        persist.assert_not_called()

    def test_answering_host_is_not_replaced(self):
        settings = bms_seite.default_settings()
        settings["modbus_host"] = "192.168.1.20"
        settings["logger_ip"] = "192.168.1.20"
        settings["logger_mac"] = "aa:bb:cc:dd:ee:ff"
        settings["logger_serial"] = 7
        settings["logger_last_known_ip"] = "192.168.1.20"
        confirmed = {"ip": "192.168.1.20", "mac": "aa:bb:cc:dd:ee:ff", "serial": 7}
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "_updates_are_published_here", return_value=False
        ), mock.patch.object(bms_seite, "_confirm_logger_at_ip", return_value=confirmed), mock.patch.object(
            bms_seite, "discover_loggers"
        ) as scan:
            result = bms_seite.resolve_logger_address()
        scan.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertFalse(result["changed"])
        self.assertEqual(settings["modbus_host"], "192.168.1.20")


class SharedMachineRuleTests(unittest.TestCase):
    def setUp(self):
        _reset_hold(None)
        bms_seite._known_phase = None
        bms_seite._confirmed.clear()
        bms_seite._confirmed_at = 0.0
        bms_seite._announce_block_until.clear()
        bms_seite._logger_serial_cache.clear()
        bms_seite._discharge_amps = 0
        bms_seite._discharge_link_lost = False

    def test_discharge_amps_one_step_under_installer_ceiling(self):
        settings = {"install_max_discharge_a": 340}
        live = {"grid_kw": 0.0, "battery_kw": -4.8}
        watts = max(0, 0 - 1100 - (-4800))
        self.assertEqual(watts, 3700)
        first = bms_seite._discharge_limit_amps(1100, live, settings)
        self.assertEqual(first, int(round(3700 / bms_seite.PACK_VOLT)))
        self.assertNotEqual(first, 0)
        self.assertLess(first, 340)
        self.assertNotEqual(first, MAX_DISCHARGE_AMPS)
        second = bms_seite._discharge_limit_amps(1100, live, settings)
        self.assertEqual(second, first)
        kept = bms_seite._discharge_limit_amps(1100, {"grid_kw": 0.0}, settings)
        self.assertEqual(kept, first)
        capped = bms_seite._discharge_limit_amps(
            0, {"grid_kw": 50.0, "battery_kw": 0.0}, {"install_max_discharge_a": 80}
        )
        self.assertEqual(capped, 80)

    def test_ha_release_does_not_touch_home_assistant(self):
        import inspect

        source = inspect.getsource(bms_seite._sync_ha_release)
        self.assertNotIn("ha_device_control", source)
        self.assertNotIn("192_168_1_176", source)
        seen = []

        def fake_read(entity):
            seen.append(entity)
            return ""

        settings = {"logger_ip": "10.0.0.10", "modbus_host": "10.0.0.10"}
        with mock.patch("ha_device_control.read_ha_entity_state", side_effect=fake_read), mock.patch(
            "ha_device_control.ha_service"
        ) as service:
            self.assertEqual(bms_seite._sync_ha_release(settings), [])
        self.assertEqual(seen, [])
        service.assert_not_called()

    def test_hold_program_stays_12000_and_zero_export_stays_20(self):
        values = _by_addr(_tou_program_writes(_item(), 100, 1, with_power=True))
        self.assertEqual(values[0x009A], TOU_HOLD_POWER_W)
        self.assertEqual(values[0x009F], TOU_HOLD_POWER_W)
        self.assertEqual(TOU_HOLD_POWER_W, 12000)
        released = _by_addr(_release_writes(_item()))
        self.assertEqual(released[0x0068], 20)
        self.assertEqual(bms_seite._idle_grid_w({}), 20)
        ceiling = {"program_power": [20000] * 6, "install_max_charge_a": 624}
        held = _by_addr(
            bms_seite._prepare_writes(
                _tou_program_writes(_item(), 100, 1, with_power=True),
                ceiling,
            )
        )
        self.assertEqual(held[0x009A], 12000)
        raised = _by_addr(
            bms_seite._prepare_writes([(0x009A, "Program 1 Power", 25000)], ceiling)
        )
        self.assertEqual(raised[0x009A], 20000)
        charge = _by_addr(
            bms_seite._prepare_writes(
                [(0x006C, "Battery Max Charging Current", 900), (0x0080, "Grid charge", 900)],
                ceiling,
            )
        )
        self.assertEqual(charge[0x006C], 624)
        self.assertEqual(charge[0x0080], 624)
        self.assertEqual(bms_seite._grid_charge_amps(40000, 624), 624)

    def test_last_register_value_wins_and_illegal_mode_is_dropped(self):
        rows = bms_seite._prepare_writes(
            [(0x006D, "Battery Max Discharging Current", 10), (0x006D, "Battery Max Discharging Current", 40)],
            {"install_max_discharge_a": 340},
        )
        self.assertEqual(rows, [(0x006D, "Battery Max Discharging Current", 40)])
        dropped = bms_seite._prepare_writes([(0x008E, "Work Mode", 5)], None)
        self.assertEqual(dropped, [])
        kept = _by_addr(
            bms_seite._prepare_writes(
                [(0x008E, "Work Mode", 2), (0x008E, "Work Mode", 7), (0x0073, "SOC", 140), (0x0073, "SOC", 40)],
                None,
            )
        )
        self.assertEqual(kept[0x008E], 2)
        self.assertEqual(kept[0x0073], 9)

    def test_three_phase_card_stays_without_link_and_single_phase_stays(self):
        base = bms_seite.INVERTERS["deye_hybrid"]
        seen = _control_item(base, {"name": "Keller", "model": "SUN-12K-SG04LP3"})
        self.assertEqual(seen["register"], 0x0068)
        self.assertEqual(seen["max_discharge_register"], 0x006D)
        self.assertEqual(seen["grid_peak_power_register"], 0x00BF)
        missing = _control_item(base, None)
        self.assertEqual(missing["register"], 0x0068)
        self.assertEqual(missing["max_discharge_register"], 0x006D)
        self.assertEqual(missing["grid_peak_power_register"], 0x00BF)
        self.assertEqual(missing["grid_peak_enable_register"], 0x00B2)
        self.assertEqual(missing["max_import_register"], 0x00E9)
        bms_seite._known_phase = None
        single = _control_item(base, {"name": "Mikro", "model": "einphasig"})
        self.assertEqual(single["register"], 0x0068)
        self.assertEqual(single["grid_peak_power_register"], 0x00BF)
        self.assertEqual(single["max_import_register"], 0x00E9)
        self.assertEqual(_control_item(base, None)["register"], 0x0068)
        bms_seite._known_phase = None
        named = _control_item(base, {"name": "SG04 Keller"})
        self.assertEqual(named["register"], 0x0068)

    def test_direct_l2_l3_keeps_three_phase_without_ha_link(self):
        """Ohne HA-Link erkennt die direkte API den Drehstrom-Hybrid."""
        import json
        import tempfile
        from pathlib import Path

        base = bms_seite.INVERTERS["deye_hybrid"]
        sensors = [
            {"name": "Grid Voltage L1", "value": 236.1},
            {"name": "Grid Voltage L2", "value": 224.2},
            {"name": "Grid Voltage L3", "value": 235.4},
            {"name": "Load L2 Power", "value": 246},
            {"name": "Load L3 Power", "value": 45},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            shadow = Path(tmp) / "bms_direct_shadow.json"
            shadow.write_text(
                json.dumps({"direct": {"source": "direct", "sensors": sensors}}),
                encoding="utf-8",
            )
            previous = bms_seite.DIRECT_SHADOW_PATH
            bms_seite.DIRECT_SHADOW_PATH = shadow
            bms_seite._known_phase = "single"
            try:
                self.assertTrue(bms_seite._three_phase(None))
                item = _control_item(base, None)
            finally:
                bms_seite.DIRECT_SHADOW_PATH = previous
                bms_seite._known_phase = None
        self.assertEqual(item["register"], 0x0068)
        self.assertEqual(item["grid_charge_register"], 0x0082)
        self.assertEqual(item["grid_charge_current_register"], 0x0080)
        self.assertEqual(item["time_of_use_register"], 0x0092)
        self.assertEqual(item["grid_peak_enable_register"], 0x00B2)
        self.assertEqual(item["grid_peak_power_register"], 0x00BF)
        self.assertEqual(item["max_discharge_register"], 0x006D)
        rows, _soc, _charging = _import_writes(
            item,
            300,
            {"grid_kw": 4.5, "battery_kw": 0.0, "load_kw": 4.5, "soc_percent": 60.0},
            16,
        )
        written = {int(addr) for addr, _name, _value in rows}
        self.assertIn(0x0092, written)
        self.assertIn(0x00BF, written)
        self.assertIn(0x0080, written)
        self.assertIn(0x0082, written)

    def test_single_phase_register_only_without_three_phase_evidence(self):
        base = bms_seite.INVERTERS["deye_hybrid"]
        bms_seite._known_phase = None
        previous = bms_seite.DIRECT_SHADOW_PATH
        bms_seite.DIRECT_SHADOW_PATH = bms_seite.BACKEND_DIR / "tests" / "_no_live_bms_shadow.json"
        try:
            single = _control_item(base, {"name": "Mikro", "model": "einphasig"})
            self.assertEqual(single["register"], 0x0068)
            self.assertEqual(single.get("grid_charge_register"), 0x0082)
            self.assertEqual(single.get("grid_peak_power_register"), 0x00BF)
            self.assertEqual(single.get("grid_peak_enable_register"), 0x00B2)
            self.assertEqual(single.get("max_import_register"), 0x00E9)
            self.assertEqual(single.get("time_of_use_register"), 0x0092)
        finally:
            bms_seite.DIRECT_SHADOW_PATH = previous
            bms_seite._known_phase = None

    def test_status_shows_three_phase_register_without_ha_link(self):
        import json
        import tempfile
        from pathlib import Path

        sensors = [
            {"name": "Grid Voltage L1", "value": 230.0},
            {"name": "Grid Voltage L2", "value": 231.0},
            {"name": "Grid Voltage L3", "value": 229.0},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            shadow = Path(tmp) / "shadow.json"
            shadow.write_text(json.dumps({"direct": {"sensors": sensors}}), encoding="utf-8")
            previous = bms_seite.DIRECT_SHADOW_PATH
            bms_seite.DIRECT_SHADOW_PATH = shadow
            bms_seite._known_phase = None
            try:
                with mock.patch.object(bms_seite, "load_settings", return_value={"inverter": "deye_hybrid", "target_grid_kw": 0.3, "peak_cap_kw": 0.3, "known_entry_ids": []}), mock.patch.object(
                    bms_seite, "resolve_ha_link", return_value=None
                ), mock.patch.object(bms_seite, "read_live", return_value={}), mock.patch.object(
                    bms_seite, "_ensure_writer", return_value=None
                ), mock.patch.object(bms_seite, "_load_log", return_value=[]):
                    payload = bms_seite.status(record=False)
            finally:
                bms_seite.DIRECT_SHADOW_PATH = previous
                bms_seite._known_phase = None
        self.assertIn("0x0068", payload["inverter"]["register_text"])
        self.assertNotIn("0x00CE", payload["inverter"]["register_text"])

    def test_failed_announcement_is_not_repeated_per_register(self):
        settings = {"modbus_host": "10.1.1.1", "logger_ip": "10.1.1.1", "logger_serial": 99}
        with mock.patch.object(bms_seite, "_unicast_discover", return_value=None) as discover:
            first = bms_seite._serial_for_logger("10.1.1.1", 0, settings)
            second = bms_seite._serial_for_logger("10.1.1.1", 0, settings)
            third = bms_seite._serial_for_logger("10.1.1.1", 0, settings)
        self.assertEqual(discover.call_count, 1)
        self.assertEqual((first, second, third), (99, 99, 99))

    def _settings(self):
        return {
            "modbus_host": "10.0.0.10",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "logger_ip": "10.0.0.10",
            "logger_serial": 5,
            "idle_grid_w": 20,
        }

    def test_old_readback_does_not_cause_a_second_write(self):
        bms_seite._confirmed[0x0068] = 20
        bms_seite._confirmed_at = 0.0
        with mock.patch("bms_seite.socket.create_connection") as connect:
            result = bms_seite._send_verified(self._settings(), 5, [(0x0068, "Zero Export", 20)], 20)
        connect.assert_not_called()
        self.assertIn("nichts neu geschrieben", result["write_text"])
        writes = {"n": 0}

        def fake_write(*_args, **_kwargs):
            writes["n"] += 1

        bms_seite._confirmed.clear()
        reads = iter([7, 20, 20])

        def fake_read(*_args, **_kwargs):
            return next(reads)

        with mock.patch("bms_seite.socket.create_connection", return_value=mock.Mock()), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch.object(bms_seite, "_write_on_sock", side_effect=fake_write), mock.patch.object(
            bms_seite, "_read_on_sock", side_effect=fake_read
        ), mock.patch.object(
            bms_seite.time, "sleep"
        ):
            result = bms_seite._send_verified(self._settings(), 5, [(0x0068, "Zero Export", 20)], 20)
        self.assertEqual(writes["n"], 1)
        self.assertEqual(bms_seite._confirmed[0x0068], 20)
        self.assertTrue(result["command_sent"])

    def test_field_setpoint_goes_to_0068_even_under_50w(self):
        self.assertEqual(bms_seite._grid_setpoint_word(0.3), 300)
        self.assertEqual(bms_seite._grid_setpoint_word(-0.3), -300)
        self.assertNotEqual(bms_seite._grid_setpoint_word(0.3), 20)
        bms_seite._confirmed.clear()
        bms_seite._confirmed[0x0068] = 300
        written = []

        def fake_write(*args, **_kwargs):
            written.append(int(args[6]))

        with mock.patch("bms_seite.socket.create_connection", return_value=mock.Mock()), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch.object(bms_seite, "_write_on_sock", side_effect=fake_write), mock.patch.object(
            bms_seite, "_read_on_sock", return_value=330
        ), mock.patch.object(bms_seite.time, "sleep"):
            result = bms_seite._send_verified(
                self._settings(), 5, [(0x0068, "Soll", bms_seite._grid_setpoint_word(0.33))], 330
            )
        self.assertNotIn("nichts neu geschrieben", result["write_text"])
        self.assertEqual(written[0], 330)
        self.assertNotIn(written[0], range(3199, 3274))

    def test_progressing_write_is_not_cut_at_twenty_seconds(self):
        """Jedes bestätigte Register setzt die 20 Sekunden neu. Die Grenze selbst bleibt 20."""
        self.assertEqual(bms_seite.WRITE_TICK_BUDGET_SEC, 20)
        self.assertEqual(bms_seite.WRITE_TICK_LIMIT_SEC, 40)
        clock = {"t": 1000.0}

        def mono():
            clock["t"] += 15.0
            return clock["t"]

        def verify(*args, **_kwargs):
            address, value = int(args[5]), int(args[7])
            bms_seite._confirmed[address] = value
            return True, ""

        def final_read(*args, **_kwargs):
            return int(bms_seite._confirmed.get(int(args[5]), 0))

        bms_seite._confirmed.clear()
        rows = [(0x0068, "Zero Export", 20), (0x006C, "Charge", 240), (0x00BF, "Peak", 390)]
        with mock.patch("bms_seite.socket.create_connection", return_value=mock.Mock()), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch.object(bms_seite, "_verify_register", side_effect=verify), mock.patch.object(
            bms_seite, "_read_on_sock", side_effect=final_read
        ), mock.patch.object(bms_seite.time, "monotonic", side_effect=mono), mock.patch.object(
            bms_seite.time, "sleep"
        ):
            result = bms_seite._send_verified(self._settings(), 5, rows, 20)
        self.assertTrue(result["command_sent"])
        self.assertNotIn("Timeout", result["write_text"])
        self.assertEqual(bms_seite._confirmed[0x00BF], 390)

    def test_stall_restores_registers_from_this_pass(self):
        """20 Sekunden ohne Fortschritt: angefangene Register zurück auf den alten Wert."""
        bms_seite._confirmed.clear()
        bms_seite._confirmed[0x0068] = 20
        calls = {"n": 0}

        def mono():
            calls["n"] += 1
            if calls["n"] <= 3:
                return 1000.0 + calls["n"]
            return 1000.0 + calls["n"] + 30.0

        def verify(*args, **_kwargs):
            bms_seite._confirmed[int(args[5])] = int(args[7])
            return True, ""

        restored = []

        def write(*args, **_kwargs):
            restored.append((int(args[5]), int(args[6])))

        rows = [(0x0068, "Zero Export", 30), (0x00BF, "Peak", 390)]
        with mock.patch("bms_seite.socket.create_connection", return_value=mock.Mock()), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch.object(bms_seite, "_verify_register", side_effect=verify), mock.patch.object(
            bms_seite, "_write_on_sock", side_effect=write
        ), mock.patch.object(
            bms_seite, "_read_on_sock", return_value=30
        ), mock.patch.object(bms_seite.time, "monotonic", side_effect=mono), mock.patch.object(
            bms_seite.time, "sleep"
        ):
            result = bms_seite._send_verified(self._settings(), 5, rows, 20)
        self.assertFalse(result["command_sent"])
        self.assertIn("angefangene Register zurückgesetzt", result["write_text"])
        self.assertEqual(restored, [(0x0068, 20)])
        self.assertEqual(bms_seite._confirmed[0x0068], 20)
        self.assertNotIn(0x00BF, bms_seite._confirmed)

    def test_final_pass_rewrites_max_charge_and_grid_charge_after_sequence(self):
        """Abschluss nach der Folge: 86 A / Netzladen AN werden erkannt und nachgeschrieben."""
        bms_seite._confirmed.clear()
        rewritten = []

        def verify(*args, **_kwargs):
            address, value = int(args[5]), int(args[7])
            bms_seite._confirmed[address] = value
            rewritten.append(address)
            return True, ""

        # Erste Abschlussrunde: Max-Laden/Netzladen wieder auf BMS-Wert. Danach Soll.
        sequences = {
            0x0068: [20, 20],
            0x006C: [86, 240],
            0x0082: [1, 0],
        }
        seen = {}

        def fake_read(*args, **_kwargs):
            address = int(args[5])
            index = seen.get(address, 0)
            seen[address] = index + 1
            values = sequences.get(address, [0])
            return values[min(index, len(values) - 1)]

        rows = [
            (0x0068, "Zero Export", 20),
            (0x006C, "Battery Max Charging Current", 240),
            (0x0082, "Battery Grid Charging", 0),
            (0x00BF, "Peak", 390),
        ]
        with mock.patch("bms_seite.socket.create_connection", return_value=mock.Mock()), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch.object(bms_seite, "_verify_register", side_effect=verify), mock.patch.object(
            bms_seite, "_read_on_sock", side_effect=fake_read
        ), mock.patch.object(bms_seite.time, "sleep"):
            result = bms_seite._send_verified(self._settings(), 5, rows, 20)
        self.assertTrue(result["command_sent"])
        # Erste Folge + Nachschreib für die beiden verworfenen Elektrikerwerte.
        self.assertIn(0x006C, rewritten)
        self.assertIn(0x0082, rewritten)
        self.assertGreaterEqual(rewritten.count(0x006C), 2)
        self.assertGreaterEqual(rewritten.count(0x0082), 2)
        self.assertEqual(bms_seite._confirmed[0x006C], 240)
        self.assertEqual(bms_seite._confirmed[0x0082], 0)

    def test_discarded_frame_is_sent_again(self):
        calls = {"n": 0}

        def fake_write(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("keine passende Logger-Antwort")

        with mock.patch("bms_seite.socket.create_connection", return_value=mock.Mock()), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch.object(bms_seite, "_write_on_sock", side_effect=fake_write), mock.patch.object(
            bms_seite, "_read_on_sock", return_value=20
        ), mock.patch.object(
            bms_seite.time, "sleep"
        ):
            result = bms_seite._send_verified(self._settings(), 5, [(0x0068, "Zero Export", 20)], 20)
        self.assertEqual(calls["n"], 2)
        self.assertTrue(result["command_sent"])
        self.assertEqual(bms_seite._confirmed[0x0068], 20)

        class Sock:
            def __init__(self):
                self.sent = []
                self.step = 0

            def sendall(self, data):
                self.sent.append(data)

            def settimeout(self, _timeout):
                return None

            def recv(self, _size):
                self.step += 1
                if self.step == 1:
                    frame = bytearray(40)
                    frame[0] = 0xA5
                    frame[1:3] = struct.pack("<H", 27)
                    frame[-1] = 0x15
                    frame[-2] = 0x00
                    if frame[-2] == (sum(frame[1:-2]) & 0xFF):
                        frame[-2] = 0xFF
                    return bytes(frame)
                if self.step == 2:
                    reply = bytearray.fromhex(
                        "a515001015dafb30dac6b002014e8ce403650b000059e216670103020014b84b9815"
                    )
                    reply[5] = self.sent[-1][5]
                    reply[-2] = sum(reply[1:-2]) & 0xFF
                    return bytes(reply)
                raise TimeoutError("timed out")

        sock = Sock()
        modbus = bms_seite._modbus_read_request(1, 0x0068, 1)
        words = bms_seite._solarman_exchange(
            "10.0.0.10", 8899, 1, modbus, bms_seite._accept_read(1, 1), sock=sock, timeout=1.0
        )
        self.assertEqual(bms_seite._words_from_read(words, 1), [20])
        self.assertGreaterEqual(len(sock.sent), 2)

    def test_write_block_uses_one_connection(self):
        sleeps = []
        sock = mock.Mock()
        def fake_read(*args, **_kwargs):
            return 20 if int(args[5]) == 0x0068 else 40

        with mock.patch("bms_seite.socket.create_connection", return_value=sock) as connect, mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ) as serial, mock.patch.object(bms_seite, "_write_on_sock"), mock.patch.object(
            bms_seite, "_read_on_sock", side_effect=fake_read
        ), mock.patch.object(
            bms_seite.time, "sleep", side_effect=lambda sec: sleeps.append(sec)
        ):
            result = bms_seite._send_verified(
                self._settings(),
                5,
                [(0x0068, "Zero Export", 20), (0x006D, "Battery Max Discharging Current", 40)],
                20,
            )
        connect.assert_called_once()
        serial.assert_called_once()
        sock.close.assert_called_once()
        self.assertIn(bms_seite.WRITE_REGISTER_GAP_SEC, sleeps)
        self.assertGreaterEqual(sleeps.count(bms_seite.READBACK_WAIT_SEC), 2)
        self.assertTrue(result["command_sent"])

    def test_program_soc_is_not_done_after_the_first_match(self):
        """Programm 4: erstes Rücklesen 15, das nächste wieder 100. Freigabe bleibt offen."""
        bms_seite._confirmed.clear()
        reads = {"n": 0}

        def fake_read(*args, **_kwargs):
            reads["n"] += 1
            if int(args[5]) == 0x00A9 and reads["n"] > 1:
                return 100
            return 15

        with mock.patch("bms_seite.socket.create_connection", return_value=mock.Mock()), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch.object(bms_seite, "_write_on_sock"), mock.patch.object(
            bms_seite, "_read_on_sock", side_effect=fake_read
        ), mock.patch.object(bms_seite.time, "sleep"):
            result = bms_seite._send_verified(
                self._settings(), 5, [(0x00A9, "Program 4 SOC", 15)], 15
            )
        self.assertFalse(result["command_sent"])
        self.assertIn("Abweichung", result["write_text"])

    def test_max_discharge_stays_off_the_wire_when_readback_matches(self):
        bms_seite._confirmed[0x006D] = 240
        with mock.patch.object(bms_seite, "read_holding", return_value=240), mock.patch(
            "bms_seite.socket.create_connection"
        ) as connect:
            result = bms_seite._send_verified(
                self._settings(), 5, [(0x006D, "Battery Max Discharging Current", 240)], 20
            )
        connect.assert_not_called()
        self.assertIn("nichts neu geschrieben", result["write_text"])

    def test_max_discharge_is_rewritten_when_readback_differs(self):
        bms_seite._confirmed[0x006D] = 240
        with mock.patch("bms_seite.socket.create_connection", return_value=mock.Mock()), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch.object(bms_seite, "read_holding", return_value=10), mock.patch.object(
            bms_seite, "_write_on_sock"
        ) as write, mock.patch.object(
            bms_seite, "_read_on_sock", return_value=240
        ), mock.patch.object(bms_seite.time, "sleep"):
            result = bms_seite._send_verified(
                self._settings(), 5, [(0x006D, "Battery Max Discharging Current", 240)], 20
            )
        self.assertEqual(write.call_count, 1)
        self.assertEqual(bms_seite._confirmed[0x006D], 240)
        self.assertTrue(result["command_sent"])

    def test_max_discharge_is_rewritten_once_when_the_read_fails(self):
        bms_seite._confirmed[0x006D] = 240
        with mock.patch.object(bms_seite, "read_holding", side_effect=OSError("getrennt")), mock.patch(
            "bms_seite.socket.create_connection", return_value=mock.Mock()
        ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=5), mock.patch.object(
            bms_seite, "_write_on_sock"
        ) as write, mock.patch.object(
            bms_seite, "_read_on_sock", return_value=240
        ), mock.patch.object(bms_seite.time, "sleep"):
            first = bms_seite._send_verified(
                self._settings(), 5, [(0x006D, "Battery Max Discharging Current", 240)], 20
            )
            bms_seite._confirmed[0x006D] = 240
            second = bms_seite._send_verified(
                self._settings(), 5, [(0x006D, "Battery Max Discharging Current", 240)], 20
            )
        self.assertTrue(first["command_sent"])
        self.assertEqual(write.call_count, 1)
        self.assertIn("nichts neu geschrieben", second["write_text"])
        with mock.patch.object(bms_seite, "read_holding", return_value=0), mock.patch(
            "bms_seite.socket.create_connection", return_value=mock.Mock()
        ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=5), mock.patch.object(
            bms_seite, "_write_on_sock"
        ) as again, mock.patch.object(
            bms_seite, "_read_on_sock", return_value=240
        ), mock.patch.object(bms_seite.time, "sleep"):
            bms_seite._send_verified(
                self._settings(), 5, [(0x006D, "Battery Max Discharging Current", 240)], 20
            )
        self.assertEqual(again.call_count, 1)
        self.assertNotEqual(bms_seite._confirmed.get(0x00A9), 15)


class CollapsedPurchaseHoldTests(unittest.TestCase):
    """Verworfener Zukauf: bestätigter Merker darf den Halt nicht überspringen, wenn das Netz ~0 ist."""

    def setUp(self):
        _reset_hold(None)
        bms_seite._known_phase = None
        bms_seite._confirmed.clear()
        bms_seite._confirmed_at = 0.0
        bms_seite._last_peak_flags = None
        bms_seite._needs_release = False
        bms_seite._release_sent = False
        bms_seite._release_attempts = 0
        bms_seite._release_pause_until = 0.0
        bms_seite._soc_floor_released = False

    def tearDown(self):
        bms_seite._known_phase = None
        bms_seite._confirmed.clear()
        bms_seite._last_peak_flags = None
        bms_seite._needs_release = False
        bms_seite._release_sent = False
        _reset_hold(None)

    def _settings(self, *, real_mode=True, soc_stop=False):
        return {
            "inverter": "deye_hybrid",
            "real_mode": real_mode,
            "linear_zukauf": True,
            "linear_hold": True,
            "planning_hold": False,
            "community_hold": False,
            "exchange_hold": False,
            "manual_off": False,
            "soc_stop": soc_stop,
            "release_pending": not real_mode,
            "program_soc": [15] * 6,
            "target_grid_kw": 6.4,
            "install_peak_shaving": 0,
            "install_grid_charge": 0,
            "install_grid_charge_a": 0,
            "install_max_import_w": 8000,
            "modbus_host": "10.0.0.10",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "logger_ip": "10.0.0.10",
            "logger_serial": 5,
            "known_entry_ids": [],
        }

    def _live(self, grid_kw, soc=23.0):
        return {"soc_percent": soc, "grid_kw": grid_kw, "battery_kw": -1.3, "load_kw": 1.3}

    def _assert_collapse_amps(self, values, live):
        """Verfehlter Zukauf: Ladestrom aus dem Bedarf mit Reserve, nie unter dem Soll-Strom."""
        cap = bms_seite._max_charge_a(self._settings())
        need = int(round(live["battery_kw"] * 1000)) + 6400 - int(round(live["grid_kw"] * 1000))
        wanted = bms_seite._amps_for(max(0, need) + bms_seite.CHARGE_RESERVE_W, cap)
        self.assertEqual(values[0x0080], min(cap, wanted))
        self.assertLessEqual(values[0x0080] * bms_seite.PACK_VOLT, max(0, need) + bms_seite.CHARGE_RESERVE_W + bms_seite.PACK_VOLT)

    def _run_write(self, settings, live, peak_flags):
        written = []

        def fake_write(*args, **_kwargs):
            written.append((int(args[5]), int(args[6])))

        def fake_read(*args, **_kwargs):
            address = int(args[5])
            for addr, value in reversed(written):
                if addr == address:
                    return value
            return 0

        link = {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3", "serial": 5}
        with mock.patch.object(bms_seite, "resolve_ha_link", return_value=link), mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=peak_flags
        ), mock.patch.object(bms_seite, "_persist_release_flag"), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch("bms_seite.socket.create_connection", return_value=mock.Mock()), mock.patch.object(
            bms_seite, "_write_on_sock", side_effect=fake_write
        ), mock.patch.object(bms_seite, "_read_on_sock", side_effect=fake_read), mock.patch.object(
            bms_seite.time, "sleep"
        ):
            result = bms_seite.apply_write(settings, {"target_grid_kw": settings["target_grid_kw"]}, live)
        return written, result

    def _seed_matching_hold(self, live, base_word):
        """Merker auf genau die Werte setzen, die der nächste Halt schreiben würde."""
        mask = 1 << bms_seite.GRID_PEAK_ENABLE_BIT
        _reset_hold(None)
        bms_seite._hold_mode = "charge"
        rows, _soc, _charging = bms_seite._import_writes(_item(), 6400, live, base_word)
        expected = _by_addr(rows)
        _reset_hold(None)
        bms_seite._confirmed.clear()
        bms_seite._last_peak_flags = None
        bms_seite._confirmed[0x0082] = 1
        bms_seite._confirmed[0x0080] = expected[0x0080]
        bms_seite._confirmed[0x00BF] = expected[0x00BF]
        bms_seite._confirmed[0x00B2] = base_word | mask
        return expected

    def test_stale_confirmed_hold_is_rewritten_when_grid_is_near_zero(self):
        # SoC 23 % über Sockel 15 %, Soll 6,4 kW, Zähler 0,01 kW. Merker behauptet den Halt schon.
        base = 0x2AEA
        mask = 1 << bms_seite.GRID_PEAK_ENABLE_BIT
        live = self._live(0.01)
        expected = self._seed_matching_hold(live, base)
        written, result = self._run_write(self._settings(), live, base)
        values = dict(written)
        self.assertEqual(values[0x0082], 1)
        self._assert_collapse_amps(values, live)
        self.assertEqual(values[0x00BF], expected[0x00BF])
        self.assertEqual(values[0x00B2], base | mask)
        self.assertEqual(values[0x00B2] & ~mask, base & ~mask)
        self.assertTrue(result["command_sent"])
        self.assertNotIn("nichts neu geschrieben", result["write_text"])

    def test_three_hundred_watts_at_a_high_setpoint_rewrites_the_hold(self):
        base = 0x2AEA
        mask = 1 << bms_seite.GRID_PEAK_ENABLE_BIT
        live = self._live(0.3)
        expected = self._seed_matching_hold(live, base)
        written, _result = self._run_write(self._settings(), live, base)
        values = dict(written)
        self.assertEqual(values[0x0082], 1)
        self._assert_collapse_amps(values, live)
        self.assertEqual(values[0x00BF], expected[0x00BF])
        self.assertEqual(values[0x00B2], base | mask)
        self.assertEqual(values[0x00B2] & ~mask, base & ~mask)

    def test_eight_hundred_watts_still_rewrites_a_high_setpoint(self):
        base = 0x2AEA
        mask = 1 << bms_seite.GRID_PEAK_ENABLE_BIT
        live = self._live(0.8)
        self._seed_matching_hold(live, base)
        written, _result = self._run_write(self._settings(), live, base)
        values = dict(written)
        self.assertEqual(values[0x0082], 1)
        self.assertEqual(values[0x00B2], base | mask)

    def test_meter_near_the_setpoint_does_not_rewrite_the_hold(self):
        base = 0x2AEA
        mask = 1 << bms_seite.GRID_PEAK_ENABLE_BIT
        # 6,0 kW bei 6,4 kW Soll ist kein verworfener Halt.
        live = {"soc_percent": 23.0, "grid_kw": 6.0, "battery_kw": 0.0, "load_kw": 6.0}
        self._seed_matching_hold(live, base)
        written, _result = self._run_write(self._settings(), live, base | mask)
        addrs = {addr for addr, _value in written}
        self.assertNotIn(0x0082, addrs)
        self.assertNotIn(0x00B2, addrs)

    def test_missing_peak_mask_does_not_write_bit_4_alone(self):
        live = self._live(0.3)
        self._seed_matching_hold(live, 0x2AEA)
        bms_seite._confirmed.pop(0x00B2, None)
        bms_seite._last_peak_flags = None
        written, _result = self._run_write(self._settings(), live, None)
        addrs = {addr for addr, _value in written}
        self.assertNotIn(0x00B2, addrs)
        self.assertIn(0x0082, addrs)

    def test_unread_peak_register_keeps_the_known_mask(self):
        base = 0x2AEA
        mask = 1 << bms_seite.GRID_PEAK_ENABLE_BIT
        live = self._live(0.01)
        self._seed_matching_hold(live, base)
        written, _result = self._run_write(self._settings(), live, None)
        values = dict(written)
        self.assertEqual(values[0x0082], 1)
        self.assertEqual(values[0x00B2], base | mask)
        self.assertEqual(values[0x00B2] & ~mask, base & ~mask)

    def test_planning_hold_rewrites_stale_registers_when_grid_is_low(self):
        base = 0x2AEA
        mask = 1 << bms_seite.GRID_PEAK_ENABLE_BIT
        live = {"soc_percent": 40.0, "grid_kw": 0.3, "battery_kw": -1.3, "load_kw": 1.3}
        expected = self._seed_matching_hold(live, base)
        settings = self._settings()
        settings["linear_zukauf"] = False
        settings["linear_hold"] = False
        settings["planning_hold"] = True
        written, _result = self._run_write(settings, live, base)
        values = dict(written)
        self.assertEqual(values[0x0082], 1)
        self._assert_collapse_amps(values, live)
        self.assertEqual(values[0x00BF], expected[0x00BF])
        self.assertEqual(values[0x00B2], base | mask)
        self.assertEqual(values[0x00B2] & ~mask, base & ~mask)

    def test_confirmed_hold_stays_skipped_when_the_meter_matches(self):
        peak = 0x2AEA | (1 << bms_seite.GRID_PEAK_ENABLE_BIT)
        bms_seite._confirmed[0x0082] = 1
        bms_seite._confirmed[0x00B2] = peak
        # Netz liegt auf dem Soll, die Batterie entlädt das Haus nicht. Der bestätigte Halt bleibt stehen.
        matching = {"soc_percent": 23.0, "grid_kw": 6.4, "battery_kw": 0.0, "load_kw": 6.4}
        written, _result = self._run_write(self._settings(), matching, peak)
        addrs = {addr for addr, _value in written}
        self.assertNotIn(0x0082, addrs)
        self.assertNotIn(0x00B2, addrs)

    def test_soc_39_rewrites_p3_start_and_program_then_reads_back(self):
        """SoC 39, Sockel 15, Soll 2,45 kW, Netz 0,01. Alter Merker gilt nicht."""
        settings = self._settings()
        settings["target_grid_kw"] = 2.45
        settings["planning_hold"] = True
        settings["linear_hold"] = False
        live = {
            "soc_percent": 39.0,
            "grid_kw": 0.01,
            "battery_kw": -1.55,
            "load_kw": 1.8,
        }
        bms_seite._confirmed[0x0082] = 1
        bms_seite._confirmed[0x00A6] = 100
        bms_seite._hold_mode = "discharge"
        written, result = self._run_write(settings, live, 10938)
        values = dict(written)
        self.assertGreater(values[0x007F], 39)
        self.assertLessEqual(values[0x007F], 100)
        self.assertEqual(values[0x00A6], 100)
        self.assertEqual(values[0x00AB], 100)
        self.assertEqual(values[0x00AC], 1)
        self.assertEqual(values[0x00B1], 1)
        self.assertEqual(values[0x0082], 1)
        self.assertGreater(values[0x0080], 0)
        self.assertEqual(values[0x00BF], 2450)
        self.assertNotIn(0x00E5, values)
        self.assertNotIn(0x0112, values)
        self.assertNotIn("nichts neu geschrieben", result["write_text"])
        self.assertNotIn("Alle Haltewerte bestätigt", result["write_text"])
        # Der Cache aus der Rücklesung wird verworfen, solange der Zähler unter dem Soll bleibt.
        self.assertNotIn(0x0082, bms_seite._confirmed)
        self.assertNotIn(0x007F, bms_seite._confirmed)

    def test_gap_above_the_linear_window_is_the_same_failed_hold(self):
        settings = self._settings()
        settings["target_grid_kw"] = 3.2
        settings["planning_hold"] = True
        settings["linear_hold"] = False
        # SoC 21 liegt im linearen Fenster, SoC 30 darüber. Beide Lücken werden neu geschrieben.
        for soc in (21.0, 30.0):
            _reset_hold(None)
            bms_seite._confirmed.clear()
            bms_seite._confirmed[0x0082] = 1
            live = {"soc_percent": soc, "grid_kw": 1.7, "battery_kw": -1.6, "load_kw": 1.8}
            written, result = self._run_write(settings, live, 0x2AEA)
            values = dict(written)
            self.assertEqual(values[0x0082], 1, soc)
            self.assertEqual(values[0x00BF], 3200, soc)
            self.assertGreater(values[0x007F], int(soc), soc)
            self.assertEqual(values[0x00A6], 100, soc)
            self.assertEqual(values[0x00AC], 1, soc)
            self.assertNotIn("Alle Haltewerte bestätigt", result["write_text"])

    def test_at_sockel_without_linear_does_not_raise_start_or_program_target(self):
        """Ohne Linearzukauf: am Sockel stoppt Schreiben, Programmziel bleibt Elektrikerwert."""
        settings = self._settings(real_mode=True)
        settings["linear_zukauf"] = False
        settings["linear_hold"] = False
        settings["target_grid_kw"] = 2.45
        settings["planning_hold"] = True
        live = {"soc_percent": 14.0, "grid_kw": 0.01, "battery_kw": -1.55, "load_kw": 1.8}
        saved = {}

        def remember(updates):
            saved.update(updates)
            merged = dict(settings)
            merged.update(updates)
            merged["real_mode"] = False
            merged["soc_stop"] = True
            merged["release_pending"] = True
            return merged

        written = []

        def fake_write(*args, **_kwargs):
            written.append((int(args[5]), int(args[6])))

        def fake_read(*args, **_kwargs):
            address = int(args[5])
            for addr, value in reversed(written):
                if addr == address:
                    return value
            return 0

        link = {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3", "serial": 5}
        bms_seite._needs_release = False
        with mock.patch.object(bms_seite, "save_settings", side_effect=remember), mock.patch.object(
            bms_seite, "resolve_ha_link", return_value=link
        ), mock.patch.object(bms_seite, "_read_peak_flags", return_value=0x2AEA), mock.patch.object(
            bms_seite, "_persist_release_flag"
        ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=5), mock.patch(
            "bms_seite.socket.create_connection", return_value=mock.Mock()
        ), mock.patch.object(bms_seite, "_write_on_sock", side_effect=fake_write), mock.patch.object(
            bms_seite, "_read_on_sock", side_effect=fake_read
        ), mock.patch.object(bms_seite.time, "sleep"), mock.patch.object(
            bms_seite, "_sync_ha_release", return_value=[]
        ), mock.patch.object(bms_seite, "_device_forces_grid_charge", return_value=False):
            bms_seite.apply_write(settings, {"target_grid_kw": 2.45}, live)
        values = dict(written)
        self.assertNotEqual(values.get(0x00A6), 100)
        self.assertNotEqual(values.get(0x007F), 15)
        self.assertFalse(saved.get("real_mode", True))

    def test_at_sockel_with_linear_keeps_writing_full_import(self):
        """Mit Linearzukauf: unter dem Sockel bleibt Schreiben an, Programmziel Zukauf."""
        settings = self._settings(real_mode=True)
        settings["target_grid_kw"] = 8.0
        settings["planning_hold"] = True
        live = {"soc_percent": 14.0, "grid_kw": 0.01, "battery_kw": -1.55, "load_kw": 1.8}
        saved = {}

        def remember(updates):
            saved.update(updates)
            settings.update(updates)
            return dict(settings)

        written = []

        def fake_write(*args, **_kwargs):
            written.append((int(args[5]), int(args[6])))

        def fake_read(*args, **_kwargs):
            address = int(args[5])
            for addr, value in reversed(written):
                if addr == address:
                    return value
            return 0

        link = {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3", "serial": 5}
        bms_seite._needs_release = False
        with mock.patch.object(bms_seite, "save_settings", side_effect=remember), mock.patch.object(
            bms_seite, "resolve_ha_link", return_value=link
        ), mock.patch.object(bms_seite, "_read_peak_flags", return_value=0x2AEA), mock.patch.object(
            bms_seite, "_persist_release_flag"
        ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=5), mock.patch(
            "bms_seite.socket.create_connection", return_value=mock.Mock()
        ), mock.patch.object(bms_seite, "_write_on_sock", side_effect=fake_write), mock.patch.object(
            bms_seite, "_read_on_sock", side_effect=fake_read
        ), mock.patch.object(bms_seite.time, "sleep"), mock.patch.object(
            bms_seite, "_sync_ha_release", return_value=[]
        ), mock.patch.object(bms_seite, "_device_forces_grid_charge", return_value=False):
            result = bms_seite.apply_write(settings, {"target_grid_kw": 8.0}, live)
        values = dict(written)
        self.assertNotIn("real_mode", saved)
        self.assertTrue(settings["real_mode"])
        self.assertEqual(values.get(0x00A6), 100)
        self.assertEqual(values.get(0x0082), 1)
        self.assertTrue(result["command_sent"])

    def test_stale_sample_is_not_used_for_setpoint_or_start(self):
        settings = self._settings()
        settings["target_grid_kw"] = 2.45
        settings["planning_hold"] = True
        live = {
            "soc_percent": 39.0,
            "grid_kw": 0.0,
            "battery_kw": -1.55,
            "load_kw": 1.8,
            "sampled_at": time.time() - bms_seite.SAMPLE_GAP_SEC - 5,
        }
        written, result = self._run_write(settings, live, 0x2AEA)
        self.assertEqual(written, [])
        self.assertFalse(result["command_sent"])
        self.assertIn("Schreibtakt", result["write_text"])

    def _release_writes(self, settings, live, peak_flags):
        captured = {}

        def send(_settings, _serial, writes, _raw):
            captured["writes"] = list(writes)
            return {"command_sent": True, "write_text": "Geschrieben und zurückgelesen: ok."}

        link = {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3", "serial": 5}
        bms_seite._needs_release = True
        bms_seite._release_sent = False
        with mock.patch.object(bms_seite, "resolve_ha_link", return_value=link), mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=peak_flags
        ), mock.patch.object(bms_seite, "_device_forces_grid_charge", return_value=False), mock.patch.object(
            bms_seite, "_send_verified", side_effect=send
        ), mock.patch.object(bms_seite, "_sync_ha_release", return_value=[]), mock.patch.object(
            bms_seite, "_persist_release_flag"
        ):
            bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
        return _by_addr(captured["writes"])

    def test_release_keeps_purchase_enables_while_soc_is_above_the_sockel(self):
        peak = 0x2AEA | (1 << bms_seite.GRID_PEAK_ENABLE_BIT)
        values = self._release_writes(self._settings(real_mode=False, soc_stop=True), self._live(0.01), peak)
        self.assertEqual(values[0x0082], 1)
        self.assertGreater(values[0x0080], 0)
        self.assertEqual(values[0x00BF], 6400)
        self.assertEqual(values[0x00B2], peak)
        mask = 1 << bms_seite.GRID_PEAK_ENABLE_BIT
        self.assertEqual(values[0x00B2] & ~mask, peak & ~mask)

    def test_release_keeps_purchase_enables_at_sockel_while_linear_on(self):
        """Unter dem Sockel mit Linearzukauf: Freigabe knipst Netzladen nicht aus."""
        peak = 0x2AEA | (1 << bms_seite.GRID_PEAK_ENABLE_BIT)
        values = self._release_writes(
            self._settings(real_mode=False, soc_stop=True),
            self._live(0.01, soc=14.0),
            peak,
        )
        self.assertEqual(values[0x0082], 1)
        self.assertGreater(values[0x0080], 0)
        self.assertEqual(values[0x00A6], 100)

    def test_release_turns_purchase_enables_off_at_the_sockel_without_linear(self):
        peak = 0x2AEA | (1 << bms_seite.GRID_PEAK_ENABLE_BIT)
        settings = self._settings(real_mode=False, soc_stop=True)
        settings["linear_zukauf"] = False
        settings["linear_hold"] = False
        values = self._release_writes(
            settings,
            self._live(0.01, soc=14.0),
            peak,
        )
        self.assertEqual(values[0x0082], 0)
        self.assertEqual(values[0x00B2] & (1 << bms_seite.GRID_PEAK_ENABLE_BIT), 0)

    def test_grid_above_target_keeps_discharge_without_grid_charge_bit(self):
        """SoC 93, Soll 0,46 kW, Netz 6,8 kW: Entladen bleibt möglich, kein Netz-Laden."""
        settings = self._settings()
        settings["target_grid_kw"] = 0.46
        settings["program_soc"] = [15] * 6
        live = {
            "soc_percent": 93.0,
            "grid_kw": 6.8,
            "battery_kw": 0.014,
            "load_kw": 6.8,
        }
        written, _result = self._run_write(settings, live, 0x2AEA)
        values = dict(written)
        self.assertEqual(values[0x00A6], 15)
        self.assertEqual(values[0x00AB], 15)
        self.assertEqual(values[0x00AC], 0)
        self.assertEqual(values[0x00B1], 0)
        self.assertEqual(values[0x0082], 0)
        self.assertNotIn(0x007F, values)
        self.assertGreater(values[0x006D], 0)
        self.assertIsNotNone(bms_seite._tou_throttle_w)

    def test_collapsed_grid_under_target_still_enables_grid_charge(self):
        """Gegenprobe: Netz unter dem Soll und collapsed. Grid/100 und Netz-Laden bleiben."""
        settings = self._settings()
        settings["target_grid_kw"] = 0.46
        settings["program_soc"] = [15] * 6
        live = {
            "soc_percent": 93.0,
            "grid_kw": 0.0,
            "battery_kw": -0.2,
            "load_kw": 0.4,
        }
        self.assertTrue(bms_seite._grid_collapsed_under_target(460, live))
        written, _result = self._run_write(settings, live, 0x2AEA)
        values = dict(written)
        self.assertEqual(values[0x00A6], 100)
        self.assertEqual(values[0x00AC], 1)
        self.assertEqual(values[0x0082], 1)
        self.assertGreater(values[0x007F], 93)


class GridPurchaseSurvivesTests(unittest.TestCase):
    """Zukauf: über dem Fenster schreiben, im Fenster halten, am Sockel mit Linearzukauf voll zukaufen."""

    def setUp(self):
        _reset_hold(None)
        bms_seite._confirmed.clear()
        bms_seite._confirmed_at = 0.0
        bms_seite._last_peak_flags = None
        bms_seite._needs_release = False
        bms_seite._release_sent = False
        bms_seite._release_attempts = 0
        bms_seite._release_pause_until = 0.0
        bms_seite._soc_floor_released = False

    def tearDown(self):
        bms_seite._confirmed.clear()
        bms_seite._last_peak_flags = None
        bms_seite._needs_release = False
        bms_seite._release_sent = False
        _reset_hold(None)

    def _settings(self, soc_stop=False, real_mode=False, target_kw=0.0):
        return {
            "inverter": "deye_hybrid",
            "real_mode": real_mode,
            "linear_zukauf": True,
            "linear_hold": False,
            "planning_hold": False,
            "community_hold": False,
            "exchange_hold": False,
            "manual_off": False,
            "soc_stop": soc_stop,
            "release_pending": not real_mode,
            "program_soc": [13] * 6,
            "program_time": [0, 600, 1200, 1800, 2200, 2300],
            "program_power": [20000] * 6,
            "program_charging": [0] * 6,
            "target_grid_kw": target_kw,
            "install_peak_shaving": 0,
            "install_grid_charge": 0,
            "install_grid_charge_a": 70,
            "install_max_import_w": 20000,
            "idle_grid_w": 20,
            "modbus_host": "10.0.0.10",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "logger_ip": "10.0.0.10",
            "logger_serial": 5,
            "known_entry_ids": [],
        }

    def _remember(self, settings):
        def remember(updates):
            merged = dict(settings)
            merged.update(updates)
            settings.clear()
            settings.update(merged)
            return merged

        return remember

    def _written(self, settings, live, peak_flags=0x2AEA):
        written = []

        def fake_write(*args, **_kwargs):
            written.append((int(args[5]), int(args[6])))

        def fake_read(*args, **_kwargs):
            address = int(args[5])
            for addr, value in reversed(written):
                if addr == address:
                    return value
            return 0

        link = {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3", "serial": 5}
        with mock.patch.object(bms_seite, "resolve_ha_link", return_value=link), mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=peak_flags
        ), mock.patch.object(bms_seite, "_persist_release_flag"), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch.object(bms_seite, "_device_forces_grid_charge", return_value=False), mock.patch.object(
            bms_seite, "_sync_ha_release", return_value=[]
        ), mock.patch(
            "bms_seite.socket.create_connection", return_value=mock.Mock()
        ), mock.patch.object(
            bms_seite, "_write_on_sock", side_effect=fake_write
        ), mock.patch.object(bms_seite, "_read_on_sock", side_effect=fake_read), mock.patch.object(
            bms_seite.time, "sleep"
        ):
            result = bms_seite.apply_write(
                settings, {"target_grid_kw": settings.get("target_grid_kw") or 0}, live
            )
        return written, result

    def test_soc_30_recommendation_writes_grid_charge(self):
        """Über dem Fenster schreibt die Empfehlung Netzladen, nicht die Freigabe mit 0x0082 = 0."""
        settings = self._settings(soc_stop=True, real_mode=False, target_kw=18.0)
        live = {"soc_percent": 30.0, "grid_kw": 0.0, "battery_kw": -4.0, "load_kw": 4.0}
        with mock.patch(
            "energie_steuerung.load_settings", return_value={"algorithmische_planung": True}
        ), mock.patch(
            "grundverbrauch_rechner.recommended_import_kw", return_value=3.0
        ), mock.patch.object(bms_seite, "save_settings", side_effect=self._remember(settings)):
            planned = bms_seite.apply_planning_hold(settings, live)
            stayed = bms_seite.apply_linear_zukauf(planned, live)
        self.assertTrue(stayed["real_mode"])
        self.assertTrue(stayed["planning_hold"])
        self.assertFalse(stayed["soc_stop"])
        self.assertEqual(stayed["target_grid_kw"], 3.0)
        self.assertFalse(stayed["linear_hold"])
        written, result = self._written(stayed, live)
        values = dict(written)
        self.assertEqual(values[0x0082], 1)
        self.assertGreater(values[0x0080], 0)
        self.assertTrue(result["command_sent"])

    def test_soc_20_holds_ramp_when_grundverbrauch_is_zero_and_soc_stop(self):
        """Im Fenster 13–23 % bleibt die Rampe, auch bei Grundverbrauch 0 und gesetztem soc_stop."""
        settings = self._settings(soc_stop=True, real_mode=False, target_kw=0.0)
        live = {"soc_percent": 20.0, "grid_kw": 0.0, "battery_kw": -6.0, "load_kw": 6.0}
        ramp = bms_seite.netzbezug_soc_rampe_kw(20, 13, 20000)
        self.assertEqual(ramp, 6.0)
        with mock.patch("grundverbrauch_rechner.recommended_import_kw", return_value=0):
            self.assertIsNone(bms_seite._grundverbrauch_floor_kw())
        with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=0.0), mock.patch.object(
            bms_seite, "save_settings", side_effect=self._remember(settings)
        ):
            held = bms_seite.apply_linear_zukauf(settings, live)
        self.assertTrue(held["real_mode"])
        self.assertTrue(held["linear_hold"])
        self.assertFalse(held["soc_stop"])
        self.assertEqual(held["target_grid_kw"], ramp)
        self.assertNotEqual(held["target_grid_kw"], 0)
        written, result = self._written(held, live)
        values = dict(written)
        self.assertEqual(values[0x0082], 1)
        self.assertGreater(values[0x0080], 0)
        self.assertTrue(result["command_sent"])

    def test_soc_13_full_import_while_linear_on(self):
        """Am Programm-Sockel 13 % mit Linearzukauf: voller Zukauf, Schreiben bleibt an."""
        settings = self._settings(soc_stop=False, real_mode=True, target_kw=6.0)
        settings["linear_hold"] = True
        live = {"soc_percent": 13.0, "grid_kw": 0.0, "battery_kw": -2.0, "load_kw": 2.0}
        with mock.patch.object(bms_seite, "_grundverbrauch_floor_kw", return_value=None), mock.patch.object(
            bms_seite, "save_settings", side_effect=self._remember(settings)
        ):
            gated = bms_seite.apply_soc_gate(settings, live)
            held = bms_seite.apply_linear_zukauf(gated, live)
        self.assertTrue(gated["real_mode"])
        self.assertFalse(gated["soc_stop"])
        self.assertTrue(held["linear_hold"])
        self.assertTrue(held["real_mode"])
        self.assertEqual(held["target_grid_kw"], 20.0)
        self.assertEqual(bms_seite.netzbezug_soc_rampe_kw(13, 13, 20000), 20.0)
        written, result = self._written(held, live)
        values = dict(written)
        self.assertEqual(values[0x0082], 1)
        self.assertGreater(values[0x0080], 0)
        self.assertTrue(result["command_sent"])

    def test_soc_13_stops_when_linear_off(self):
        """Am Programm-Sockel 13 % ohne Linearzukauf stoppt der Zukauf."""
        settings = self._settings(soc_stop=False, real_mode=True, target_kw=6.0)
        settings["linear_zukauf"] = False
        settings["linear_hold"] = False
        live = {"soc_percent": 13.0, "grid_kw": 0.0, "battery_kw": -2.0, "load_kw": 2.0}
        with mock.patch.object(bms_seite, "save_settings", side_effect=self._remember(settings)):
            stopped = bms_seite.apply_soc_gate(settings, live)
            released = bms_seite.apply_linear_zukauf(stopped, live)
        self.assertFalse(stopped["real_mode"])
        self.assertTrue(stopped["soc_stop"])
        self.assertFalse(released["linear_hold"])
        self.assertFalse(released["real_mode"])
        bms_seite._needs_release = True
        bms_seite._release_sent = False
        released["release_pending"] = True
        written, _result = self._written(released, live)
        values = dict(written)
        self.assertEqual(values[0x0082], 0)

    def test_ha_read_error_does_not_clear_grid_charge_while_linear_holds(self):
        """Unbekanntes HA-Rücklesen setzt 0x0082 nicht auf 0, solange der Linearzukauf gilt."""
        settings = self._settings(soc_stop=True, real_mode=False, target_kw=6.0)
        settings["linear_hold"] = True
        live = {"soc_percent": 20.0, "grid_kw": 0.0, "battery_kw": -6.0, "load_kw": 6.0}
        bms_seite._needs_release = True
        bms_seite._release_sent = False
        ha_error = "switch.10_0_0_10_battery_grid_charging: Soll off, gelesen unbekannt"
        written = []

        def fake_write(*args, **_kwargs):
            written.append((int(args[5]), int(args[6])))

        def fake_read(*args, **_kwargs):
            address = int(args[5])
            for addr, value in reversed(written):
                if addr == address:
                    return value
            return 0

        link = {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3", "serial": 5}
        with mock.patch.object(bms_seite, "resolve_ha_link", return_value=link), mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=0x2AEA
        ), mock.patch.object(bms_seite, "_persist_release_flag"), mock.patch.object(
            bms_seite, "_serial_for_logger", return_value=5
        ), mock.patch.object(bms_seite, "_device_forces_grid_charge", return_value=False), mock.patch.object(
            bms_seite, "_sync_ha_release", return_value=[ha_error]
        ), mock.patch("bms_seite.socket.create_connection", return_value=mock.Mock()), mock.patch.object(
            bms_seite, "_write_on_sock", side_effect=fake_write
        ), mock.patch.object(bms_seite, "_read_on_sock", side_effect=fake_read), mock.patch.object(
            bms_seite.time, "sleep"
        ):
            first = bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
            self.assertEqual(dict(written)[0x0082], 1)
            self.assertTrue(first["command_sent"])
            written.clear()
            second = bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
        self.assertNotIn(0x0082, {addr for addr, _value in written})
        self.assertNotIn("0x0082", second.get("write_text") or "")
        self.assertIn("nichts geschrieben", second.get("write_text") or "")


class CloudForceChargeTests(unittest.TestCase):
    """Deye-App-Zwangsladen bleibt, auch wenn Planung händisch aus geht."""

    def setUp(self):
        bms_seite._needs_release = False
        bms_seite._release_sent = False
        bms_seite._release_attempts = 0
        bms_seite._release_pause_until = 0.0
        bms_seite._soc_floor_released = False
        _reset_hold(None)

    def tearDown(self):
        bms_seite._needs_release = False
        bms_seite._release_sent = False
        _reset_hold(None)

    def _settings(self):
        return {
            "inverter": "deye_hybrid",
            "real_mode": False,
            "release_pending": True,
            "soc_stop": True,
            "linear_zukauf": False,
            "linear_hold": False,
            "planning_hold": False,
            "community_hold": False,
            "exchange_hold": False,
            "manual_off": False,
            "program_soc": [13] * 6,
            "program_power": [20000] * 6,
            "program_charging": [0, 0, 0, 0, 0, 0],
            "install_grid_charge": 0,
            "install_grid_charge_a": 70,
            "target_grid_kw": 0.0,
            "modbus_host": "10.0.0.10",
            "modbus_port": 8899,
            "modbus_unit": 1,
            "logger_ip": "10.0.0.10",
            "logger_serial": 5,
            "known_entry_ids": [],
        }

    def _run(self, settings, live, *, cloud=False, ha_error=None, arm=True):
        captured = []

        def send(_settings, _serial, writes, _raw):
            captured.append(list(writes))
            return {"command_sent": True, "write_text": "Geschrieben und zurückgelesen: ok."}

        link = {"lookup": "sg04lp3", "model": "SUN-12K-SG04LP3", "serial": 5}
        if arm:
            bms_seite._needs_release = True
            bms_seite._release_sent = False
        with mock.patch.object(bms_seite, "resolve_ha_link", return_value=link), mock.patch.object(
            bms_seite, "_read_peak_flags", return_value=0x2AEA
        ), mock.patch.object(bms_seite, "_device_forces_grid_charge", return_value=cloud), mock.patch.object(
            bms_seite, "_send_verified", side_effect=send
        ), mock.patch.object(
            bms_seite, "_sync_ha_release", return_value=[ha_error] if ha_error else []
        ), mock.patch.object(bms_seite, "_persist_release_flag"):
            result = bms_seite.apply_write(settings, {"target_grid_kw": 0}, live)
        return captured, result

    def test_ha_read_error_ends_release_and_does_not_rewrite_grid_charge(self):
        settings = self._settings()
        live = {"soc_percent": 40.0, "grid_kw": 0.0, "battery_kw": 0.0, "load_kw": 1.0}
        ha_error = "switch.10_0_0_10_battery_grid_charging: Soll off, gelesen unbekannt"
        captured, first = self._run(settings, live, cloud=False, ha_error=ha_error)
        self.assertTrue(first["command_sent"])
        self.assertFalse(settings["release_pending"])
        self.assertTrue(bms_seite._release_sent)
        self.assertEqual(_by_addr(captured[0])[0x0082], 0)
        again, second = self._run(settings, live, cloud=False, ha_error=ha_error, arm=False)
        self.assertEqual(again, [])
        self.assertIn("nichts geschrieben", second.get("write_text") or "")

    def test_manual_planning_off_keeps_cloud_force_charge(self):
        settings = self._settings()
        settings["real_mode"] = True
        settings["planning_hold"] = True
        settings["release_pending"] = False

        def remember(updates):
            merged = dict(settings)
            merged.update(updates)
            settings.clear()
            settings.update(merged)
            return merged

        with mock.patch(
            "energie_steuerung.load_settings", return_value={"algorithmische_planung": False}
        ), mock.patch.object(bms_seite, "save_settings", side_effect=remember):
            stopped = bms_seite.apply_planning_hold(settings)
        self.assertFalse(stopped["real_mode"])
        self.assertFalse(stopped["planning_hold"])
        stopped["release_pending"] = True
        live = {"soc_percent": 40.0, "grid_kw": 1.0, "battery_kw": 2.0, "load_kw": 1.0}
        captured, result = self._run(stopped, live, cloud=True)
        self.assertTrue(result["command_sent"])
        values = _by_addr(captured[0])
        self.assertNotIn(0x0082, values)
        for address in range(0x00AC, 0x00B2):
            self.assertNotIn(address, values)

    def test_own_purchase_hold_still_sets_grid_charge(self):
        settings = self._settings()
        settings["linear_zukauf"] = True
        settings["linear_hold"] = True
        settings["target_grid_kw"] = 6.0
        settings["install_max_import_w"] = 20000
        live = {"soc_percent": 20.0, "grid_kw": 0.0, "battery_kw": -6.0, "load_kw": 6.0}
        captured, result = self._run(settings, live, cloud=True)
        self.assertTrue(result["command_sent"])
        self.assertEqual(_by_addr(captured[0])[0x0082], 1)

    def test_manual_off_writes_electrician_grid_charge_off(self):
        """BMS händisch aus: Netzladen und Programm-Laden gehen auf den Elektrikerstand, auch wenn sie gerade an sind."""
        settings = self._settings()
        settings["manual_off"] = True
        settings["linear_zukauf"] = True
        settings["install_max_import_w"] = 20000
        live = {"soc_percent": 20.0, "grid_kw": 6.0, "battery_kw": 2.0, "load_kw": 1.0}
        captured, result = self._run(settings, live, cloud=True)
        self.assertTrue(result["command_sent"])
        self.assertFalse(settings["release_pending"])
        values = _by_addr(captured[0])
        self.assertEqual(values[0x0082], 0)
        self.assertEqual(values[0x00AC], 0)
        self.assertEqual(values[0x00B1], 0)

    def test_sockel_writes_electrician_grid_charge_off(self):
        """Bei 13 % wird Netzladen aus geschrieben, auch wenn der Wechselrichter es gerade an hat."""
        settings = self._settings()
        live = {"soc_percent": 13.0, "grid_kw": 0.0, "battery_kw": 1.0, "load_kw": 1.0}
        captured, result = self._run(settings, live, cloud=True)
        self.assertTrue(result["command_sent"])
        values = _by_addr(captured[0])
        self.assertEqual(values[0x0082], 0)
        self.assertEqual(values[0x00AC], 0)
        self.assertEqual(values[0x00B1], 0)


class MargaretaChargeSpikeTests(unittest.TestCase):
    """Nachtladen darf den Netz-Soll nicht taktweise um mehrere Kilowatt überschreiten."""

    def setUp(self):
        _reset_hold(None)

    def test_night_charge_under_target_does_not_write_110a(self):
        live = {
            "grid_kw": 2.2,
            "battery_kw": -0.06,
            "load_kw": 2.2,
            "pv_kw": 0.0,
            "soc_percent": 70.0,
        }
        rows, _soc, _charging = _import_writes(_item(), 2700, live, 16)
        values = _by_addr(rows)
        self.assertEqual(values[0x00BF], 2700)
        self.assertNotEqual(values[0x0080], 110)
        self.assertLess(values[0x0080], 110)
        need = bms_seite._battery_need_w(2700, live)
        self.assertIsNotNone(need)
        self.assertLessEqual(
            values[0x0080] * bms_seite.PACK_VOLT,
            max(0, need) + bms_seite.CHARGE_RESERVE_W + bms_seite.PACK_VOLT,
        )
        # 2,2 kW Netz plus diese Ladeleistung bleibt nahe am Soll, nicht bei 6,6 kW.
        self.assertLess(2200 + values[0x0080] * bms_seite.PACK_VOLT, 2700 + 1500)

    def test_grid_far_over_target_drops_charge_current_immediately(self):
        live = {
            "grid_kw": 6.6,
            "battery_kw": 5.4,
            "load_kw": 1.2,
            "pv_kw": 0.0,
            "soc_percent": 70.0,
        }
        bms_seite._commanded_amps = 110
        rows, _soc, _charging = _import_writes(_item(), 2700, live, 16)
        values = _by_addr(rows)
        self.assertLess(values[0x0080], 110)
        self.assertLess(values[0x0080] * bms_seite.PACK_VOLT, 5000)
        self.assertNotEqual(bms_seite._hold_mode, "halten")

    def test_tick_under_target_after_overshoot_does_not_return_to_110a(self):
        over = {
            "grid_kw": 6.6,
            "battery_kw": 5.4,
            "load_kw": 1.2,
            "pv_kw": 0.0,
            "soc_percent": 70.0,
        }
        under = {
            "grid_kw": 2.2,
            "battery_kw": -0.06,
            "load_kw": 2.2,
            "pv_kw": 0.0,
            "soc_percent": 70.0,
        }
        first, _soc, _charging = _import_writes(_item(), 2700, over, 16)
        dropped = _by_addr(first)[0x0080]
        second, _soc, _charging = _import_writes(_item(), 2700, under, 16)
        raised = _by_addr(second)[0x0080]
        self.assertLess(dropped, 110)
        self.assertLess(raised, 110)
        self.assertLessEqual(raised, dropped + bms_seite.AMP_STEP_UP)

    def test_limited_charge_does_not_need_timeseries_smoothing(self):
        """Die Zeitreihe bleibt der Messwert. Die Zacke verschwindet nur, wenn der Strom begrenzt ist."""
        live = {"grid_kw": 2.2, "battery_kw": -0.06, "pv_kw": 0.0, "soc_percent": 70.0}
        amps = _needed_charge_amps(2700, live)
        self.assertLess(amps, 110)
        projected_grid_w = 2200 + max(0, amps * bms_seite.PACK_VOLT - 60)
        self.assertLess(projected_grid_w, 6600)
        self.assertLess(abs(projected_grid_w - 2700), 1500)


if __name__ == "__main__":
    unittest.main()
