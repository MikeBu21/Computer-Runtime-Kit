# -*- coding: utf-8 -*-
"""Hauptsteuerung: andere Steuerungen untereinander, Backup-Doku am jeweiligen Block."""
from __future__ import annotations

import unittest

from fleet_berichte import choose_wishes, fleet_sections, merge_reports, show_backup_index


class FleetBerichteTests(unittest.TestCase):
    def test_sections_skip_self_and_keep_backup_doku_with_each_controller(self):
        reports = [
            {
                "id": "self",
                "name": "Hier",
                "serial": "s1",
                "wishes": "eigen",
                "findings": [{"title": "lokal"}],
                "available": True,
                "total": 1,
            },
            {
                "id": "other",
                "name": "Alm",
                "serial": "s2",
                "wishes": "Tor größer",
                "findings": [{"title": "Relais", "severity": "error", "count": 2}],
                "severity_counts": {"error": 1},
                "available": True,
                "total": 1,
                "sent": [{"label": "paket", "event_count": 2}],
            },
        ]
        devices = [
            {
                "id": "self",
                "name": "Hier",
                "serial": "s1",
                "backups": [{"file": "a.bin", "at": "2026-01-01", "code": "pim1.self"}],
            },
            {
                "id": "other",
                "name": "Alm",
                "serial": "s2",
                "backups": [{"file": "b.bin", "at": "2026-02-02T10:00:00", "code": "pim1.other"}],
            },
            {
                "id": "solo",
                "name": "Berg",
                "serial": "s3",
                "backups": [{"file": "c.bin", "at": "2026-03-03", "code": "pim1.berg"}],
            },
        ]
        rows = fleet_sections(reports, devices, self_id="self", self_serial="s1")
        self.assertEqual([row["name"] for row in rows], ["Alm", "Berg"])
        alm = rows[0]
        self.assertEqual(alm["wishes"], "Tor größer")
        self.assertEqual(alm["findings"][0]["title"], "Relais")
        self.assertEqual(alm["key"], "pim1.other")
        self.assertEqual(alm["serial"], "s2")
        self.assertEqual(alm["backups"][0]["file"], "b.bin")
        self.assertEqual(alm["backups"][0]["code"], "pim1.other")
        self.assertEqual(alm["sent"][0]["label"], "paket")
        self.assertEqual(rows[1]["wishes"], "")
        self.assertEqual(rows[1]["key"], "pim1.berg")
        self.assertEqual(rows[1]["findings"], [])

    def test_serial_match_hides_self_even_when_the_report_id_differs(self):
        rows = fleet_sections(
            [{"id": "cloned", "name": "Hier", "serial": "s1", "wishes": "eigen"}],
            [],
            self_id="hardware",
            self_serial="s1",
        )
        self.assertEqual(rows, [])

    def test_pending_wish_wins_over_the_sent_copy(self):
        self.assertEqual(choose_wishes("neu", "alt"), "neu")
        self.assertEqual(choose_wishes("  ", "alt"), "alt")
        self.assertEqual(choose_wishes("", ""), "")

    def test_backup_list_stays_on_other_controllers(self):
        self.assertFalse(show_backup_index(True))
        self.assertTrue(show_backup_index(False))

    def test_merge_replaces_only_the_same_controller(self):
        merged = merge_reports(
            {"controllers": [{"id": "a", "name": "A", "wishes": "alt"}, {"id": "b", "name": "B"}]},
            {"id": "a", "name": "A", "wishes": "neu"},
        )
        by_id = {item["id"]: item for item in merged["controllers"]}
        self.assertEqual(by_id["a"]["wishes"], "neu")
        self.assertEqual(by_id["b"]["name"], "B")
        self.assertEqual(len(merged["controllers"]), 2)


if __name__ == "__main__":
    unittest.main()
