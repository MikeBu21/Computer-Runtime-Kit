# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from device_registry import execute_device_action
from manual_switch_notify import (
    MAINTENANCE_CHAT_ID,
    device_display_name,
    device_identity,
    device_ip,
    format_manual_switch_message,
    load_hand_switch_chat_ids,
    load_notify_chat_ids,
    notify_manual_switch,
    send_hand_switch_text,
    switch_verb,
)


class TestManualSwitchNotify(unittest.TestCase):
    def test_verbs_on_off_pause(self):
        self.assertEqual(switch_verb("resume"), "eingeschaltet")
        self.assertEqual(switch_verb("on"), "eingeschaltet")
        self.assertEqual(switch_verb("pause"), "pausiert")
        self.assertEqual(switch_verb("off"), "ausgeschaltet")

    def test_pause_message_uses_chat_id(self):
        text = format_manual_switch_message(
            {"chat_id": 0, "source": "telegram"},
            "Hydro 193",
            "pause",
            ip="192.0.2.10",
        )
        self.assertEqual(
            text,
            "Nutzer mit Chat-ID 0 hat Gerät Hydro (192.0.2.10) pausiert.",
        )

    def test_on_message_dashboard(self):
        text = format_manual_switch_message(
            {"source": "dashboard", "username": "miningfarm"},
            "Hydro",
            "resume",
            ip="192.0.2.10",
        )
        self.assertEqual(
            text,
            "Nutzer mit Dashboard-Konto miningfarm hat Gerät Hydro (192.0.2.10) eingeschaltet.",
        )

    def test_identity_includes_full_ip_without_note_number(self):
        self.assertEqual(
            device_identity(
                {"type": "miner", "ip": "192.0.2.10", "label": "Hydro 193"}
            ),
            "Hydro (192.0.2.10)",
        )
        self.assertEqual(
            device_identity(
                {"type": "miner", "ip": "192.0.2.10", "label": "Hydro 395"}
            ),
            "Hydro (192.0.2.10)",
        )

    @patch("manual_switch_notify.notify_manual_switch")
    @patch("device_registry.execute_miner_command", return_value=True)
    def test_manual_source_notifies(self, _cmd, mock_notify):
        ok = execute_device_action(
            {"type": "miner", "ip": "192.0.2.10"},
            "pause",
            source="manual",
            actor={"chat_id": 1},
        )
        self.assertTrue(ok)
        mock_notify.assert_called_once()

    @patch("manual_switch_notify.notify_manual_switch")
    @patch("device_registry.execute_miner_command", return_value=True)
    def test_auto_source_does_not_notify(self, _cmd, mock_notify):
        ok = execute_device_action(
            {"type": "miner", "ip": "192.0.2.10"},
            "pause",
            source="auto",
        )
        self.assertTrue(ok)
        mock_notify.assert_not_called()


class TestHandSwitchRecipient(unittest.TestCase):
    def _write(self, directory: Path, name: str, payload) -> Path:
        path = directory / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_live_recipient_is_the_single_user_chat(self):
        self.assertEqual(MAINTENANCE_CHAT_ID, 0)
        ids = load_hand_switch_chat_ids()
        self.assertEqual(ids, [0])
        self.assertNotIn(0, ids)
        self.assertNotIn(0, ids)

    def test_alarms_still_use_every_connected_chat(self):
        ids = load_notify_chat_ids()
        self.assertIn(0, ids)
        self.assertIn(0, ids)
        self.assertNotIn(0, ids)

    def test_explicit_user_chat_in_token_config_is_the_only_recipient(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._write(
                root,
                "telegram_config.json",
                {
                    "telegram_token": "111:token-a",
                    "telegram_tokens": ["111:token-a", "222:token-b"],
                    "user_chat_id": 0,
                },
            )
            chats = self._write(root, "chats.json", [0, 0])
            energy = self._write(root, "energy.json", [0])
            empty = self._write(root, "empty.json", {"chat_ids": []})
            ids = load_hand_switch_chat_ids(
                config_path=config,
                chats_path=chats,
                energy_path=energy,
                error_config_path=empty,
                tailscale_path=empty,
            )
            self.assertEqual(ids, [0])

    def test_second_chat_is_excluded_when_token_config_has_no_user_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._write(root, "telegram_config.json", {"telegram_token": "111:token-a"})
            chats = self._write(root, "chats.json", [0, 0])
            energy = self._write(root, "energy.json", [0])
            empty = self._write(root, "empty.json", {"chat_ids": [0]})
            ids = load_hand_switch_chat_ids(
                config_path=config,
                chats_path=chats,
                energy_path=energy,
                error_config_path=empty,
                tailscale_path=empty,
            )
            self.assertEqual(ids, [0])

    def test_missing_user_chat_sends_nowhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._write(
                root, "telegram_config.json", {"telegram_token": "111:token-a", "user_chat_id": ""}
            )
            chats = self._write(root, "chats.json", [0, 0])
            energy = self._write(root, "energy.json", [])
            empty = self._write(root, "empty.json", {"chat_ids": []})
            ids = load_hand_switch_chat_ids(
                config_path=config,
                chats_path=chats,
                energy_path=energy,
                error_config_path=empty,
                tailscale_path=empty,
            )
            self.assertEqual(ids, [])
            with patch("manual_switch_notify._post_telegram_message") as post:
                sent = send_hand_switch_text(
                    "ping",
                    config_path=config,
                    chats_path=chats,
                    energy_path=energy,
                    error_config_path=empty,
                    tailscale_path=empty,
                )
            self.assertEqual(sent, 0)
            post.assert_not_called()

    def test_two_tokens_still_send_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._write(
                root,
                "telegram_config.json",
                {
                    "telegram_token": "111:token-a",
                    "telegram_tokens": ["111:token-a", "222:token-b"],
                    "user_chat_id": 0,
                },
            )
            chats = self._write(root, "chats.json", [0, 0])
            energy = self._write(root, "energy.json", [0])
            empty = self._write(root, "empty.json", {"chat_ids": []})
            with patch("manual_switch_notify._post_telegram_message") as post:
                sent = send_hand_switch_text(
                    "Handschaltung",
                    config_path=config,
                    chats_path=chats,
                    energy_path=energy,
                    error_config_path=empty,
                    tailscale_path=empty,
                )
            self.assertEqual(sent, 1)
            post.assert_called_once()
            token, chat_id, text = post.call_args[0]
            self.assertEqual(token, "111:token-a")
            self.assertEqual(chat_id, 0)
            self.assertEqual(text, "Handschaltung")
            self.assertNotEqual(chat_id, 0)
            self.assertNotEqual(chat_id, 0)


class TestDeviceIpInMessage(unittest.TestCase):
    def test_placeholder_name_does_not_replace_record_ip(self):
        device = {
            "name": "10.0.0.1",
            "label": "10.0.0.1",
            "ip": "192.0.2.10",
            "note": "Hydro",
        }
        with patch(
            "device_registry.load_miners_raw",
            return_value=[{"ip": "192.0.2.10", "note": "Hydro", "model": "Beispiel"}],
        ):
            self.assertEqual(device_ip(device), "192.0.2.10")
            self.assertEqual(device_display_name(device), "Hydro")
            text = format_manual_switch_message(
                {"source": "fremd", "name": "Handschaltung"},
                device_display_name(device),
                "pause",
                ip=device_ip(device),
            )
        self.assertEqual(text, "Nutzer hat Gerät Hydro (192.0.2.10) pausiert.")
        self.assertNotIn("10.0.0.1", text)

    def test_notify_sends_record_ip_once_to_user_chat(self):
        with patch("device_registry.load_miners_raw", return_value=[]):
            with patch("manual_switch_notify._post_telegram_message") as post:
                text = notify_manual_switch(
                    {"name": "10.0.0.1", "ip": "192.0.2.10"},
                    "pause",
                    actor={"source": "fremd", "name": "Handschaltung"},
                    background=False,
                )
        self.assertNotIn("10.0.0.1", text or "")
        self.assertIn("192.0.2.10", text or "")
        post.assert_called_once()
        self.assertEqual(post.call_args[0][1], 0)
        self.assertNotIn("10.0.0.1", post.call_args[0][2])


if __name__ == "__main__":
    unittest.main()
