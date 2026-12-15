# -*- coding: utf-8 -*-
"""Automatische BMS-Wiederherstellung: nur echter Hänger, keine Last-Abweichung."""
from __future__ import annotations

import time
import unittest
from unittest import mock

import bms_seite


class BmsRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        bms_seite.reset_bms_recovery_state()
        bms_seite._confirmed.clear()
        bms_seite._store_direct_registers({})

    def tearDown(self) -> None:
        bms_seite.reset_bms_recovery_state()
        bms_seite._confirmed.clear()
        bms_seite._store_direct_registers({})

    def _settings(self, *, target_kw=2.4, real_mode=True, linear_hold=True, planning_hold=True):
        return {
            "inverter": "deye_hybrid",
            "real_mode": real_mode,
            "manual_off": False,
            "linear_zukauf": True,
            "linear_hold": linear_hold,
            "planning_hold": planning_hold,
            "community_hold": False,
            "exchange_hold": False,
            "target_grid_kw": target_kw,
            "program_soc": [15] * 6,
            "known_entry_ids": [],
        }

    def _regs(self, sampled_at: float, peak_w: str = "2400") -> dict:
        return {"sampled_at": sampled_at, "peak_w": peak_w, "source": "direct"}

    def test_stale_threshold_is_thirty_ticks(self) -> None:
        self.assertEqual(bms_seite.REGISTER_STALE_TICKS, 30)

    def test_fresh_register_snapshot_does_not_count_as_hang(self) -> None:
        settings = self._settings()
        t0 = time.time()
        self.assertIsNone(bms_seite.note_register_hang_check(settings, self._regs(t0)))
        self.assertIsNone(bms_seite.note_register_hang_check(settings, self._regs(t0 + 1)))
        self.assertEqual(bms_seite._register_stale_ticks, 0)

    def test_unchanged_register_triggers_after_thirty_ticks(self) -> None:
        settings = self._settings()
        frozen = self._regs(1000.0, peak_w="750")
        self.assertIsNone(bms_seite.note_register_hang_check(settings, frozen))
        for _ in range(bms_seite.REGISTER_STALE_TICKS - 1):
            self.assertIsNone(bms_seite.note_register_hang_check(settings, frozen))
        reason = bms_seite.note_register_hang_check(settings, frozen)
        self.assertIsNotNone(reason)
        self.assertIn("30", reason)
        self.assertIn("unverändert", reason)

    def test_register_refresh_clears_stale_streak(self) -> None:
        settings = self._settings()
        frozen = self._regs(1000.0)
        bms_seite.note_register_hang_check(settings, frozen)
        for _ in range(10):
            bms_seite.note_register_hang_check(settings, frozen)
        self.assertEqual(bms_seite._register_stale_ticks, 10)
        self.assertIsNone(bms_seite.note_register_hang_check(settings, self._regs(1001.0)))
        self.assertEqual(bms_seite._register_stale_ticks, 0)

    def test_load_swing_same_sampled_at_still_needs_thirty_ticks(self) -> None:
        """Last kann schwanken; ohne frisches sampled_at zählt nur der Hänger-Zähler."""
        settings = self._settings(target_kw=2.4)
        stamp = 2000.0
        self.assertIsNone(bms_seite.note_register_hang_check(settings, self._regs(stamp, "750")))
        for _ in range(5):
            # Anderer peak_w, gleicher sampled_at → Snapshot gilt als unverändert.
            self.assertIsNone(bms_seite.note_register_hang_check(settings, self._regs(stamp, "2400")))
        self.assertEqual(bms_seite._register_stale_ticks, 5)

    def test_inactive_bms_does_not_watch_registers(self) -> None:
        settings = self._settings(real_mode=False, linear_hold=False, planning_hold=False)
        settings["linear_zukauf"] = False
        frozen = self._regs(1000.0)
        for _ in range(bms_seite.REGISTER_STALE_TICKS + 2):
            self.assertIsNone(bms_seite.note_register_hang_check(settings, frozen))
        self.assertEqual(bms_seite._register_stale_ticks, 0)

    def test_prepare_recovery_keeps_purchase_hold_and_skips_electrician(self) -> None:
        settings = self._settings(target_kw=2.4)
        bms_seite._confirmed[0x00BF] = 750
        bms_seite._confirmed[0x0082] = 1
        prepared = bms_seite.prepare_bms_recovery(settings)
        self.assertTrue(prepared["purchase_hold"])
        self.assertTrue(prepared["electrician_untouched"])
        self.assertTrue(prepared["real_mode"])
        self.assertTrue(prepared["linear_hold"])
        self.assertTrue(prepared["planning_hold"])
        self.assertNotIn(0x00BF, bms_seite._confirmed)

    def test_recover_on_write_path_hang_keeps_holds(self) -> None:
        settings = self._settings(target_kw=2.4)
        with mock.patch.object(bms_seite, "_relaunch_app") as relaunch:
            ok = bms_seite.recover_bms_service("Schreibpfad hängt", settings)
        self.assertTrue(ok)
        relaunch.assert_called_once_with("Schreibpfad hängt")
        self.assertTrue(settings["linear_hold"])
        self.assertTrue(settings["planning_hold"])
        self.assertTrue(settings["real_mode"])

    def test_recover_on_stale_registers_uses_thirty_tick_reason(self) -> None:
        settings = self._settings()
        frozen = self._regs(3000.0, peak_w="750")
        with mock.patch.object(bms_seite, "_relaunch_app") as relaunch:
            self.assertIsNone(bms_seite.note_register_hang_check(settings, frozen))
            for _ in range(bms_seite.REGISTER_STALE_TICKS - 1):
                self.assertIsNone(bms_seite.note_register_hang_check(settings, frozen))
            reason = bms_seite.note_register_hang_check(settings, frozen)
            self.assertIsNotNone(reason)
            bms_seite.recover_bms_service(reason, settings)
        relaunch.assert_called_once()
        self.assertIn("30", relaunch.call_args.args[0])
        self.assertTrue(settings["linear_hold"])

    def test_writer_tick_stall_still_detected(self) -> None:
        bms_seite._tick_began = 10.0
        bms_seite._tick_finished = 0.0
        self.assertFalse(bms_seite._writer_tick_stalled(20.0))
        self.assertTrue(bms_seite._writer_tick_stalled(60.0))
        bms_seite._tick_began = 0.0
        bms_seite._tick_finished = 0.0


if __name__ == "__main__":
    unittest.main()
