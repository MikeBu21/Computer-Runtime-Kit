# -*- coding: utf-8 -*-
"""Anzeigen lesen Solarman Direct. Wohnhaus-Auswahl und Linie bleiben synchron."""
from __future__ import annotations

import unittest
from unittest import mock

import dashboard_config
import dashboard_sources


def _mapping(*sensors):
    return {
        "fields": {
            "wohnhaus": {
                "enabled": True,
                "sensors": [{"entity_id": name, "sign": sign} for name, sign in sensors],
            }
        }
    }


def _dash():
    return {
        "line_series": [
            {
                "id": "line_verbrauch",
                "label": "Verbrauch gesamt",
                "source": "flow.verbrauch_gesamt",
                "color": "#ffea00",
                "y_axis": "kw",
                "enabled": True,
                "managed": "verbrauch_gesamt",
            }
        ],
        "pie_consumption": [],
    }


class SolarmanDisplayTests(unittest.TestCase):
    def test_tapped_wohnhaus_sensor_appears_on_line_and_pie(self):
        mapping = _mapping(("Load UPS Power", "+"), ("Load Power", "-"))
        synced = dashboard_config.sync_wohnhaus_direct_series(_dash(), mapping)
        lines = {
            row["source"]: row
            for row in synced["line_series"]
            if row.get("managed") == "wohnhaus_sensor" and row.get("enabled")
        }
        pies = {
            row["source"]: row
            for row in synced["pie_consumption"]
            if row.get("managed") == "wohnhaus_sensor" and row.get("enabled")
        }
        self.assertIn("direct:+:Load UPS Power", lines)
        self.assertIn("direct:-:Load Power", lines)
        self.assertEqual(lines["direct:+:Load UPS Power"]["label"], "Load UPS Power · Verbraucher")
        self.assertEqual(lines["direct:+:Load UPS Power"]["role"], "verbraucher")
        self.assertEqual(set(lines), set(pies))

    def test_removed_sensor_disappears_from_the_line(self):
        first = dashboard_config.sync_wohnhaus_direct_series(
            _dash(), _mapping(("Load UPS Power", "+"), ("Load Power", "+"))
        )
        second = dashboard_config.sync_wohnhaus_direct_series(
            first, _mapping(("Load UPS Power", "+"))
        )
        enabled = {
            row["source"]
            for row in second["line_series"]
            if row.get("managed") == "wohnhaus_sensor" and row.get("enabled")
        }
        disabled = {
            row["source"]
            for row in second["line_series"]
            if row.get("managed") == "wohnhaus_sensor" and not row.get("enabled")
        }
        self.assertEqual(enabled, {"direct:+:Load UPS Power"})
        self.assertIn("direct:+:Load Power", disabled)

    def test_direct_sensor_kw_does_not_read_home_assistant(self):
        sample = {
            "soc_percent": 50,
            "sampled_at": 10**10,
            "sensors": [
                {"name": "Load UPS Power", "value": 1200},
                {"name": "Load Power", "value": 400},
            ],
        }
        with mock.patch("bms_handoff.last_direct", return_value=sample), mock.patch(
            "bms_handoff.direct_is_fresh", return_value=True
        ), mock.patch("dashboard_sources._load_ha_snapshot", side_effect=AssertionError("kein HA")):
            plus = dashboard_sources.resolve_source_value("direct:+:Load UPS Power", flow={})
            minus = dashboard_sources.resolve_source_value("direct:-:Load Power", flow={})
        self.assertEqual(plus, 1.2)
        self.assertEqual(minus, -0.4)

    def test_wohnhaus_field_uses_selected_direct_sensor_without_snapshot(self):
        sample = {
            "sensors": [
                {"name": "PV1 Power", "value": 0, "source": "Solarman direkt"},
                {"name": "PV2 Power", "value": 0, "source": "Solarman direkt"},
                {"name": "Total Grid Power", "value": 100, "source": "Solarman direkt"},
                {"name": "Battery SOC", "value": 50, "source": "Solarman direkt"},
                {"name": "Battery Power", "value": 0, "source": "Solarman direkt"},
                {"name": "Total Load Power", "value": 900, "source": "Solarman direkt"},
                {"name": "Load UPS Power", "value": 2400, "source": "Solarman direkt"},
            ]
        }
        mapping = _mapping(("Load UPS Power", "+"))
        with mock.patch("bms_handoff.last_direct", return_value=sample), mock.patch(
            "bms_handoff.direct_is_fresh", return_value=True
        ), mock.patch(
            "ha_entity_mapping.load_config", return_value=mapping
        ), mock.patch("dashboard_sources._load_ha_snapshot", return_value=None):
            value = dashboard_sources.resolve_source_value("field.wohnhaus", flow={})
        self.assertEqual(value, 2.4)

    def test_verbrauch_gesamt_follows_consumers_not_the_small_house_alias(self):
        sample = {
            "sensors": [
                {"name": "Total Load Power", "value": 620, "source": "Solarman direkt"},
                {"name": "Load UPS Power", "value": 15, "source": "Solarman direkt"},
            ]
        }
        dash = {
            "flow_hidden_builtins": ["wohnhaus"],
            "flow_point_roles": {},
            "custom_flow_fields": [
                {
                    "id": "feld_astsxz",
                    "name": "Wohnhaus",
                    "enabled": True,
                    "role": "verbraucher",
                    "sensors": [{"entity_id": "Total Load Power", "sign": "+"}],
                }
            ],
            "line_series": [],
            "pie_consumption": [],
        }
        with mock.patch("bms_handoff.last_direct", return_value=sample), mock.patch(
            "bms_handoff.direct_is_fresh", return_value=True
        ), mock.patch("ha_entity_mapping.load_config", return_value=_mapping(("Load UPS Power", "+"))), mock.patch(
            "dashboard_sources._load_ha_snapshot", return_value=None
        ), mock.patch("dashboard_config.load_config", return_value=dash):
            value = dashboard_sources.resolve_source_value(
                "flow.verbrauch_gesamt", flow={}, dash_cfg=dash
            )
        self.assertAlmostEqual(value, 0.62, places=2)

    def test_hidden_consumer_line_stays_hidden(self):
        dash = _dash()
        dash["line_series"].append(
            {
                "id": "line_custom_feld_astsxz",
                "label": "Wohnhaus · Verbraucher",
                "source": "custom.feld_astsxz",
                "enabled": False,
                "managed": "consumer",
                "role": "verbraucher",
                "y_axis": "kw",
            }
        )
        dash["custom_flow_fields"] = [
            {
                "id": "feld_astsxz",
                "name": "Wohnhaus",
                "enabled": True,
                "role": "verbraucher",
                "sensors": [],
            }
        ]
        dash["flow_hidden_builtins"] = ["wohnhaus", "betrieb"]
        dash["flow_point_roles"] = {"pv": "erzeugung", "kelag": "netz", "battery": "speicher"}
        synced = dashboard_config.sync_consumer_statistics(dash)
        row = next(ser for ser in synced["line_series"] if ser["id"] == "line_custom_feld_astsxz")
        self.assertFalse(row["enabled"])
        self.assertEqual(row["role"], "verbraucher")


if __name__ == "__main__":
    unittest.main()
