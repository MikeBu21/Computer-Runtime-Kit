# -*- coding: utf-8 -*-
"""Wechselrichter-Liste: Scan-Markierung ohne Netzwerk."""
import unittest
from unittest import mock

import bms_seite
from bms_seite import annotate_discovery


class TrackedInverterDiscoveryTests(unittest.TestCase):
    def test_marks_known_mac_and_keeps_new_ones(self):
        found = [
            {"ip": "192.168.1.176", "mac": "D4:27:87:0A:D7:B4", "serial": 2965822000},
            {"ip": "192.168.1.50", "mac": "aa:bb:cc:dd:ee:ff", "serial": 123},
        ]
        tracked = [{"mac": "d4:27:87:0a:d7:b4", "control": True}]
        marked = annotate_discovery(found, tracked)
        by_mac = {item["mac"]: item for item in marked}
        self.assertTrue(by_mac["d4:27:87:0a:d7:b4"]["tracked"])
        self.assertFalse(by_mac["aa:bb:cc:dd:ee:ff"]["tracked"])
        self.assertEqual(by_mac["aa:bb:cc:dd:ee:ff"]["serial"], 123)

    def test_scan_adopts_the_only_logger(self):
        settings = bms_seite.default_settings()
        found = {"ip": "192.168.1.50", "mac": "aa:bb:cc:dd:ee:ff", "serial": 42}
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "discover_loggers", return_value=[found]
        ), mock.patch.object(
            bms_seite, "sync_logger_to_ha"
        ) as sync, mock.patch.object(bms_seite, "_persist_settings") as persist:
            result = bms_seite.scan_network_for_inverter("deye_hybrid")
        self.assertTrue(result["ok"])
        self.assertEqual(result["serial"], 42)
        self.assertEqual(settings["logger_serial"], 42)
        self.assertEqual(settings["logger_ip"], "192.168.1.50")
        self.assertEqual(settings["modbus_host"], "192.168.1.50")
        self.assertEqual(settings["inverter"], "deye_hybrid")
        self.assertEqual(settings["modbus_port"], 8899)
        self.assertIn("192.168.1.50", result["message"])
        self.assertIn("aa:bb:cc:dd:ee:ff", result["message"])
        self.assertIn("42", result["message"])
        self.assertNotIn("Home Assistant", result["message"])
        self.assertNotIn("ha", result)
        persist.assert_called_once()
        sync.assert_not_called()

    def test_scan_follows_the_stored_serial_when_the_ip_changes(self):
        settings = bms_seite.default_settings()
        settings["logger_serial"] = 42
        settings["logger_ip"] = "192.168.1.50"
        settings["modbus_host"] = "192.168.1.50"
        settings["logger_mac"] = "aa:bb:cc:dd:ee:01"
        settings["tracked_inverters"] = [
            {"mac": "aa:bb:cc:dd:ee:01", "ip": "192.168.1.50", "serial": 42, "control": True}
        ]
        found = [
            {"ip": "10.0.0.8", "mac": "aa:bb:cc:dd:ee:09", "serial": 42},
            {"ip": "10.0.0.9", "mac": "aa:bb:cc:dd:ee:02", "serial": 99},
        ]
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "discover_loggers", return_value=found
        ), mock.patch.object(
            bms_seite, "sync_logger_to_ha"
        ) as sync, mock.patch.object(bms_seite, "_persist_settings"):
            result = bms_seite.scan_network_for_inverter("deye_hybrid")
        self.assertTrue(result["ok"])
        self.assertEqual(result["ip"], "10.0.0.8")
        self.assertEqual(result["serial"], 42)
        self.assertEqual(settings["modbus_host"], "10.0.0.8")
        self.assertEqual(settings["logger_serial"], 42)
        self.assertEqual(settings["logger_mac"], "aa:bb:cc:dd:ee:09")
        self.assertNotIn("Home Assistant", result["message"])
        sync.assert_not_called()

    def test_scan_does_not_guess_among_unknown_loggers(self):
        settings = bms_seite.default_settings()
        found = [
            {"ip": "10.0.0.8", "mac": "aa:bb:cc:dd:ee:01", "serial": 42},
            {"ip": "10.0.0.9", "mac": "aa:bb:cc:dd:ee:02", "serial": 99},
        ]
        with mock.patch.object(bms_seite, "load_settings", return_value=settings), mock.patch.object(
            bms_seite, "discover_loggers", return_value=found
        ), mock.patch.object(bms_seite, "sync_logger_to_ha") as sync, mock.patch.object(
            bms_seite, "_persist_settings"
        ) as persist:
            result = bms_seite.scan_network_for_inverter("deye_hybrid")
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["found"]), 2)
        self.assertEqual(settings["logger_serial"], 0)
        self.assertEqual(settings["modbus_host"], "")
        persist.assert_not_called()
        sync.assert_not_called()

    def test_pick_uses_serial_before_anything_else(self):
        settings = bms_seite.default_settings()
        settings["logger_serial"] = 42
        settings["logger_mac"] = "aa:bb:cc:dd:ee:01"
        items = [
            {"ip": "10.0.0.1", "mac": "aa:bb:cc:dd:ee:01", "serial": 7},
            {"ip": "10.0.0.8", "mac": "aa:bb:cc:dd:ee:09", "serial": 42},
        ]
        picked = bms_seite._pick_local_logger(settings, items)
        self.assertEqual(picked["ip"], "10.0.0.8")
        self.assertEqual(picked["serial"], 42)


if __name__ == "__main__":
    unittest.main()
