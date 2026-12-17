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
        mapping = _mapping(("Beispiel", "+"), ("Load Power", "-"))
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
        self.assertIn("direct:+:Beispiel", lines)
        self.assertIn("direct:-:Load Power", lines)
        self.assertEqual(lines["direct:+:Beispiel"]["label"], "Beispiel")
        self.assertEqual(set(lines), set(pies))

    def test_removed_sensor_disappears_from_the_line(self):
        first = dashboard_config.sync_wohnhaus_direct_series(
            _dash(), _mapping(("Beispiel", "+"), ("Load Power", "+"))
        )
        second = dashboard_config.sync_wohnhaus_direct_series(
            first, _mapping(("Beispiel", "+"))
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
        self.assertEqual(enabled, {"direct:+:Beispiel"})
        self.assertIn("direct:+:Load Power", disabled)

    def test_direct_sensor_kw_does_not_read_home_assistant(self):
        sample = {
            "soc_percent": 50,
            "sampled_at": 10**10,
            "sensors": [
                {"name": "Beispiel", "value": 1200},
                {"name": "Load Power", "value": 400},
            ],
        }
        with mock.patch("bms_handoff.last_direct", return_value=sample), mock.patch(
            "bms_handoff.direct_is_fresh", return_value=True
        ), mock.patch("dashboard_sources._load_ha_snapshot", side_effect=AssertionError("kein HA")):
            plus = dashboard_sources.resolve_source_value("direct:+:Beispiel", flow={})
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
                {"name": "Beispiel", "value": 2400, "source": "Solarman direkt"},
            ]
        }
        mapping = _mapping(("Beispiel", "+"))
        with mock.patch("bms_handoff.last_direct", return_value=sample), mock.patch(
            "ha_entity_mapping.load_config", return_value=mapping
        ), mock.patch("dashboard_sources._load_ha_snapshot", return_value=None):
            value = dashboard_sources.resolve_source_value("field.wohnhaus", flow={})
        self.assertEqual(value, 2.4)


if __name__ == "__main__":
    unittest.main()
