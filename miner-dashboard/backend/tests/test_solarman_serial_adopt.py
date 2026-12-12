# -*- coding: utf-8 -*-
"""Einmalige Übernahme einer alten Solarman-Seriennummer beim Update."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bms_seite
import public_update


def _config(entries):
    return {"version": 1, "minor_version": 5, "key": "core.config_entries", "data": {"entries": entries}}


class AdoptStaleSolarmanSerialTests(unittest.TestCase):
    def test_rewrites_old_serial_and_leaves_other_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "core.config_entries"
            devices = root / "core.device_registry"
            config.write_text(
                json.dumps(
                    _config(
                        [
                            {
                                "domain": "solarman",
                                "entry_id": "old-entry",
                                "data": {"host": "192.168.1.176", "serial": 2405169065, "port": 8899},
                                "options": {"host": "192.168.1.176"},
                            },
                            {
                                "domain": "solarman",
                                "entry_id": "no-serial",
                                "data": {},
                                "options": {"host": "192.168.1.176"},
                            },
                            {
                                "domain": "fronius",
                                "entry_id": "other",
                                "data": {"host": "192.168.1.167"},
                            },
                        ]
                    )
                ),
                encoding="utf-8",
            )
            devices.write_text(
                json.dumps(
                    {
                        "data": {
                            "devices": [
                                {
                                    "config_entries": ["old-entry"],
                                    "serial_number": "2405169065",
                                    "identifiers": [["solarman", "2405169065"]],
                                }
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(bms_seite, "_ha_config_entries_path", return_value=config), mock.patch.object(
                bms_seite, "_ha_device_registry_path", return_value=devices
            ), mock.patch.object(bms_seite, "load_settings", return_value={}), mock.patch.object(
                bms_seite, "_serial_for_logger", return_value=2965822000
            ) as serial, mock.patch.object(bms_seite, "_restart_home_assistant", return_value=True) as restart:
                result = bms_seite.adopt_stale_solarman_serials()
            serial.assert_called_once()
            self.assertEqual(serial.call_args.args[0], "192.168.1.176")
            self.assertTrue(result["done"])
            self.assertTrue(result["changed"])
            self.assertTrue(result["ha_restarted"])
            restart.assert_called_once()
            stored = json.loads(config.read_text(encoding="utf-8"))["data"]["entries"]
            self.assertEqual(stored[0]["data"]["serial"], 2965822000)
            self.assertEqual(stored[1]["data"], {})
            self.assertEqual(stored[2]["domain"], "fronius")
            device = json.loads(devices.read_text(encoding="utf-8"))["data"]["devices"][0]
            self.assertEqual(device["serial_number"], "2965822000")
            self.assertEqual(device["identifiers"], [["solarman", "2965822000"]])

    def test_unresolved_logger_does_not_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "core.config_entries"
            config.write_text(
                json.dumps(
                    _config(
                        [
                            {
                                "domain": "solarman",
                                "entry_id": "old-entry",
                                "data": {"host": "192.168.1.176", "serial": 2405169065},
                            }
                        ]
                    )
                ),
                encoding="utf-8",
            )
            with mock.patch.object(bms_seite, "_ha_config_entries_path", return_value=config), mock.patch.object(
                bms_seite, "load_settings", return_value={}
            ), mock.patch.object(bms_seite, "_serial_for_logger", return_value=0), mock.patch.object(
                bms_seite, "_restart_home_assistant"
            ) as restart:
                result = bms_seite.adopt_stale_solarman_serials()
            self.assertFalse(result["done"])
            self.assertFalse(result["changed"])
            restart.assert_not_called()
            stored = json.loads(config.read_text(encoding="utf-8"))["data"]["entries"][0]
            self.assertEqual(stored["data"]["serial"], 2405169065)


class AdoptOnceTests(unittest.TestCase):
    def test_flag_and_same_version_skip_a_second_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            with mock.patch.object(public_update, "STATE_DIR", root), mock.patch.object(
                public_update, "STATE_FILE", state_file
            ), mock.patch.object(
                public_update, "load_state", wraps=public_update.load_state
            ):
                public_update.save_state({"local_version": 12})
                with mock.patch("bms_seite.adopt_stale_solarman_serials", return_value={"done": True, "changed": True, "message": "umgestellt"}) as adopt:
                    note = public_update.adopt_solarman_serials_once()
                self.assertEqual(note, "umgestellt")
                adopt.assert_called_once()
                saved = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertTrue(saved["solarman_serial_adopted"])
                self.assertEqual(saved["solarman_serial_adopt_tried_version"], 12)
                with mock.patch("bms_seite.adopt_stale_solarman_serials") as again:
                    self.assertEqual(public_update.adopt_solarman_serials_once(), "")
                again.assert_not_called()

    def test_failed_attempt_waits_for_the_next_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            with mock.patch.object(public_update, "STATE_DIR", root), mock.patch.object(
                public_update, "STATE_FILE", state_file
            ):
                public_update.save_state({"local_version": 12})
                with mock.patch("bms_seite.adopt_stale_solarman_serials", return_value={"done": False, "changed": False}) as adopt:
                    self.assertEqual(public_update.adopt_solarman_serials_once(), "")
                    self.assertEqual(public_update.adopt_solarman_serials_once(), "")
                adopt.assert_called_once()
                saved = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertNotIn("solarman_serial_adopted", saved)
                public_update.save_state({**saved, "local_version": 13})
                with mock.patch("bms_seite.adopt_stale_solarman_serials", return_value={"done": True, "changed": False}) as retry:
                    public_update.adopt_solarman_serials_once()
                retry.assert_called_once()


if __name__ == "__main__":
    unittest.main()
