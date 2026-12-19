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

    def test_discovery_targets_keep_lan_broadcast_when_hostname_is_loopback(self):
        """Hostname auf 127.0.1.1 darf die LAN-Broadcast-Adresse nicht verschlucken."""
        import fcntl
        import socket
        import struct

        ifaces = {
            "lo": {"ip": "127.0.0.1", "bcast": "127.255.255.255", "mask": "255.0.0.0"},
            "eth0": {"ip": "192.168.0.96", "bcast": "192.168.0.255", "mask": "255.255.255.0"},
            "tailscale0": {"ip": "100.86.211.24", "bcast": "100.86.211.24", "mask": "255.255.255.255"},
        }

        def fake_ioctl(_fd, request, ifreq):
            name = ifreq[:16].split(b"\0", 1)[0].decode("utf-8")
            info = ifaces[name]
            if request == 0x8915:
                addr = info["ip"]
            elif request == 0x8919:
                addr = info["bcast"]
            elif request == 0x891B:
                addr = info["mask"]
            else:
                raise OSError("unbekanntes ioctl")
            packed = struct.pack("256s", name.encode("utf-8")[:15])
            return packed[:20] + socket.inet_aton(addr) + packed[24:]

        with mock.patch.object(
            bms_seite.socket, "gethostname", return_value="piminer"
        ), mock.patch.object(
            bms_seite.socket,
            "getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("127.0.1.1", 0))],
        ), mock.patch.object(
            bms_seite.socket,
            "if_nameindex",
            return_value=[(1, "lo"), (2, "eth0"), (4, "tailscale0")],
        ), mock.patch.object(fcntl, "ioctl", side_effect=fake_ioctl):
            targets = bms_seite._discovery_targets("")
        self.assertIn("192.168.0.255", targets)
        self.assertIn("255.255.255.255", targets)
        self.assertNotIn("127.0.1.1", targets)
        self.assertNotIn("127.255.255.255", targets)
        self.assertNotIn("100.86.211.24", targets)
        self.assertFalse(any(item.startswith("100.") for item in targets))


if __name__ == "__main__":
    unittest.main()
