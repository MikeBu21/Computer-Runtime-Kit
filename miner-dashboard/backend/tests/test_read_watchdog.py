# -*- coding: utf-8 -*-
"""Watchdog des direkten Lesezweigs und die Sensordekodierung."""
from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from unittest import mock

import bms_handoff
from control_algorithm.live_data import load_live_snapshot
from control_algorithm.service import apply_measurement_guard
from solarman_sensors import decode_sensors


class ReadHealthTests(unittest.TestCase):
    def test_fresh_values_are_ok(self) -> None:
        status = bms_handoff.assess_read_health(
            thread_alive=True, heartbeat_age=2, sample_age=2, limit=30
        )
        self.assertEqual(status["state"], "ok")
        self.assertFalse(status["connection_lost"])

    def test_stale_values_with_a_living_thread_are_a_connection_loss(self) -> None:
        status = bms_handoff.assess_read_health(
            thread_alive=True, heartbeat_age=3, sample_age=40, limit=30
        )
        self.assertEqual(status["state"], "connection_lost")
        self.assertIn("Verbindungsverlust", status["message"])
        self.assertNotIn("Lese-Thread", status["message"])

    def test_dead_thread_is_reported_even_when_the_last_sample_looks_new(self) -> None:
        status = bms_handoff.assess_read_health(
            thread_alive=False, heartbeat_age=1, sample_age=1, limit=30
        )
        self.assertEqual(status["state"], "read_thread_dead")
        self.assertTrue(status["read_thread_dead"])
        self.assertIn("Lese-Thread", status["message"])

    def test_missing_heartbeat_counts_as_a_dead_thread(self) -> None:
        status = bms_handoff.assess_read_health(
            thread_alive=None, heartbeat_age=None, sample_age=2, limit=30
        )
        self.assertTrue(status["read_thread_dead"])

    def test_the_interval_is_configurable_and_at_least_five_seconds(self) -> None:
        with bms_handoff._lock:
            bms_handoff._state["read_watchdog_sec"] = 60
        self.addCleanup(bms_handoff._state.pop, "read_watchdog_sec", None)
        self.assertEqual(bms_handoff.read_watchdog_sec(), 60)
        with bms_handoff._lock:
            bms_handoff._state["read_watchdog_sec"] = 1
        self.assertEqual(bms_handoff.read_watchdog_sec(), 5)


class LiveDataWatchdogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path("/tmp/bms-watchdog-shadow.json")
        self._saved_direct = dict(bms_handoff._last_direct)
        bms_handoff._last_direct = {}
        self.shadow = mock.patch.object(bms_handoff, "SHADOW_PATH", self.path)
        self.shadow.start()

    def tearDown(self) -> None:
        self.shadow.stop()
        bms_handoff._last_direct = self._saved_direct
        self.path.unlink(missing_ok=True)

    def _write(self, heartbeat_age: float, sample_age: float, alive: bool = True) -> None:
        now = time.time()
        self.path.write_text(
            json.dumps(
                {
                    "read_heartbeat_at": now - heartbeat_age,
                    "read_thread_alive": alive,
                    "direct": {
                        "soc_percent": 47,
                        "battery_kw": -1.0,
                        "grid_kw": 0.1,
                        "pv_kw": 0.2,
                        "sampled_at": now - sample_age,
                    },
                }
            ),
            encoding="utf-8",
        )

    def _load(self):
        with mock.patch(
            "miner_flow_data.load_role_snapshot",
            return_value={
                "ok": True,
                "library_ok": True,
                "erzeugung_kw": 0.2,
                "netz_kw": 0.1,
                "speicher_kw": -1.0,
                "verbraucher_kw": 1.1,
                "soc_percent": 47,
                "role_sums": {
                    "erzeugung": 0.2,
                    "netz": 0.1,
                    "speicher": -1.0,
                    "verbraucher": 1.1,
                },
                "flow": {},
                "error": "",
            },
        ), mock.patch("control_algorithm.live_data._combined_device_status", return_value={}):
            return load_live_snapshot()

    def test_a_silent_inverter_becomes_a_safe_state(self) -> None:
        self._write(heartbeat_age=2, sample_age=40)
        live = self._load()
        self.assertTrue(live["connection_lost"])
        self.assertTrue(live["safe_state"])
        self.assertFalse(live["measurements_usable"])
        self.assertIn("Verbindungsverlust", live["watchdog_message"])
        messages, actions = apply_measurement_guard(live, [], [{"ip": "1.2.3.4", "action": "resume"}])
        self.assertEqual(actions, [])
        self.assertIn("schaltet nicht", messages[0])

    def test_a_dead_read_thread_blocks_even_a_fresh_sample(self) -> None:
        self._write(heartbeat_age=1, sample_age=1, alive=False)
        live = self._load()
        self.assertEqual(live["watchdog"], "read_thread_dead")
        self.assertTrue(live["safe_state"])
        self.assertFalse(live["measurements_usable"])

    def test_a_fresh_direct_read_stays_usable(self) -> None:
        self._write(heartbeat_age=1, sample_age=1)
        live = self._load()
        self.assertFalse(live["connection_lost"])
        self.assertFalse(live["safe_state"])
        self.assertTrue(live["measurements_usable"])
        self.assertEqual(live["soc_percent"], 47)


class SensorDecodeTests(unittest.TestCase):
    def test_profile_sensors_keep_name_unit_and_source(self) -> None:
        words = {
            0x024C: 47,
            0x024E: (-2216) & 0xFFFF,
            0x02A0: 400,
            0x02A4: 3250,
        }
        rows = {row["name"]: row for row in decode_sensors(words)}
        self.assertGreater(len(rows), 20)
        self.assertEqual(rows["Battery SOC"]["value"], 47)
        self.assertEqual(rows["Battery SOC"]["unit"], "%")
        self.assertEqual(rows["Battery SOC"]["source"], "Solarman direkt")
        self.assertEqual(rows["Battery Power"]["value"], -2216)
        self.assertEqual(rows["Battery Power"]["unit"], "W")
        self.assertEqual(rows["PV1 Power"]["value"], 400)
        self.assertEqual(rows["PV1 Voltage"]["value"], 325)
        self.assertIsNone(rows["Grid Voltage L1"]["value"])
        self.assertEqual(rows["Generator Power"]["group"], "Generator/SmartLoad/Microinverter")
        self.assertIsNone(rows["Generator Power"]["value"])

    def test_microinverter_power_is_named_and_added_to_pv(self) -> None:
        from miner_flow_data import direct_flow_tile_binding

        words = {
            0x0085: 2,
            0x029B: 500,
            0x029F: 0,
        }
        rows = {row["name"]: row for row in decode_sensors(words)}
        self.assertEqual(rows["Microinverter Power"]["value"], 500)
        self.assertEqual(rows["Microinverter Power"]["unit"], "W")
        self.assertNotIn("Generator Power", rows)
        sample = {
            "sensors": [
                {"name": "PV1 Power", "value": 400, "unit": "W"},
                {"name": "PV2 Power", "value": 100, "unit": "W"},
                {"name": "Microinverter Power", "value": 500, "unit": "W"},
                {"name": "Battery SOC", "value": 50, "unit": "%"},
                {"name": "Battery Power", "value": 0, "unit": "W"},
                {"name": "Total Grid Power", "value": 0, "unit": "W"},
                {"name": "Total Load Power", "value": 0, "unit": "W"},
            ]
        }
        mapping = {
            "fields": {
                "pv": {
                    "enabled": True,
                    "sensors": [
                        {"entity_id": "PV1 Power", "sign": "+"},
                        {"entity_id": "PV2 Power", "sign": "+"},
                    ],
                }
            }
        }
        with mock.patch("ha_entity_mapping.load_config", return_value=mapping):
            bound = direct_flow_tile_binding(sample)
        self.assertEqual(bound["pv"], "0.5")
        self.assertEqual(bound["sensors"]["pv"], ["PV1 Power", "PV2 Power"])
        self.assertNotIn("Microinverter Power", bound["sensors"]["pv"])

    def test_load_ups_and_load_power_come_from_solarman_direct(self) -> None:
        from miner_flow_data import direct_flow_tile_binding
        from solarman_sensors import flow_picker_sensor_rows
        from unittest import mock

        words = {
            0x0283: 1200,
            0x02BB: 0,
            0x028D: 800,
            0x0293: 0,
        }
        rows = {row["name"]: row for row in decode_sensors(words)}
        self.assertEqual(rows["Load UPS Power"]["value"], 1200)
        self.assertEqual(rows["Load UPS Power"]["group"], "UPS")
        self.assertEqual(rows["Load UPS Power"]["source"], "Solarman direkt")
        self.assertEqual(rows["Load Power"]["value"], 800)
        self.assertEqual(rows["Load Power"]["group"], "Load")
        sample = {
            "sensors": [
                {"name": "PV1 Power", "value": 0, "unit": "W", "source": "Solarman direkt"},
                {"name": "PV2 Power", "value": 0, "unit": "W", "source": "Solarman direkt"},
                {"name": "Battery SOC", "value": 50, "unit": "%", "source": "Solarman direkt"},
                {"name": "Battery Power", "value": 0, "unit": "W", "source": "Solarman direkt"},
                {"name": "Total Grid Power", "value": 0, "unit": "W", "source": "Solarman direkt"},
                {"name": "Total Load Power", "value": 2000, "unit": "W", "group": "Upload", "source": "Solarman direkt"},
                {"name": "Load UPS Power", "value": 1200, "unit": "W", "group": "UPS", "source": "Solarman direkt"},
                {"name": "Load Power", "value": 800, "unit": "W", "group": "Load", "source": "Solarman direkt"},
                {"name": "Load UPS L1 Power", "value": 400, "unit": "W", "group": "UPS", "source": "Solarman direkt"},
                {"name": "Daily Load Consumption", "value": 1, "unit": "kWh", "group": "Upload", "source": "Solarman direkt"},
            ]
        }
        picker = flow_picker_sensor_rows(sample["sensors"])
        picker_names = [row["name"] for row in picker]
        self.assertEqual(picker_names[:3], ["Load UPS Power", "Load Power", "Total Load Power"])
        self.assertIn("Load UPS L1 Power", picker_names)
        self.assertNotIn("Daily Load Consumption", picker_names)
        self.assertTrue(all(row["source"] == "Solarman direkt" for row in picker[:3]))

        # Nur der im Mapping gespeicherte Sensor zählt — keine UPS+Load-Doppeladdition.
        mapped_ups_only = {
            "fields": {
                "wohnhaus": {
                    "enabled": True,
                    "entity_id": "Load UPS Power",
                    "sensors": [{"entity_id": "Load UPS Power", "sign": "+"}],
                }
            }
        }
        with mock.patch("ha_entity_mapping.load_config", return_value=mapped_ups_only):
            bound = direct_flow_tile_binding(sample)
        self.assertEqual(bound["haus"], "1.2")
        self.assertEqual(bound["sensors"]["haus"], ["Load UPS Power"])

        mapped_both = {
            "fields": {
                "wohnhaus": {
                    "enabled": True,
                    "entity_id": "Load UPS Power",
                    "sensors": [
                        {"entity_id": "Load UPS Power", "sign": "+"},
                        {"entity_id": "Load Power", "sign": "+"},
                    ],
                }
            }
        }
        with mock.patch("ha_entity_mapping.load_config", return_value=mapped_both):
            bound_both = direct_flow_tile_binding(sample)
        self.assertEqual(bound_both["haus"], "2")
        self.assertEqual(bound_both["sensors"]["haus"], ["Load UPS Power", "Load Power"])

        mapped_minus = {
            "fields": {
                "wohnhaus": {
                    "enabled": True,
                    "sensors": [
                        {"entity_id": "Load UPS Power", "sign": "+"},
                        {"entity_id": "Load Power", "sign": "-"},
                    ],
                }
            }
        }
        with mock.patch("ha_entity_mapping.load_config", return_value=mapped_minus):
            bound_minus = direct_flow_tile_binding(sample)
        self.assertEqual(bound_minus["haus"], "0.4")

        mapped_oder = {
            "fields": {
                "wohnhaus": {
                    "enabled": True,
                    "sensors": [
                        {"entity_id": "Load UPS Power", "sign": "oder"},
                        {"entity_id": "Load Power", "sign": "oder"},
                    ],
                }
            }
        }
        with mock.patch("ha_entity_mapping.load_config", return_value=mapped_oder):
            bound_oder = direct_flow_tile_binding(sample)
        self.assertEqual(bound_oder["haus"], "1.2")

        # Leere Zuordnung fällt auf Load UPS Power zurück, nicht auf n/a.
        with mock.patch("ha_entity_mapping.load_config", return_value={"fields": {}}):
            bound_fallback = direct_flow_tile_binding(sample)
        self.assertEqual(bound_fallback["haus"], "1.2")
        self.assertEqual(bound_fallback["sensors"]["haus"], ["Load UPS Power"])

        mapped_ha = {
            "fields": {
                "wohnhaus": {
                    "enabled": True,
                    "entity_id": "sensor.192_168_1_176_load_ups_power",
                    "sensors": [{"entity_id": "sensor.192_168_1_176_load_ups_power", "sign": "+"}],
                }
            }
        }
        small = {
            "sensors": [
                {"name": "Load UPS Power", "value": 51, "unit": "W"},
                {"name": "Total Load Power", "value": 800, "unit": "W"},
            ]
        }
        with mock.patch("ha_entity_mapping.load_config", return_value=mapped_ha):
            bound_ha = direct_flow_tile_binding(small)
        self.assertEqual(bound_ha["haus"], "0.051")
        tiny = {"sensors": [{"name": "Load UPS Power", "value": 1, "unit": "W"}]}
        with mock.patch("ha_entity_mapping.load_config", return_value=mapped_ha):
            bound_tiny = direct_flow_tile_binding(tiny)
        self.assertEqual(bound_tiny["haus"], "0.001")
        zero = {"sensors": [{"name": "Load UPS Power", "value": 0, "unit": "W"}]}
        with mock.patch("ha_entity_mapping.load_config", return_value=mapped_ha):
            bound_zero = direct_flow_tile_binding(zero)
        self.assertEqual(bound_zero["haus"], "0")

    def test_every_sensor_keeps_its_value_for_one_minute_then_shows_na(self) -> None:
        from solarman_sensors import clear_sensor_hold, hold_sensor_rows

        clear_sensor_hold()
        rows = [
            {"name": "Microinverter Power", "value": 408, "unit": "W"},
            {"name": "Total Grid Power", "value": 700, "unit": "W"},
            {"name": "PV1 Power", "value": 95, "unit": "W"},
        ]
        hold_sensor_rows(rows, now=1000.0)
        missing = [
            {"name": "Microinverter Power", "value": None, "unit": "W"},
            {"name": "Total Grid Power", "value": None, "unit": "W"},
            {"name": "PV1 Power", "value": None, "unit": "W"},
        ]
        held = hold_sensor_rows(missing, now=1059.0)
        self.assertEqual([row["value"] for row in held], [408, 700, 95])
        expired = hold_sensor_rows(missing, now=1061.0)
        self.assertEqual([row["value"] for row in expired], ["NA", "NA", "NA"])
        small_rows = [{"name": "Load UPS Power", "value": 1, "unit": "W"}]
        hold_sensor_rows(small_rows, now=2000.0)
        still_small = hold_sensor_rows(
            [{"name": "Load UPS Power", "value": None, "unit": "W"}],
            now=2061.0,
            fresh=True,
        )
        self.assertEqual(still_small[0]["value"], 1)
        nan_rows = hold_sensor_rows(
            [{"name": "Total Grid Power", "value": float("nan"), "unit": "W"}],
            now=1060.0,
        )
        self.assertEqual(nan_rows[0]["value"], 700)
        clear_sensor_hold()

        from miner_flow_data import clear_flow_hold, direct_flow_tile_binding

        mapping = {
            "fields": {
                "pv": {
                    "enabled": True,
                    "sensors": [
                        {"entity_id": "PV1 Power", "sign": "+"},
                        {"entity_id": "PV2 Power", "sign": "+"},
                    ],
                },
                "kelag": {
                    "enabled": True,
                    "sensors": [{"entity_id": "Total Grid Power", "sign": "+"}],
                },
            }
        }
        clear_flow_hold()
        with mock.patch("ha_entity_mapping.load_config", return_value=mapping):
            first = direct_flow_tile_binding(
                {
                    "sensors": [
                        {"name": "PV1 Power", "value": 95, "unit": "W"},
                        {"name": "PV2 Power", "value": 10, "unit": "W"},
                        {"name": "Total Grid Power", "value": 700, "unit": "W"},
                        {"name": "Battery SOC", "value": 50, "unit": "%"},
                        {"name": "Battery Power", "value": 0, "unit": "W"},
                        {"name": "Total Load Power", "value": 100, "unit": "W"},
                    ]
                }
            )
            bound = direct_flow_tile_binding(
                {
                    "sensors": [
                        {"name": "PV1 Power", "value": "NA", "unit": "W"},
                        {"name": "PV2 Power", "value": 10, "unit": "W"},
                        {"name": "Microinverter Power", "value": "NA", "unit": "W"},
                        {"name": "Total Grid Power", "value": "NA", "unit": "W"},
                        {"name": "Battery SOC", "value": 50, "unit": "%"},
                        {"name": "Battery Power", "value": 0, "unit": "W"},
                        {"name": "Total Load Power", "value": 100, "unit": "W"},
                    ]
                }
            )
        self.assertEqual(first["pv"], "0.105")
        self.assertEqual(bound["pv"], "0.105")
        self.assertEqual(bound["grid"], "0.7")
        clear_flow_hold()
        from solarman_sensors import clear_sensor_hold

        clear_sensor_hold()


if __name__ == "__main__":
    unittest.main()
