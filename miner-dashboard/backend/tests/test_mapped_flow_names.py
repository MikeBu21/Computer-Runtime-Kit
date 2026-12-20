# -*- coding: utf-8 -*-
"""Stromfluss liest die gespeicherten Sensornamen, nicht „Beispiel“."""
from __future__ import annotations

import unittest
from unittest import mock

import dashboard_sources
from miner_flow_data import direct_flow_tile_binding


def _opa_mapping():
    def field(name, sign="+"):
        return {"enabled": True, "entity_id": name, "sensors": [{"entity_id": name, "sign": sign}]}

    return {
        "fields": {
            "kelag": field("Total Grid Power"),
            "pv": field("Microinverter Power"),
            "wohnhaus": field("Total Load Power"),
            "battery_soc": field("Battery SOC"),
            "battery_power": field("Battery Power", "-"),
        }
    }


def _sample():
    rows = [
        ("Total Grid Power", 470),
        ("Total Load Power", 620),
        ("Battery SOC", 77),
        ("Battery Power", 1800),
        ("Microinverter Power", 613),
    ]
    return {
        "sensors": [
            {"name": name, "value": value, "source": "Solarman direkt"} for name, value in rows
        ]
    }


class MappedFlowNameTests(unittest.TestCase):
    def test_tiles_use_the_saved_names(self):
        with mock.patch("ha_entity_mapping.load_config", return_value=_opa_mapping()):
            bound = direct_flow_tile_binding(_sample())
        self.assertEqual(bound["grid"], "0.47")
        self.assertEqual(bound["pv"], "0.613")
        self.assertEqual(bound["haus"], "0.62")
        self.assertEqual(bound["battery_soc"], "77")
        self.assertEqual(bound["battery_power_kw"], -1.8)
        self.assertEqual(bound["sensors"]["pv"], ["Microinverter Power"])
        self.assertEqual(bound["sensors"]["grid"], "Total Grid Power")
        self.assertNotIn("Beispiel", str(bound))

    def test_missing_names_stay_empty(self):
        from miner_flow_data import clear_flow_hold

        clear_flow_hold()
        sample = {"sensors": [{"name": "Daily Production", "value": 3, "source": "Solarman direkt"}]}
        with mock.patch("ha_entity_mapping.load_config", return_value=_opa_mapping()):
            bound = direct_flow_tile_binding(sample)
        self.assertEqual(bound["grid"], "n/a")
        self.assertEqual(bound["pv"], "n/a")
        self.assertEqual(bound["haus"], "n/a")
        discarded = {
            "fields": {
                "wohnhaus": {
                    "enabled": True,
                    "entity_id": "Beispiel",
                    "sensors": [{"entity_id": "Beispiel", "sign": "+"}],
                }
            }
        }
        ups_only = {"sensors": [{"name": "Load UPS Power", "value": 2, "source": "Solarman direkt"}]}
        with mock.patch("ha_entity_mapping.load_config", return_value=discarded):
            bound_ups = direct_flow_tile_binding(ups_only)
        self.assertEqual(bound_ups["haus"], "0.002")
        self.assertIsNone(bound["battery_power_kw"])
        self.assertNotIn("Beispiel", str(bound))

    def test_stale_direct_list_does_not_read_ha_or_zero(self):
        mapping = _opa_mapping()
        snapshot = {
            "devices": {
                "logger": {
                    "entities": {
                        "Total Grid Power": {"state": "9999", "unit_of_measurement": "W"},
                    }
                }
            }
        }
        with mock.patch("bms_handoff.direct_is_fresh", return_value=False), mock.patch(
            "bms_handoff.last_direct", return_value={"sensors": []}
        ), mock.patch("ha_entity_mapping.load_config", return_value=mapping):
            value = dashboard_sources.resolve_source_value(
                "field.kelag",
                flow={"grid": "0"},
                ha_cfg=mapping,
                snapshot=snapshot,
            )
        self.assertIsNone(value)

    def test_direct_total_load_is_watts_over_thousand(self):
        sample = {"sensors": [{"name": "Total Load Power", "value": 620}]}
        with mock.patch("bms_handoff.direct_is_fresh", return_value=True), mock.patch(
            "bms_handoff.last_direct", return_value=sample
        ):
            value = dashboard_sources.resolve_source_value("direct:+:Total Load Power", flow={})
        self.assertEqual(value, 0.62)


if __name__ == "__main__":
    unittest.main()
