# -*- coding: utf-8 -*-
import contextlib
import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

import public_update as pu


def test_upload_button_only_on_publisher_and_not_while_busy():
    assert pu.upload_allowed(
        is_publisher=True, uploading=False, downloading=False, local_version=2, remote_version=3
    ) is True
    assert pu.upload_allowed(
        is_publisher=True, uploading=True, downloading=False, local_version=3, remote_version=3
    ) is False
    assert pu.upload_allowed(
        is_publisher=True, uploading=False, downloading=True, local_version=3, remote_version=3
    ) is False
    assert pu.upload_allowed(
        is_publisher=True, uploading=False, downloading=False, local_version=3, remote_version=None
    ) is True
    assert pu.upload_allowed(
        is_publisher=False, uploading=False, downloading=False, local_version=3, remote_version=3
    ) is False


def test_next_version_counts_past_web_and_local():
    assert pu.next_version(31, 33) == 34
    assert pu.next_version(35, 33) == 36
    assert pu.next_version(33, None) == 34


def test_format_version_display_divides_by_one_hundred():
    assert pu.format_version_display(70) == "0.70"
    assert pu.format_version_display(100) == "1.00"
    assert pu.format_version_display(101) == "1.01"
    assert pu.format_version_display(0) == "0.00"
    assert pu.format_version_display(None) == "nicht prüfbar"


def test_standard_overlay_has_no_personal_material():
    files = pu.standard_overlay()
    miners = json.loads(files["miner-dashboard/backend/miners.json"])
    settings = json.loads(files["miner-dashboard/backend/dashboard_settings.json"])
    telegram = json.loads(files["miner-dashboard/backend/telegram_config.json"])
    algo = json.loads(files["miner-dashboard/backend/control_algorithm_config.json"])
    chats = json.loads(files["miner-dashboard/backend/telegram_chats.json"])
    assert miners[0]["ip"] == "192.0.2.10"
    assert miners[0]["password"] == ""
    assert miners[0]["note"] == "Beispielgerät"
    assert settings["login_password"] == ""
    assert settings["smartmeter_url"] == ""
    assert telegram["telegram_token"] == ""
    assert chats == []
    assert algo["storage_kwh"] == 0
    assert algo["city"] == ""
    assert algo["lat"] is None
    blob = "\n".join(files.values())
    assert "0" not in blob
    assert "myminingfarm1986" not in blob


def test_scan_rejects_personal_token(tmp_path: Path):
    secret = "123456789:AA" + "b" * 30
    (tmp_path / "note.txt").write_text(f"token {secret}\n", encoding="utf-8")
    problems = pu.scan_tree(tmp_path, [])
    assert problems == ["note.txt"]


def test_scan_rejects_copied_secret_string(tmp_path: Path):
    (tmp_path / "miner.json").write_text('{"ip": "192.0.2.10"}\n', encoding="utf-8")
    problems = pu.scan_tree(tmp_path, ["192.0.2.10"])
    assert problems == ["miner.json"]


def test_download_installs_only_program_code(tmp_path: Path):
    snapshot = tmp_path / "snapshot"
    dest = tmp_path / "pi"
    personal = {
        "miner-dashboard/backend/miners.json": '[{"password": "geheim", "ip": "192.0.2.10"}]\n',
        "miner-dashboard/backend/control_algorithm_config.json": '{"storage_kwh": 41, "city": "Zuhause"}\n',
        "miner-dashboard/backend/control_algorithm_learning_store.json": '{"neurons": [1, 2, 3]}\n',
        "miner-dashboard/backend/telegram_chats.json": "[0]\n",
        "miner-dashboard/backend/dashboard_settings.json": '{"login_password": "geheim"}\n',
        "logs/history.json": '{"days": [1]}\n',
        "miner-dashboard/backend/app.py": "print('alt')\n",
    }
    incoming = {
        "miner-dashboard/backend/miners.json": "[]\n",
        "miner-dashboard/backend/control_algorithm_config.json": '{"storage_kwh": 0}\n',
        "miner-dashboard/backend/control_algorithm_learning_store.json": "{}\n",
        "miner-dashboard/backend/telegram_chats.json": "[]\n",
        "miner-dashboard/backend/dashboard_settings.json": '{"login_password": ""}\n',
        "logs/history.json": "{}\n",
        "README.md": "standard\n",
        "homeassistant/config/automations.yaml": "[]\n",
        "miner-dashboard/docs/systemd-user/miner-dashboard.service": "[Service]\n",
        "miner-dashboard/backend/app.py": "print('neu')\n",
        "miner-dashboard/backend/templates/dashboard.html": "<p>neu</p>\n",
        "scripts/example.sh": "echo neu\n",
    }
    for rel, content in personal.items():
        path = dest / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    for rel, content in incoming.items():
        path = snapshot / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    result = pu._copy_download(snapshot, dest)

    # Code + Setup-Assets (z. B. systemd-User-Unit), keine persönlichen JSON/Logs.
    assert result["copied"] == 4
    assert (dest / "miner-dashboard/backend/app.py").read_text(encoding="utf-8") == "print('neu')\n"
    assert "neu" in (dest / "miner-dashboard/backend/templates/dashboard.html").read_text(encoding="utf-8")
    assert (dest / "scripts/example.sh").read_text(encoding="utf-8") == "echo neu\n"
    assert (dest / "miner-dashboard/docs/systemd-user/miner-dashboard.service").is_file()
    for rel, content in personal.items():
        if rel.endswith(".py"):
            continue
        assert (dest / rel).read_text(encoding="utf-8") == content
    assert not (dest / "README.md").exists()
    assert pu.is_installable_code("miner-dashboard/backend/anlagenstand.py")
    assert pu.is_installable_code("miner-dashboard/backend/templates/anlagenstand.html")
    assert pu.is_installable_code("miner-dashboard/backend/anlagen_backup.py") is False
    assert pu.is_installable_code("miner-dashboard/backend/templates/backup.html") is False
    assert pu.is_installable_code("miner-dashboard/backend/app.py")
    assert pu.is_installable_code("miner-dashboard/backend/control_algorithm/config.py")
    assert pu.is_installable_code("miner-dashboard/backend/miners.json") is False
    assert pu.is_installable_code("miner-dashboard/backend/control_algorithm_learning_store.json") is False
    assert pu.is_installable_code("miner-dashboard/backend/shared_settings/helper.py") is False
    assert pu.is_installable_code("backup/tool.sh") is False
    assert pu.is_installable_code("logs/error_reports/outbox/pack.py") is False
    assert pu.is_installable_code("homeassistant/config/custom_components/local_plugin.py") is False
    assert pu.is_installable_code("config/profile.py") is False
    assert pu.is_installable_code("scripts/tailscale_notify/install.local.sh") is False
    assert pu.is_installable_code("scripts/export/dump.sh") is False


def test_personal_code_file_is_updated_with_backup(tmp_path: Path):
    snapshot = tmp_path / "snapshot"
    dest = tmp_path / "pi"
    backup = tmp_path / "rollback"
    secret = "nur-dieses-geraet-passwort"
    local_script = "print('lokal " + secret + "')\n"
    (dest / "miner-dashboard/backend").mkdir(parents=True)
    (dest / "miner-dashboard/backend/miners.json").write_text(
        json.dumps([{"password": secret, "ip": "192.0.2.10"}]),
        encoding="utf-8",
    )
    (dest / "pause_miner.py").write_text(local_script, encoding="utf-8")
    (snapshot / "pause_miner.py").parent.mkdir(parents=True)
    (snapshot / "pause_miner.py").write_text("print('entwickler')\n", encoding="utf-8")
    (snapshot / "miner-dashboard/backend").mkdir(parents=True)
    (snapshot / "miner-dashboard/backend/app.py").write_text("print('neu')\n", encoding="utf-8")

    result = pu._copy_download(snapshot, dest, backup_dir=backup)

    assert result["copied"] == 2
    assert result["personal_overwritten"] == ["pause_miner.py"]
    assert (dest / "pause_miner.py").read_text(encoding="utf-8") == "print('entwickler')\n"
    assert (backup / "files/pause_miner.py").read_text(encoding="utf-8") == local_script
    assert json.loads((backup / "rollback.json").read_text(encoding="utf-8"))["replaced"] == ["pause_miner.py"]
    assert (dest / "miner-dashboard/backend/app.py").read_text(encoding="utf-8") == "print('neu')\n"
    assert secret in (dest / "miner-dashboard/backend/miners.json").read_text(encoding="utf-8")


def test_example_tree_passes_scan(tmp_path: Path):
    for rel, content in pu.standard_overlay().items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    assert pu.scan_tree(tmp_path, ["192.0.2.10", "geheimes-passwort"]) == []


def test_ha_entity_id_is_not_a_scan_needle():
    assert pu._scan_needle_usable("sensor.solarnet_pv_leistung") is False
    assert pu._scan_needle_usable("switch.beispiel_geraet") is False
    assert pu._scan_needle_usable("Beispiel") is False
    assert pu._scan_needle_usable("192.0.2.10") is True
    assert pu._scan_needle_usable("0") is True
    secret = "123456789:AA" + "b" * 30
    assert pu._scan_needle_usable(secret) is True


def test_scan_ignores_matching_ha_entity_default(tmp_path: Path):
    """Lokale Config-Entity-ID darf Kit-Code mit leerem Default nicht blockieren."""
    entity = "sensor.solarnet_pv_leistung"
    kit = tmp_path / "kit"
    (kit / "miner-dashboard/backend").mkdir(parents=True)
    (kit / "miner-dashboard/backend/ha_entity_mapping.py").write_text(
        'def _default_fields():\n'
        '    return {"pv": {"enabled": True, "entity_id": "", "sensors": []}}\n',
        encoding="utf-8",
    )
    secrets = {entity, "192.0.2.10"}
    assert pu.scan_tree(kit, secrets) == []


def test_scan_still_rejects_real_token_in_kit(tmp_path: Path):
    secret = "123456789:AA" + "b" * 30
    (tmp_path / "leak.py").write_text(f'TOKEN = "{secret}"\n', encoding="utf-8")
    assert pu.scan_tree(tmp_path, []) == ["leak.py"]


def test_soft_scan_survives_upstream_hard_scan(tmp_path: Path):
    upstream = tmp_path / "public_update.py"
    upstream.write_text(
        "def _copy_download(snapshot, dest_root=None):\n"
        "    return 0\n"
        "\n"
        "def _download_worker():\n"
        "    version = 1\n"
        "    problems = scan_tree(DOWNLOAD_DIR, collect_sensitive_values(REPO_ROOT))\n"
        "    if problems:\n"
        "        raise RuntimeError(\n"
        '            "Download abgebrochen: die öffentliche Version enthält persönliche Daten "\n'
        '            f"({len(problems)} Fundstelle(n), z. B. {problems[0]})."\n'
        "        )\n"
        "    _copy_download(DOWNLOAD_DIR)\n",
        encoding="utf-8",
    )
    pu._ensure_soft_download_scan_file(upstream)
    text = upstream.read_text(encoding="utf-8")
    assert "DOWNLOAD_SCAN_SOFT_V1" in text
    assert "scan_tree(DOWNLOAD_DIR, [])" in text
    assert "collect_sensitive_values(REPO_ROOT)" not in text
    assert "_copy_download(DOWNLOAD_DIR)\n        _ensure_soft_download_scan_file()" in text
    defs = text.count("def _ensure_soft_download_scan_file(")
    assert defs >= 1
    pu._ensure_soft_download_scan_file(upstream)
    again = upstream.read_text(encoding="utf-8")
    assert again.count("def _ensure_soft_download_scan_file(") == defs
    assert "collect_sensitive_values(REPO_ROOT)" not in again


def test_auto_update_waits_about_a_minute_then_downloads():
    action, version, seen = pu.auto_update_step(16, 15, False, None, None, 1000.0)
    assert action == "wait"
    assert version == 16
    action, version, seen = pu.auto_update_step(16, 15, False, version, seen, 1030.0)
    assert action == "wait"
    action, version, seen = pu.auto_update_step(16, 15, False, version, seen, 1060.0)
    assert action == "download"
    assert version == 16


def test_auto_update_ignores_same_version_and_clears_when_busy():
    assert pu.auto_update_step(15, 15, False, None, None, 1000.0)[0] == "idle"
    assert pu.auto_update_step(14, 15, False, 16, 1000.0, 1100.0)[0] == "idle"
    assert pu.auto_update_step(None, 15, False, 16, 1000.0, 1100.0)[0] == "idle"
    assert pu.auto_update_step(16, 15, True, 16, 1000.0, 1100.0)[0] == "idle"


def test_auto_update_is_on_after_boot_and_off_only_in_ram(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(pu, "PUBLISHER_FILE", tmp_path / "publisher")
    monkeypatch.setattr(pu, "RAM_DIR", tmp_path / "ram")
    monkeypatch.setattr(pu, "AUTO_UPDATE_OFF_FLAG", tmp_path / "ram" / "auto_update_off")
    assert pu.auto_update_active() is True
    assert pu.set_auto_update(False)[0] is True
    assert pu.auto_update_active() is False
    assert pu.set_auto_update(True)[0] is True
    assert pu.auto_update_active() is True
    (tmp_path / "publisher").write_text("1\n", encoding="utf-8")
    assert pu.auto_update_active() is False
    assert pu.set_auto_update(True)[0] is False


def test_pull_if_newer_skips_when_auto_update_off(monkeypatch):
    monkeypatch.setattr(pu, "auto_update_active", lambda: False)
    monkeypatch.setattr(pu, "fetch_remote_version", lambda use_cache=False: 99)
    monkeypatch.setattr(pu, "start_download", lambda: (_ for _ in ()).throw(AssertionError("kein Download")))
    assert pu.pull_if_newer() is False


def test_pull_if_newer_leaves_the_current_version_alone(monkeypatch):
    monkeypatch.setattr(pu, "auto_update_active", lambda: True)
    monkeypatch.setattr(pu, "fetch_remote_version", lambda use_cache=False: 15)
    monkeypatch.setattr(pu, "load_state", lambda: {"local_version": 15})
    monkeypatch.setattr(pu, "_job", lambda: {"uploading": False, "downloading": False})
    monkeypatch.setattr(pu, "start_download", lambda: (_ for _ in ()).throw(AssertionError("kein Download")))
    assert pu.pull_if_newer() is False


def test_pull_if_newer_starts_when_the_web_version_is_higher(monkeypatch):
    monkeypatch.setattr(pu, "auto_update_active", lambda: True)
    monkeypatch.setattr(pu, "fetch_remote_version", lambda use_cache=False: 16)
    monkeypatch.setattr(pu, "load_state", lambda: {"local_version": 15})
    monkeypatch.setattr(pu, "_job", lambda: {"uploading": False, "downloading": False})
    monkeypatch.setattr(pu, "start_download", lambda: (True, "ok"))
    assert pu.pull_if_newer() is True


def test_default_fields_have_empty_entity_ids():
    from ha_entity_mapping import _default_fields

    for name, field in _default_fields().items():
        assert field.get("entity_id") == "", name


class HaRepairTests(unittest.TestCase):
    """Leere Home-Assistant-venv nach dem Code-Apply reparieren, Update nicht abbrechen."""

    def _layout(self, root: Path, *, hass: bool) -> pu._HaLayout:
        venv_bin = root / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        python = venv_bin / "python3"
        python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        python.chmod(0o755)
        config = root / "config"
        config.mkdir()
        (config / ".HA_VERSION").write_text("2026.2.3\n", encoding="utf-8")
        hass_bin = venv_bin / "hass"
        if hass:
            hass_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            hass_bin.chmod(0o755)
        return pu._HaLayout(
            root=root,
            venv_dir=root / "venv",
            hass_bin=hass_bin,
            config_dir=config,
            tz="Europe/Vienna",
        )

    def test_executable_hass_skips_repair(self):
        self.assertFalse(pu._python_satisfies("3.11.2", ">=3.13.2"))
        self.assertTrue(pu._python_satisfies("3.13.2", ">=3.13.2"))
        self.assertTrue(pu._python_satisfies("3.13.5", ">=3.13.2"))
        with tempfile.TemporaryDirectory() as tmp:
            layout = self._layout(Path(tmp), hass=True)
            original = layout.hass_bin.read_text(encoding="utf-8")
            config_before = sorted(path.name for path in layout.config_dir.iterdir())

            def forbid_commands(args, timeout=120):
                raise AssertionError("Reparatur darf bei ausführbarem hass nicht laufen")

            with patch.object(pu, "_resolve_ha_layout", lambda: layout), patch.object(
                pu, "_run_cmd", forbid_commands
            ), patch.object(
                pu, "_poll_home_assistant", lambda *a, **k: (_ for _ in ()).throw(AssertionError("kein Poll"))
            ):
                message = pu.ensure_home_assistant()

            self.assertIn("ausführbar", message)
            self.assertNotIn("Warnung:", message)
            self.assertEqual(layout.hass_bin.read_text(encoding="utf-8"), original)
            self.assertEqual(sorted(path.name for path in layout.config_dir.iterdir()), config_before)
            self.assertEqual((layout.config_dir / ".HA_VERSION").read_text(encoding="utf-8"), "2026.2.3\n")

    def test_old_python_missing_hass_uses_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            layout = self._layout(root, hass=False)
            calls = []

            def fake_run(args, timeout=120):
                args = [str(item) for item in args]
                calls.append(args)
                if args[:3] == ["docker", "image", "inspect"]:
                    return subprocess.CompletedProcess(args, 1, "", "missing")
                if args[:2] == ["docker", "pull"]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[:2] == ["docker", "ps"]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[:2] == ["docker", "run"]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[:1] == ["systemctl"]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                if "pip" in args:
                    raise AssertionError("pip darf bei zu altem Python nicht laufen")
                raise AssertionError("unerwartet: " + " ".join(args))

            with patch.object(pu, "_resolve_ha_layout", lambda: layout), patch.object(
                pu, "_venv_python_version", lambda python: "3.11.2"
            ), patch.object(pu, "_requires_python", lambda version: ">=3.13.2"), patch.object(
                pu, "_run_cmd", fake_run
            ), patch.object(pu, "_poll_home_assistant", lambda *a, **k: True):
                message = pu.ensure_home_assistant()

            self.assertNotIn("pip", " ".join(" ".join(cmd) for cmd in calls))
            self.assertIn(
                ["docker", "pull", "ghcr.io/home-assistant/home-assistant:2026.2.3"],
                calls,
            )
            run_cmds = [cmd for cmd in calls if cmd[:2] == ["docker", "run"]]
            self.assertEqual(len(run_cmds), 1)
            self.assertIn("--network=host", run_cmds[0])
            self.assertIn(str(layout.config_dir) + ":/config", run_cmds[0])
            self.assertIn("ghcr.io/home-assistant/home-assistant:2026.2.3", run_cmds[0])
            self.assertIn("--name", run_cmds[0])
            self.assertIn("homeassistant", run_cmds[0])
            self.assertIn(
                ["systemctl", "--user", "restart", "home-assistant.service", "ha-data-bridge.service"],
                calls,
            )
            self.assertTrue(layout.hass_bin.is_file())
            self.assertTrue(os.access(layout.hass_bin, os.X_OK))
            wrapper = layout.hass_bin.read_text(encoding="utf-8")
            self.assertIn("--network=host", wrapper)
            self.assertIn("ghcr.io/home-assistant/home-assistant:2026.2.3", wrapper)
            self.assertIn(str(layout.config_dir), wrapper)
            self.assertNotIn(str(layout.hass_bin), str(layout.config_dir))
            self.assertEqual(sorted(path.name for path in layout.config_dir.iterdir()), [".HA_VERSION"])
            self.assertEqual((layout.config_dir / ".HA_VERSION").read_text(encoding="utf-8"), "2026.2.3\n")
            self.assertIn("Warnung:", message)
            self.assertIn("3.11.2", message)
            self.assertIn(">=3.13.2", message)
            self.assertIn("wurde gezogen", message)
            self.assertIn("Port 8123 antwortet", message)

    def test_existing_container_is_not_started_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            layout = self._layout(Path(tmp), hass=False)
            calls = []

            def fake_run(args, timeout=120):
                args = [str(item) for item in args]
                calls.append(args)
                if args[:3] == ["docker", "image", "inspect"]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[:2] == ["docker", "ps"]:
                    return subprocess.CompletedProcess(args, 0, "ha-core\tUp 2 hours\n", "")
                if args[:2] == ["docker", "inspect"]:
                    return subprocess.CompletedProcess(args, 0, str(layout.config_dir) + "\n", "")
                if args[:2] in (["docker", "run"], ["docker", "pull"], ["docker", "start"]):
                    raise AssertionError("kein zweiter Container: " + " ".join(args))
                if args[:1] == ["systemctl"]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                raise AssertionError("unerwartet: " + " ".join(args))

            with patch.object(pu, "_resolve_ha_layout", lambda: layout), patch.object(
                pu, "_venv_python_version", lambda python: "3.11.2"
            ), patch.object(pu, "_requires_python", lambda version: ">=3.13.2"), patch.object(
                pu, "_run_cmd", fake_run
            ), patch.object(pu, "_poll_home_assistant", lambda *a, **k: True):
                message = pu.ensure_home_assistant()

            self.assertIn("bestehender Container ha-core", message)
            wrapper = layout.hass_bin.read_text(encoding="utf-8")
            self.assertIn("ha-core", wrapper)
            self.assertNotIn("docker run", " ".join(" ".join(cmd) for cmd in calls))

    def test_repair_failure_is_warning_and_update_completes(self):
        source = inspect.getsource(pu._download_worker)
        self.assertLess(source.index("_copy_download(DOWNLOAD_DIR"), source.index("ensure_home_assistant()"))
        self.assertLess(source.index("wait_for_crypt("), source.index("_copy_download(DOWNLOAD_DIR"))
        self.assertIn("DOWNLOAD_SCAN_SOFT_V1", source)
        self.assertIn("_download_worker", inspect.getsource(pu.start_download))
        self.assertIn("start_download", inspect.getsource(pu.pull_if_newer))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            layout = self._layout(root / "ha", hass=False)
            download = root / "download"
            repo = root / "repo"
            repo.mkdir()
            jobs = []
            saved = {"local_version": 1}

            def fake_clone(dest, job_key):
                dest = Path(dest)
                backend = dest / "miner-dashboard" / "backend"
                backend.mkdir(parents=True, exist_ok=True)
                (backend / "app.py").write_text("print(1)\n", encoding="utf-8")
                (dest / "standard_release.json").write_text(
                    json.dumps({"version": 21, "notes": "n"}),
                    encoding="utf-8",
                )

            def fake_run(args, timeout=120):
                args = [str(item) for item in args]
                if args[:3] == ["docker", "image", "inspect"]:
                    return subprocess.CompletedProcess(args, 1, "", "missing")
                if args[:2] == ["docker", "pull"]:
                    return subprocess.CompletedProcess(args, 1, "", "pull blocked in test")
                raise AssertionError("unerwartet: " + " ".join(args))

            patches = {
                "_clone_release": fake_clone,
                "DOWNLOAD_DIR": download,
                "ADMIN_WORK_DIR": root / "admin-work",
                "_ram_dir": lambda: root,
                "_cleanup_legacy_workdirs": lambda: None,
                "crypt_state": lambda repo=None: ("ready", ""),
                "wait_for_crypt": lambda *a, **k: "",
                "apply_admin_packages": lambda root: [],
                "_start_health_watch": lambda *a, **k: None,
                "_prune_rollbacks": lambda *a, **k: None,
                "REPO_ROOT": repo,
                "_write_job": lambda **fields: jobs.append(dict(fields)),
                "_ensure_soft_download_scan_file": lambda path=None: None,
                "apply_runtime_setup": lambda dest_root=None: ["ok"],
                "restart_control_services_soon": lambda: None,
                "save_state": lambda state: saved.update(state),
                "load_state": lambda: dict(saved),
                "_resolve_ha_layout": lambda: layout,
                "_venv_python_version": lambda python: "3.11.2",
                "_requires_python": lambda version: ">=3.13.2",
                "_run_cmd": fake_run,
                "_poll_home_assistant": lambda *a, **k: True,
                "require_release_signature": lambda report: None,
            }
            with contextlib.ExitStack() as stack:
                for name, value in patches.items():
                    stack.enter_context(patch.object(pu, name, value))
                pu._download_worker()

            self.assertTrue(jobs)
            done = jobs[-1]
            self.assertEqual(done.get("phase"), "done")
            self.assertIs(done.get("downloading"), False)
            self.assertIn("Version 21 geladen", done["message"])
            self.assertIn("Persönliche Daten unverändert.", done["message"])
            self.assertLess(
                done["message"].index("Persönliche Daten unverändert."),
                done["message"].index("Warnung:"),
            )
            self.assertIn("pull blocked in test", done["message"])
            self.assertIn("nicht abgebrochen", done["message"])
            self.assertEqual(saved.get("local_version"), 21)
            self.assertTrue(any("Home Assistant wird geprüft" in str(item.get("message")) for item in jobs))
            self.assertFalse((layout.config_dir / ".storage").exists())
            self.assertEqual((layout.config_dir / ".HA_VERSION").read_text(encoding="utf-8"), "2026.2.3\n")

    def test_upload_restarts_control_processes_only_after_success(self):
        source = inspect.getsource(pu._upload_worker)
        done = source.index("ist öffentlich")
        restart = source.index("restart_control_services_soon()")
        failed = source.index("Upload fehlgeschlagen")
        self.assertLess(done, restart)
        self.assertLess(restart, failed)
        download = inspect.getsource(pu._download_worker)
        self.assertLess(download.index("Version {version} geladen"), download.index("restart_control_services_soon()"))
        script = Path(__file__).resolve().parents[2] / "restart_control_services.sh"
        text = script.read_text(encoding="utf-8")
        for name in (
            "app.py",
            "scheduler.py",
            "control_algorithm_daemon.py",
            "energy_monitor/auto_control.py",
            "minerbot.py",
            "status.py",
            "heizstap.py",
            "ha-data-bridge.service",
        ):
            self.assertIn(name, text)
        self.assertIn("pkill -KILL", text)
        self.assertNotIn("reboot", text)


class GithubAuthFileTests(unittest.TestCase):
    def test_local_file_is_used_and_not_exported(self):
        self.assertTrue(pu.skip_export("config/github_publish_auth.json"))
        self.assertFalse(pu.is_public_export("config/github_publish_auth.json"))
        self.assertTrue(pu._valid_config_rel("config/github_publish_auth.json"))
        self.assertIn("github_publish_auth.json", str(pu.GITHUB_AUTH_FILE))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "github_publish_auth.json"
            path.write_text(json.dumps({"username": "ada", "token": "lokales-geheimnis"}) + "\n", encoding="utf-8")
            with patch.object(pu, "GITHUB_AUTH_FILE", path):
                self.assertEqual(pu._github_auth(), ("ada", "lokales-geheimnis"))


class VersionReleaseTests(unittest.TestCase):
    def test_release_keep_is_fifty(self):
        self.assertEqual(pu.RELEASE_KEEP, 50)
        self.assertGreater(pu.RELEASE_KEEP, 20)

    def test_version_tags_keep_the_newest_releases(self):
        kept, drop = pu.select_kept_versions(range(1, 61), keep=pu.RELEASE_KEEP)
        self.assertEqual(kept, list(range(60, 10, -1)))
        self.assertEqual(drop, list(range(10, 0, -1)))
        self.assertEqual(pu.parse_version_tag("v87"), 87)
        self.assertIsNone(pu.parse_version_tag("v0.87"))
        self.assertEqual(pu.version_tag(87), "v87")

    def test_published_versions_are_newest_first(self):
        body = [{"tag_name": "v10"}, {"tag_name": "v30"}, {"tag_name": "nightly"}, {"tag_name": "v20"}]
        with patch.object(pu, "_github_public_json", lambda url: (200, body)):
            items = pu.list_published_versions()
        self.assertEqual([item["version"] for item in items], [30, 20, 10])
        self.assertEqual([item["rank"] for item in items], [1, 2, 3])
        self.assertEqual(items[0]["display"], "0.30")
        self.assertEqual(items[1]["tag"], "v20")

    def test_prune_deletes_tags_older_than_the_newest_kept(self):
        deleted = []
        refs = {number: number for number in range(1, 56)}

        def fake_delete(url):
            deleted.append(url)

        with patch.object(pu, "_version_refs", lambda: refs), patch.object(pu, "_delete_github", fake_delete):
            dropped = pu.prune_version_releases()
        self.assertEqual(dropped, list(range(5, 0, -1)))
        self.assertEqual(len(deleted), 10)
        self.assertTrue(any(url.endswith("/releases/1") for url in deleted))
        self.assertTrue(any(url.endswith("/git/refs/tags/v1") for url in deleted))
        self.assertTrue(all(not url.endswith("/releases/6") and not url.endswith("/git/refs/tags/v6") for url in deleted))

    def test_publish_creates_release_then_prunes(self):
        calls = []
        pruned = []

        def fake_api(method, url, payload=None):
            calls.append((method, url, payload))
            if method == "POST":
                return 201, {"tag_name": "v90", "id": 90}
            return 200, {"tag_name": "v90"}

        def fake_prune(keep=pu.RELEASE_KEEP):
            pruned.append(keep)
            return []

        with patch.object(pu, "_github_api", fake_api), patch.object(
            pu, "prune_version_releases", fake_prune
        ), patch.object(pu, "_backfill_recent_releases", lambda limit=pu.RELEASE_KEEP: None):
            pu.publish_version_release(90)
        method, url, payload = calls[0]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/releases"))
        self.assertEqual(payload["tag_name"], "v90")
        self.assertEqual(payload["target_commitish"], "main")
        self.assertEqual(payload["make_latest"], "true")
        self.assertEqual(pruned, [50])

    def test_backfill_tags_older_commits_without_moving_latest(self):
        created = []

        def fake_create(version, target, *, make_latest):
            created.append((version, target, make_latest))

        commits = [{"sha": "aaa"}, {"sha": "bbb"}, {"sha": "ccc"}]
        versions = {"aaa": 90, "bbb": 90, "ccc": 80}

        with patch.object(pu, "_github_request", lambda *a, **k: (200, commits)), patch.object(
            pu, "_version_refs", lambda: {90: 1}
        ), patch.object(pu, "_version_at_ref", lambda ref: versions.get(ref)), patch.object(
            pu, "_create_version_release", fake_create
        ):
            pu._backfill_recent_releases(pu.RELEASE_KEEP)
        self.assertEqual(created, [(80, "ccc", False)])

    def test_upload_stores_release_after_push(self):
        source = inspect.getsource(pu._upload_worker)
        self.assertLess(source.index("_push_publish()"), source.index("publish_version_release(version)"))

    def test_start_download_rejects_a_version_other_than_the_raw_file(self):
        with patch.object(pu, "is_publisher", lambda: False), patch.object(
            pu, "fetch_remote_version", lambda use_cache=False: 90
        ):
            ok, message = pu.start_download(70)
        self.assertFalse(ok)
        self.assertIn("0.90", message)
        self.assertIn("Rohdatei", message)

    def test_start_download_uses_the_raw_file_version(self):
        started = {}

        class _Thread:
            def __init__(self, target, args=(), daemon=False):
                started["target"] = target
                started["args"] = args

            def start(self):
                return None

        with patch.object(pu, "is_publisher", lambda: False), patch.object(
            pu, "fetch_remote_version", lambda use_cache=False: 90
        ), patch.object(pu, "_job", lambda: {"uploading": False, "downloading": False}), patch.object(
            pu, "_write_job", lambda **fields: started.update(job=fields)
        ), patch.object(pu.threading, "Thread", _Thread):
            ok, message = pu.start_download(90)
        self.assertTrue(ok)
        self.assertIn("0.90", message)
        self.assertEqual(started["args"], (90,))
        self.assertIs(started["target"], pu._download_worker)

    def test_publisher_does_not_download(self):
        with patch.object(pu, "is_publisher", lambda: True), patch.object(
            pu, "fetch_remote_version", lambda use_cache=False: (_ for _ in ()).throw(AssertionError("kein Abruf"))
        ):
            ok, message = pu.start_download()
        self.assertFalse(ok)
        self.assertIn("veröffentlicht", message)

    def test_clone_of_older_version_uses_version_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "download"
            seen = []

            def fake_run(args, cwd):
                seen.append(list(args))
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "standard_release.json").write_text("{}\n", encoding="utf-8")

            with patch.object(pu, "_ram_dir", lambda: Path(tmp)), patch.object(pu, "_run_git", fake_run):
                pu._clone_release(dest, "downloading", 80)
        self.assertEqual(seen[0][:4], ["clone", "--depth", "1", "--branch"])
        self.assertEqual(seen[0][4], "v80")


class HomeAssistantClean105Tests(unittest.TestCase):
    def test_wipe_runs_once_only_when_version_105_was_installed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.json"
            config = root / "config"
            storage = config / ".storage"
            storage.mkdir(parents=True)
            (storage / "core.config_entries").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "key": "core.config_entries",
                        "data": {
                            "entries": [
                                {"domain": "hacs", "entry_id": "hacs-1"},
                                {"domain": "solarman", "entry_id": "sol-1"},
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            (storage / "core.entity_registry").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "key": "core.entity_registry",
                        "data": {
                            "entities": [
                                {"entity_id": "sensor.hacs_x", "platform": "hacs", "config_entry_id": "hacs-1"},
                                {"entity_id": "sensor.grid", "platform": "solarman", "config_entry_id": "sol-1"},
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            (storage / "core.device_registry").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "key": "core.device_registry",
                        "data": {
                            "devices": [
                                {"id": "d1", "config_entries": ["hacs-1"]},
                                {"id": "d2", "config_entries": ["sol-1"]},
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            (config / "automations.yaml").write_text("- alias: alt\n", encoding="utf-8")
            deleted = []

            def write_state(version, installed):
                state_path.write_text(
                    json.dumps({"local_version": version, "last_installed_version": installed}),
                    encoding="utf-8",
                )

            write_state(104, 104)
            with patch.object(pu, "STATE_FILE", state_path), patch.object(
                pu, "_HA_CONFIG_DIR", config
            ), patch.object(pu, "_delete_ha_config_entry", side_effect=lambda entry_id: deleted.append(entry_id)):
                self.assertEqual(pu.clean_home_assistant_once(104), "")
                write_state(105, 87)
                self.assertEqual(pu.clean_home_assistant_once(105), "")
                write_state(106, 106)
                self.assertEqual(pu.clean_home_assistant_once(106), "")
                self.assertEqual(deleted, [])
                write_state(105, 105)
                note = pu.clean_home_assistant_once(105)
                self.assertIn("HACS bleibt", note)
                self.assertEqual(deleted, ["sol-1"])
                self.assertEqual(pu.clean_home_assistant_once(105), "")
                self.assertEqual(deleted, ["sol-1"])
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["ha_clean_105_done"])
            entries = json.loads((storage / "core.config_entries").read_text(encoding="utf-8"))["data"]["entries"]
            entities = json.loads((storage / "core.entity_registry").read_text(encoding="utf-8"))["data"]["entities"]
            devices = json.loads((storage / "core.device_registry").read_text(encoding="utf-8"))["data"]["devices"]
            self.assertEqual([item["domain"] for item in entries], ["hacs"])
            self.assertEqual([item["entity_id"] for item in entities], ["sensor.hacs_x"])
            self.assertEqual([item["id"] for item in devices], ["d1"])
            self.assertEqual((config / "automations.yaml").read_text(encoding="utf-8"), "[]\n")


class HacsEntityClean106Tests(unittest.TestCase):
    def test_hacs_entities_are_removed_once_only_on_version_106(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.json"
            config = root / "config"
            storage = config / ".storage"
            storage.mkdir(parents=True)
            (storage / "core.config_entries").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "key": "core.config_entries",
                        "data": {"entries": [{"domain": "hacs", "entry_id": "hacs-1"}]},
                    }
                ),
                encoding="utf-8",
            )
            (storage / "core.entity_registry").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "key": "core.entity_registry",
                        "data": {
                            "entities": [
                                {"entity_id": "update.hacs_update", "platform": "hacs", "config_entry_id": "hacs-1"},
                                {"entity_id": "switch.hacs_pre_release", "platform": "hacs", "config_entry_id": "hacs-1"},
                                {"entity_id": "sensor.other", "platform": "sun", "config_entry_id": ""},
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )

            def write_state(version, installed):
                state_path.write_text(
                    json.dumps({"local_version": version, "last_installed_version": installed}),
                    encoding="utf-8",
                )

            write_state(105, 105)
            with patch.object(pu, "STATE_FILE", state_path), patch.object(
                pu, "_HA_CONFIG_DIR", config
            ), patch.object(pu, "_stop_home_assistant"), patch.object(pu, "_start_home_assistant"):
                self.assertEqual(pu.clean_hacs_once(105), "")
                write_state(106, 105)
                self.assertEqual(pu.clean_hacs_once(106), "")
                write_state(107, 107)
                self.assertEqual(pu.clean_hacs_once(107), "")
                write_state(106, 106)
                note = pu.clean_hacs_once(106)
                self.assertIn("HACS-Integration bleibt", note)
                self.assertEqual(pu.clean_hacs_once(106), "")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["hacs_clean_106_done"])
            entries = json.loads((storage / "core.config_entries").read_text(encoding="utf-8"))["data"]["entries"]
            entities = json.loads((storage / "core.entity_registry").read_text(encoding="utf-8"))["data"]["entities"]
            self.assertEqual([item["domain"] for item in entries], ["hacs"])
            self.assertEqual([item["entity_id"] for item in entities], ["sensor.other"])


class HomeAssistantReinstall112Tests(unittest.TestCase):
    def test_reinstall_runs_once_on_version_112_with_automatic_login(self):
        self.assertFalse(pu._ha_root_is_live_install(pu.REPO_ROOT / "homeassistant"))
        self.assertTrue(pu._ha_root_is_live_install(Path.home() / "homeassistant"))
        self.assertIn("_provision_ha_owner", pu.reinstall_home_assistant_fresh.__code__.co_names)
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            config = Path(tmp) / "config"
            config.mkdir()
            calls = []

            def write_state(version, installed, extra=None):
                payload = {"local_version": version, "last_installed_version": installed}
                if extra:
                    payload.update(extra)
                state_path.write_text(json.dumps(payload), encoding="utf-8")

            def fake_reinstall():
                calls.append("reinstall")
                return (
                    "Home Assistant neu installiert. "
                    "Besitzerkonto angelegt. Lokaler Login ohne Formular, Datenbrücke mit neuem Token."
                )

            old_flags = {
                "ha_reinstall_107_done": True,
                "ha_reinstall_109_done": True,
                "ha_reinstall_111_done": True,
            }
            write_state(111, 111, old_flags)
            with patch.object(pu, "STATE_FILE", state_path), patch.object(
                pu, "reinstall_home_assistant_fresh", side_effect=fake_reinstall
            ):
                self.assertEqual(pu.clean_ha_reinstall_once(111), "")
                write_state(112, 111, old_flags)
                self.assertEqual(pu.clean_ha_reinstall_once(112), "")
                self.assertEqual(calls, [])
                write_state(112, 112, old_flags)
                note = pu.clean_ha_reinstall_once(112)
                self.assertIn("neu installiert", note)
                self.assertIn("ohne Formular", note)
                self.assertEqual(calls, ["reinstall"])
                self.assertEqual(pu.clean_ha_reinstall_once(112), "")
                self.assertEqual(calls, ["reinstall"])
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["ha_reinstall_112_done"])

            layout = pu._HaLayout(
                root=Path(tmp),
                config_dir=config,
                venv_dir=Path(tmp) / "venv",
                hass_bin=Path(tmp) / "venv" / "bin" / "hass",
                tz="Europe/Vienna",
            )
            pu._write_trusted_login(layout, "owner-id")
            text = (config / "configuration.yaml").read_text(encoding="utf-8")
            self.assertIn("allow_bypass_login: true", text)
            self.assertIn("trusted_networks", text)
            self.assertIn("owner-id", text)


def test_require_release_signature_accepts_only_ok():
    pu.require_release_signature({"signature": "ok"})
    for verdict in ("missing", "invalid", "no-key", ""):
        try:
            pu.require_release_signature({"signature": verdict})
        except RuntimeError as exc:
            assert "Update abgebrochen" in str(exc)
            assert "nicht installiert" in str(exc)
        else:
            raise AssertionError(f"Signatur {verdict!r} hätte abbrechen müssen")


def test_download_worker_stops_before_copy_when_signature_missing():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        download = root / "download"
        repo = root / "repo"
        repo.mkdir()
        jobs = []
        copied = {"called": False}

        def fake_clone(dest, job_key, version=None):
            dest = Path(dest)
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "standard_release.json").write_text(
                json.dumps({"version": 21, "notes": "n"}),
                encoding="utf-8",
            )

        def fake_copy(*args, **kwargs):
            copied["called"] = True
            return {"copied": 1, "unchanged": 0, "replaced": [], "created": [], "personal_overwritten": []}

        patches = {
            "_clone_release": fake_clone,
            "DOWNLOAD_DIR": download,
            "ADMIN_WORK_DIR": root / "admin-work",
            "_ram_dir": lambda: root,
            "_cleanup_legacy_workdirs": lambda: None,
            "_copy_download": fake_copy,
            "_write_job": lambda **fields: jobs.append(dict(fields)),
            "load_state": lambda: {"local_version": 1},
            "save_state": lambda state: None,
        }
        with contextlib.ExitStack() as stack:
            for name, value in patches.items():
                stack.enter_context(patch.object(pu, name, value))
            pu._download_worker()

        assert copied["called"] is False
        assert jobs
        assert jobs[-1].get("phase") == "error"
        assert "Release-Signatur fehlt" in str(jobs[-1].get("message") or "")
        assert "nicht installiert" in str(jobs[-1].get("message") or "")
        assert not (repo / "standard_release.json").exists()
