# -*- coding: utf-8 -*-
"""Alte Solarman-Hybride werden nur über Hersteller und Modell erkannt."""
import unittest

import public_update


class OldInverterMatchTests(unittest.TestCase):
    def test_two_deye_hybrids_match_and_fronius_does_not(self):
        entries = [
            {"domain": "solarman", "entry_id": "a", "title": "Logger A", "data": {"host": "10.0.0.1", "serial": 1}},
            {"domain": "solarman", "entry_id": "b", "title": "Logger B", "data": {"host": "10.9.9.9", "serial": 999}},
            {"domain": "fronius", "entry_id": "c", "title": "SolarNet", "data": {"host": "10.0.0.2"}},
            {"domain": "solarman", "entry_id": "meta", "title": "Solarman", "data": {}},
        ]
        devices = [
            {"manufacturer": "Deye", "model": "SG0*LP3", "config_entries": ["a"]},
            {"manufacturer": "DX-Richter", "model": "SG04LP3", "config_entries": ["b"]},
            {"manufacturer": "Fronius", "model": "Symo 5.0-3-M", "config_entries": ["c"]},
            {"manufacturer": "davidrapan", "model": "integration", "config_entries": ["meta"]},
        ]
        found = public_update.find_old_inverter_entries(entries, devices)
        self.assertEqual([item["entry_id"] for item in found], ["a", "b"])

    def test_other_model_is_left_alone(self):
        entries = [{"domain": "solarman", "entry_id": "micro", "title": "Micro", "data": {"serial": 5}}]
        devices = [{"manufacturer": "Deye", "model": "Microinverter", "config_entries": ["micro"]}]
        self.assertEqual(public_update.find_old_inverter_entries(entries, devices), [])


if __name__ == "__main__":
    unittest.main()
