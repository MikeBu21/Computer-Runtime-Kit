# -*- coding: utf-8 -*-
"""Adresse, SSH-Master und RealVNC ohne echte Gegenstellen."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

import fernsteuerung
from fleet_berichte import fleet_sections


PEERS = [
    {"name": "lukas-pi", "ip": "100.1.1.1", "online": True},
    {"name": "opa", "ip": "100.2.2.2", "online": False},
    {"name": "oswald", "ip": "100.3.3.3", "online": True},
    {"name": "pi", "ip": "100.9.9.9", "online": True},
    {"name": "berghut", "ip": "100.4.4.4", "online": True},
]


class AddressTests(unittest.TestCase):
    def setUp(self):
        fernsteuerung.clear_runtime()

    def test_manual_address_wins_over_tailscale(self):
        store = {"v": 1, "devices": {"lukas": {"ip": "100.8.8.8", "ssh_user": "pi", "vnc_port": 5901}}}
        row = fernsteuerung.resolve_row(
            {"id": "lukas", "name": "Lukas Kraut (lukas-pi)"},
            PEERS,
            store,
        )
        self.assertEqual(row["ip"], "100.8.8.8")
        self.assertEqual(row["ip_source"], "manuell")
        self.assertIsNone(row["online"])
        self.assertEqual(row["ssh_user"], "pi")
        self.assertEqual(row["vnc_port"], 5901)

    def test_hyphenated_tailscale_name_matches_the_display_name(self):
        peers = [
            {"name": "lukas-kraut", "ip": "100.1.1.1", "online": True},
            {"name": "opa-pichlern", "ip": "100.2.2.2", "online": True},
            {"name": "ossi-margarita-lindel", "ip": "100.3.3.3", "online": False},
            {"name": "lessnig-ossi", "ip": "100.4.4.4", "online": True},
        ]
        lukas = fernsteuerung.resolve_row({"id": "a", "name": "Lukas Kraut (piminer)"}, peers, {"devices": {}})
        opa = fernsteuerung.resolve_row({"id": "b", "name": "OPA Pichlern (piminer)"}, peers, {"devices": {}})
        ossi = fernsteuerung.resolve_row({"id": "c", "name": "Osswald Lindel (piminer)"}, peers, {"devices": {}})
        self.assertEqual(lukas["ip"], "100.1.1.1")
        self.assertEqual(opa["ip"], "100.2.2.2")
        self.assertEqual(ossi["ip"], "100.3.3.3")
        self.assertEqual(ossi["ip_source"], "tailscale")

    def test_tailscale_matches_hostname_in_parentheses_and_name_token(self):
        paren = fernsteuerung.resolve_row({"id": "lukas", "name": "Lukas Kraut (lukas-pi)"}, PEERS, {"devices": {}})
        token = fernsteuerung.resolve_row({"id": "opa", "name": "Opa Biedler"}, PEERS, {"devices": {}})
        self.assertEqual(paren["ip"], "100.1.1.1")
        self.assertEqual(paren["ip_source"], "tailscale")
        self.assertTrue(paren["online"])
        self.assertEqual(paren["ssh_user"], "piminer")
        self.assertEqual(token["ip"], "100.2.2.2")
        self.assertFalse(token["online"])

    def test_short_peer_and_word_fragment_do_not_match(self):
        short = fernsteuerung.match_peer("Hauptsteuerung", PEERS)
        fragment = fernsteuerung.match_peer("Berghut Alm", [{"name": "berg", "ip": "100.5.5.5", "online": True}])
        longer = fernsteuerung.match_peer("Berghut Alm", PEERS)
        self.assertIsNone(short)
        self.assertIsNone(fragment)
        self.assertEqual(longer["ip"], "100.4.4.4")

    def test_missing_address_stays_empty(self):
        row = fernsteuerung.resolve_row({"id": "neu", "name": "Unbekannt"}, PEERS, {"devices": {}})
        self.assertEqual(row["ip"], "")
        self.assertEqual(row["ip_source"], "")
        self.assertIsNone(row["online"])

    def test_saved_user_stays_when_the_address_comes_from_tailscale(self):
        store = {"devices": {"opa": {"ip": "", "ssh_user": "pi", "vnc_port": 5902}}}
        row = fernsteuerung.resolve_row({"id": "opa", "name": "Opa Biedler"}, PEERS, store)
        self.assertEqual(row["ip_source"], "tailscale")
        self.assertEqual(row["ssh_user"], "pi")
        self.assertEqual(row["vnc_port"], 5902)

    def test_override_is_local_and_rejects_a_hostname(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fernsteuerung.json"
            saved = fernsteuerung.save_override("lukas", "", "piminer", "", path)
            self.assertEqual(saved["ip"], "")
            self.assertEqual(fernsteuerung.load_store(path)["devices"]["lukas"]["ssh_user"], "piminer")
            with self.assertRaises(fernsteuerung.FernError):
                fernsteuerung.save_override("lukas", "lukas.local", "piminer", 5900, path)
            with self.assertRaises(fernsteuerung.FernError):
                fernsteuerung.save_override("lukas", "100.1.1.1", "bad user", 5900, path)

    def test_ssh_password_is_stored_locally_and_masked_in_resolve(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fernsteuerung.json"
            saved = fernsteuerung.save_override(
                "lukas", "100.1.1.1", "piminer", 5900, path, ssh_password="geheim"
            )
            self.assertTrue(saved["has_ssh_password"])
            self.assertEqual(fernsteuerung.load_store(path)["devices"]["lukas"]["ssh_password"], "geheim")
            row = fernsteuerung.resolve_row(
                {"id": "lukas", "name": "Lukas"},
                PEERS,
                fernsteuerung.load_store(path),
            )
            self.assertTrue(row["has_ssh_password"])
            self.assertNotIn("ssh_password", row)
            cleared = fernsteuerung.save_override(
                "lukas", "100.1.1.1", "piminer", 5900, path, clear_password=True
            )
            self.assertFalse(cleared["has_ssh_password"])

    def test_fleet_sections_keep_the_controller_id(self):
        rows = fleet_sections(
            [{"id": "other", "name": "Alm", "serial": "s2"}],
            [{"id": "solo", "name": "Berg", "serial": "s3", "backups": [{"file": "c.bin", "at": "t", "code": "k"}]}],
            self_id="self",
            self_serial="s1",
        )
        by_name = {row["name"]: row["id"] for row in rows}
        self.assertEqual(by_name["Alm"], "other")
        self.assertEqual(by_name["Berg"], "solo")


class SshHopTests(unittest.TestCase):
    def setUp(self):
        fernsteuerung.clear_runtime()
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)
        self.open_aliases = set()

    def tearDown(self):
        fernsteuerung.clear_runtime()
        self._tmp.cleanup()

    def runner(self, args, timeout=20):
        if "-O" in args and "check" in args:
            alias = args[-1]
            code = 0 if alias in self.open_aliases else 1
            return subprocess.CompletedProcess(args, code, "", "")
        if "-fN" in args:
            self.open_aliases.add(args[-1])
            return subprocess.CompletedProcess(args, 0, "", "")
        if "-O" in args and "exit" in args:
            self.open_aliases.discard(args[-1])
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def test_direct_master_and_proxyjump_over_the_open_session(self):
        lukas = {"id": "lukas", "name": "Lukas Kraut", "ip": "100.1.1.1", "ssh_user": "piminer"}
        opa = {"id": "opa", "name": "Opa Biedler", "ip": "100.2.2.2", "ssh_user": "piminer"}
        opened = fernsteuerung.open_ssh(lukas, "", [lukas, opa], self.work, self.runner)
        self.assertEqual(opened["route"], "direkt")
        hopped = fernsteuerung.open_ssh(opa, opened["alias"], [lukas, opa], self.work, self.runner)
        self.assertEqual(hopped["route"], "über Lukas Kraut")
        config = (self.work / "config").read_text(encoding="utf-8")
        self.assertIn("HostName 100.2.2.2", config)
        self.assertIn(f"ProxyJump {opened['alias']}", config)
        self.assertIn("ControlPersist 30m", config)
        self.assertIn("ServerAliveInterval 30", config)
        self.assertIn("IdentityFile", config)
        self.assertIn("IdentitiesOnly yes", config)
        self.assertTrue((self.work / "id_ed25519").is_file())
        with self.assertRaises(fernsteuerung.FernError):
            fernsteuerung.open_ssh(lukas, hopped["alias"], [lukas, opa], self.work, self.runner)

    def test_permission_denied_without_password_explains_the_fix(self):
        lukas = {"id": "lukas", "name": "Lukas Kraut", "ip": "100.1.1.1", "ssh_user": "piminer"}

        def runner(args, timeout=20):
            if "-fN" in args:
                return subprocess.CompletedProcess(
                    args, 255, "", "piminer@100.1.1.1: Permission denied (publickey,password).\n"
                )
            return subprocess.CompletedProcess(args, 1, "", "")

        with self.assertRaises(fernsteuerung.FernError) as caught:
            fernsteuerung.open_ssh(lukas, "", [lukas], self.work, runner)
        self.assertIn("Passwort", str(caught.exception))
        self.assertTrue(caught.exception.need_password)

    def test_public_key_is_checked_before_it_is_written(self):
        key = fernsteuerung.normalize_public_key(
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAUWzhsRipFatP6e907TgX00Hnj1M+oObzvuxAsTnK6j cm-fleet@piminer-ranch"
        )
        self.assertTrue(key.startswith("ssh-ed25519 "))
        with self.assertRaises(fernsteuerung.FernError):
            fernsteuerung.normalize_public_key("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----")
        with self.assertRaises(fernsteuerung.FernError):
            fernsteuerung.normalize_public_key("ssh-ed25519 AAAA\nssh-ed25519 BBBB")

    def test_entered_key_is_appended_on_the_target(self):
        lukas = {"id": "lukas", "name": "Lukas Kraut", "ip": "100.1.1.1", "ssh_user": "piminer"}
        seen = []

        def runner(args, timeout=20):
            seen.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")

        written = fernsteuerung.install_authorized_key(
            lukas,
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAUWzhsRipFatP6e907TgX00Hnj1M+oObzvuxAsTnK6j tester",
            "geheim",
            "",
            [lukas],
            self.work,
            runner,
        )
        remote = seen[-1][-1]
        self.assertIn("/home/piminer/.ssh/authorized_keys", remote)
        self.assertIn("tester", remote)
        self.assertIn(written[0], remote)
        self.assertTrue(any(item.startswith("ssh-ed25519 ") for item in written))
        self.assertIn("BatchMode=no", seen[-1])

    def test_key_install_without_login_asks_for_password(self):
        lukas = {"id": "lukas", "name": "Lukas Kraut", "ip": "100.1.1.1", "ssh_user": "piminer"}

        def runner(args, timeout=20):
            if "-O" in args and "check" in args:
                return subprocess.CompletedProcess(args, 1, "", "")
            return subprocess.CompletedProcess(
                args, 255, "", "Permission denied (publickey,password).\n"
            )

        with self.assertRaises(fernsteuerung.FernError) as caught:
            fernsteuerung.install_authorized_key(lukas, "", "", "", [lukas], self.work, runner)
        self.assertTrue(caught.exception.need_password)

    def test_password_fallback_opens_the_master(self):
        lukas = {
            "id": "lukas",
            "name": "Lukas Kraut",
            "ip": "100.1.1.1",
            "ssh_user": "piminer",
            "ssh_password": "secret",
        }
        attempts = []

        def runner(args, timeout=20):
            attempts.append(list(args))
            if "-O" in args and "check" in args:
                alias = args[-1]
                code = 0 if alias in self.open_aliases else 1
                return subprocess.CompletedProcess(args, code, "", "")
            if "-fN" in args and "BatchMode=no" in args:
                self.open_aliases.add(args[-1])
                return subprocess.CompletedProcess(args, 0, "", "")
            if "-fN" in args:
                return subprocess.CompletedProcess(
                    args, 255, "", "Permission denied (publickey,password).\n"
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        opened = fernsteuerung.open_ssh(lukas, "", [lukas], self.work, runner)
        self.assertEqual(opened["route"], "direkt")
        self.assertTrue(any("BatchMode=no" in arg for args in attempts for arg in args))

    def test_hop_without_an_open_session_is_refused(self):
        opa = {"id": "opa", "name": "Opa Biedler", "ip": "100.2.2.2", "ssh_user": "piminer"}
        with self.assertRaises(fernsteuerung.FernError):
            fernsteuerung.open_ssh(opa, fernsteuerung.direct_alias("lukas"), [opa], self.work, self.runner)

    def test_close_tells_the_master_to_exit(self):
        lukas = {"id": "lukas", "name": "Lukas Kraut", "ip": "100.1.1.1", "ssh_user": "piminer"}
        opened = fernsteuerung.open_ssh(lukas, "", [lukas], self.work, self.runner)
        self.assertEqual(len(fernsteuerung.list_sessions(self.work, self.runner)), 1)
        fernsteuerung.close_session(opened["alias"], self.work, self.runner)
        self.assertEqual(fernsteuerung.list_sessions(self.work, self.runner), [])

    def test_vnc_without_a_viewer_reports_that(self):
        row = {"id": "oswald", "name": "Oswald Lind", "ip": "100.3.3.3", "vnc_port": 5900}
        with self.assertRaises(fernsteuerung.FernError) as caught:
            fernsteuerung.launch_vnc(row, viewer="")
        self.assertIn("vncviewer", str(caught.exception))


def _unit(ident, name, ip="", source="", online=None):
    return {
        "id": ident,
        "name": name,
        "serial": ident,
        "ip": ip,
        "ip_source": source,
        "online": online,
        "ssh_user": "piminer",
        "vnc_port": 5900,
        "findings": [],
        "sent": [],
        "wishes": "",
        "key": "",
        "backups": [],
        "severity_counts": {"critical": 0, "error": 0, "warning": 0},
        "updated_at": "",
        "period_start": "",
        "total": 0,
        "available": False,
    }


class RouteTests(unittest.TestCase):
    def setUp(self):
        fernsteuerung.clear_runtime()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self._orig_store = fernsteuerung.store_path
        self._orig_socket = fernsteuerung.socket_dir
        self._orig_peers = fernsteuerung.current_peers
        fernsteuerung.store_path = lambda: root / "fernsteuerung.json"
        fernsteuerung.socket_dir = lambda: root / "ssh"
        fernsteuerung.current_peers = lambda: list(PEERS)
        import app as appmod
        import public_update

        self.appmod = appmod
        self.public_update = public_update
        self._orig_load = appmod._load_other_fleet
        self._orig_pub = public_update.is_publisher
        public_update.is_publisher = lambda: True

        def load():
            rows = [_unit("lukas", "Lukas Kraut (lukas-pi)"), _unit("opa", "Haus Nord")]
            return fernsteuerung.enrich(rows, PEERS, fernsteuerung.load_store())

        appmod._load_other_fleet = load
        self.client = appmod.app.test_client()
        with self.client.session_transaction() as sess:
            sess["logged_in"] = True

    def tearDown(self):
        self.appmod._load_other_fleet = self._orig_load
        self.public_update.is_publisher = self._orig_pub
        fernsteuerung.store_path = self._orig_store
        fernsteuerung.socket_dir = self._orig_socket
        fernsteuerung.current_peers = self._orig_peers
        fernsteuerung.clear_runtime()
        self.tmp.cleanup()

    def test_page_shows_tailscale_address_and_a_missing_one(self):
        page = self.client.get("/fehlerberichte")
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        self.assertIn("100.1.1.1", text)
        self.assertIn("Tailscale", text)
        self.assertIn("Adresse fehlt", text)
        self.assertIn("Verbunden", text)
        self.assertIn("Öffentlicher SSH-Schlüssel", text)
        self.assertIn("Schlüssel hinterlegen und verbinden", text)
        self.assertIn("/api/fehlerberichte/fern/schluessel", text)
        self.assertEqual(text.count('class="fleet-repair"'), 2)
        self.assertNotIn('class="fleet-repair" hidden', text)

    def test_address_save_and_unknown_controller(self):
        saved = self.client.post(
            "/api/fehlerberichte/fern/adresse",
            json={"id": "opa", "ip": "100.7.7.7", "ssh_user": "piminer", "vnc_port": 5900},
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.get_json()["device"]["ip_source"], "manuell")
        self.assertEqual(saved.get_json()["device"]["ip"], "100.7.7.7")
        missing = self.client.post(
            "/api/fehlerberichte/fern/adresse",
            json={"id": "fremd", "ip": "100.7.7.7", "ssh_user": "piminer", "vnc_port": 5900},
        )
        self.assertEqual(missing.status_code, 404)

    def test_key_form_without_login_stays_on_the_card(self):
        def refuse(*_args, **_kwargs):
            raise fernsteuerung.FernError("SSH nicht erreichbar.", need_password=True)

        original = fernsteuerung.install_authorized_key
        fernsteuerung.install_authorized_key = refuse
        try:
            res = self.client.post(
                "/api/fehlerberichte/fern/schluessel",
                json={"id": "opa", "public_key": "ssh-ed25519 AAAA", "ssh_password": ""},
            )
        finally:
            fernsteuerung.install_authorized_key = original
        self.assertEqual(res.status_code, 401)
        body = res.get_json()
        self.assertTrue(body["need_password"])
        self.assertTrue(body["repair"])
        missing = self.client.post("/api/fehlerberichte/fern/schluessel", json={"id": "fremd"})
        self.assertEqual(missing.status_code, 404)

    def test_vnc_without_address_is_refused(self):
        res = self.client.post("/api/fehlerberichte/fern/vnc", json={"id": "opa"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("Adresse", res.get_json()["message"])


if __name__ == "__main__":
    unittest.main()
