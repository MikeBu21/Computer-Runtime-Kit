# -*- coding: utf-8 -*-
"""Telegram bei manueller Ein-/Ausschaltung: ein Nutzer-Chat, eine Zustellung."""
from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

BACKEND_DIR = Path(__file__).resolve().parent
REPO_ROOT = BACKEND_DIR.parents[1]
CHAT_IDS_PATH = BACKEND_DIR / "telegram_chats.json"
ENERGY_CHAT_IDS_PATH = BACKEND_DIR / "config" / "energy_chat_ids.json"
ERROR_REPORT_CONFIG_PATH = REPO_ROOT / "scripts" / "error_log_pipeline" / "pi" / "config.json"
TAILSCALE_CONFIG_PATH = REPO_ROOT / "scripts" / "tailscale_notify" / "linux" / "config.json"
# Wartungsmitarbeiter. Alarme, Fehlerberichte und Tailscale gehen nur hierhin.
MAINTENANCE_CHAT_ID = 0
CONFIG_PATH = BACKEND_DIR / "telegram_config.json"

_IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")

SWITCH_ON = {"on", "resume"}
SWITCH_OFF = {"off", "pause"}
SWITCH_ACTIONS = SWITCH_ON | SWITCH_OFF


def is_manual_switch_action(action: str) -> bool:
    return str(action or "").strip().lower() in SWITCH_ACTIONS


def switch_verb(action: str) -> str:
    key = str(action or "").strip().lower()
    if key in SWITCH_ON:
        return "eingeschaltet"
    if key == "pause":
        return "pausiert"
    return "ausgeschaltet"


def _strip_trailing_number(name: str) -> str:
    """Notiz wie 'Hydro 193' → 'Hydro'; die Zahl steht nicht mehr in der Nachricht."""
    cleaned = re.sub(r"\s+\d+$", "", str(name or "").strip())
    return cleaned or str(name or "").strip()


def _is_ipv4(value: str) -> bool:
    match = _IPV4_RE.match(str(value or "").strip())
    if not match:
        return False
    return all(0 <= int(part) <= 255 for part in match.groups())


def _human_device_label(device: Dict[str, Any], ip_value: str) -> str:
    """Anzeigename. 10.0.0.1 im Namen ist kein Name, wenn die Geräte-IP anders ist."""
    texts: List[str] = []
    for key in ("label", "name", "note"):
        value = str(device.get(key) or "").strip()
        if value and value not in texts:
            texts.append(value)
    for value in texts:
        if not _is_ipv4(value):
            return value
    for value in texts:
        if ip_value and value != ip_value:
            continue
        return value
    return ""


def device_display_name(device: Optional[Dict[str, Any]]) -> str:
    device = device or {}
    label = _human_device_label(device, device_ip(device))
    if label:
        return _strip_trailing_number(label)
    if str(device.get("type") or "").lower() == "ha":
        entity = str(device.get("entity_id") or device.get("id") or "").strip()
        try:
            from device_registry import load_ha_devices_raw

            for d in load_ha_devices_raw():
                if d.get("entity_id") == entity:
                    return _strip_trailing_number(str(d.get("label") or entity))
        except Exception:
            pass
        return entity or "unbekanntes Gerät"
    resolved = device_ip(device)
    ip = resolved or str(device.get("ip") or device.get("id") or "").strip()
    try:
        from device_registry import load_miners_raw

        for m in load_miners_raw():
            if str(m.get("ip") or "") == ip:
                return _strip_trailing_number(str(m.get("note") or m.get("model") or ip))
    except Exception:
        pass
    return ip or "unbekanntes Gerät"


def device_ip(device: Optional[Dict[str, Any]]) -> str:
    """IP aus dem Geräteeintrag. Ein abweichender Name wie 10.0.0.1 ist keine IP."""
    device = device or {}
    primary = str(device.get("ip") or "").strip()
    names = {
        str(device.get(key) or "").strip()
        for key in ("label", "name", "note")
    }
    names.discard("")
    alternates: List[str] = []
    for key in ("host", "address", "miner_ip", "last_seen_ip"):
        value = str(device.get(key) or "").strip()
        if _is_ipv4(value) and value != primary and value not in alternates:
            alternates.append(value)
    # Die gespeicherte Adresse gewinnt. Steht dieselbe Ziffernfolge nur im Namen
    # und daneben eine andere Adresse, ist die andere die Geräte-IP.
    if _is_ipv4(primary) and primary in names and alternates:
        return alternates[0]
    if primary:
        return primary
    if alternates:
        return alternates[0]
    if str(device.get("type") or "").lower() == "ha":
        return ""
    ident = str(device.get("id") or "").strip()
    if _is_ipv4(ident):
        return ident
    return ""


def device_identity(device: Optional[Dict[str, Any]]) -> str:
    """Gerätename plus vollständige IP, damit eindeutig ist, was geschaltet wurde."""
    name = device_display_name(device)
    ip = device_ip(device)
    if ip and ip not in name:
        return f"{name} ({ip})"
    if ip:
        return ip
    entity = str((device or {}).get("entity_id") or "").strip()
    if entity and entity not in name:
        return f"{name} ({entity})"
    return name or "unbekanntes Gerät"


def format_actor(actor: Optional[Dict[str, Any]]) -> str:
    actor = actor or {}
    source = str(actor.get("source") or "").lower()
    chat_id = actor.get("chat_id")
    user_id = actor.get("user_id")
    name = str(actor.get("name") or actor.get("username") or "").strip()
    if chat_id is not None and str(chat_id).strip() != "":
        text = f"Nutzer mit Chat-ID {chat_id}"
        if user_id is not None and str(user_id) != str(chat_id):
            text += f" (User-ID {user_id})"
        if name:
            text += f" ({name})"
        return text
    if source == "dashboard" or actor.get("username"):
        user = name or "Dashboard"
        return f"Nutzer mit Dashboard-Konto {user}"
    return "Nutzer"


def format_manual_switch_message(
    actor: Optional[Dict[str, Any]],
    device_name: str,
    action: str,
    *,
    ip: str = "",
) -> str:
    ident = _strip_trailing_number(device_name)
    ip = str(ip or "").strip()
    # "10.0.0.1" als Name ist der Platzhalter, nicht die Adresse am Gerät.
    if _is_ipv4(ident) and ip and ident != ip:
        ident = ""
    if ip and ip not in ident:
        ident = f"{ident} ({ip})".strip() if ident else ip
    if not ident:
        ident = "unbekanntes Gerät"
    return (
        f"{format_actor(actor)} hat Gerät {ident} {switch_verb(action)}."
    )


def load_notify_chat_ids() -> List[int]:
    """Empfänger für Alarme und Meldungen.

    Chat-ID 0 ist kein Telegram-Chat. Solange keine Wartungs-ID gesetzt ist,
    gehen die Meldungen an die verbundenen Chats in telegram_chats.json.
    """
    ids: List[int] = []
    if MAINTENANCE_CHAT_ID:
        ids.append(int(MAINTENANCE_CHAT_ID))
    for chat_id in load_connected_chat_ids():
        if chat_id and chat_id not in ids:
            ids.append(chat_id)
    return ids


def _parse_chat_id(raw: Any) -> Optional[int]:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _load_json(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _ids_from_json_list(data: Any, *, list_key: str = "chat_ids") -> List[int]:
    items: Any = data
    if isinstance(data, dict):
        items = data.get(list_key) or []
    if not isinstance(items, list):
        return []
    ids: List[int] = []
    for item in items:
        parsed = _parse_chat_id(item)
        if parsed:
            ids.append(parsed)
    return ids


def _maintenance_recipient_ids(
    *,
    energy_path: Optional[Path] = None,
    error_config_path: Optional[Path] = None,
    tailscale_path: Optional[Path] = None,
) -> Set[int]:
    """Wartungsempfänger. Chat-ID 0 ist kein Telegram-Chat und bleibt draußen."""
    ids: Set[int] = set()
    if MAINTENANCE_CHAT_ID:
        ids.add(int(MAINTENANCE_CHAT_ID))
    for path, key in (
        (energy_path or ENERGY_CHAT_IDS_PATH, "chat_ids"),
        (error_config_path or ERROR_REPORT_CONFIG_PATH, "chat_ids"),
        (tailscale_path or TAILSCALE_CONFIG_PATH, "chat_ids"),
    ):
        ids.update(_ids_from_json_list(_load_json(path), list_key=key))
    return ids


def _explicit_user_chat_id(data: Any) -> Optional[int]:
    """Chat, der neben dem Bot-Token in telegram_config.json steht.

    Rückgabe None, wenn das Feld fehlt oder leer/0 ist. Dann darf nicht
    auf alle Chats ausgewichen werden.
    """
    if not isinstance(data, dict):
        return None
    for key in ("user_chat_id", "chat_id"):
        if key not in data:
            continue
        parsed = _parse_chat_id(data.get(key))
        if not parsed or parsed == int(MAINTENANCE_CHAT_ID or 0):
            return None
        return parsed
    return None


def _token_config_has_user_field(data: Any) -> bool:
    return isinstance(data, dict) and any(key in data for key in ("user_chat_id", "chat_id"))


def load_hand_switch_chat_ids(
    *,
    config_path: Optional[Path] = None,
    chats_path: Optional[Path] = None,
    energy_path: Optional[Path] = None,
    error_config_path: Optional[Path] = None,
    tailscale_path: Optional[Path] = None,
) -> List[int]:
    """Genau ein Empfänger für Handschaltungen, oder niemand.

    Zuerst das Nutzerfeld in telegram_config.json (wird beim Bot-Token
    gespeichert). Fehlt das Feld, bleibt der eine verbundene Chat, der
    nicht in den Wartungslisten steht. Stehen danach mehrere Chats übrig,
    geht die Meldung nirgendwohin — kein Fan-out über telegram_chats.json.
    """
    config = _load_json(config_path or CONFIG_PATH)
    if _token_config_has_user_field(config):
        chat_id = _explicit_user_chat_id(config)
        return [chat_id] if chat_id else []

    maintenance = _maintenance_recipient_ids(
        energy_path=energy_path,
        error_config_path=error_config_path,
        tailscale_path=tailscale_path,
    )
    user_ids: List[int] = []
    for chat_id in load_connected_chat_ids(chats_path):
        if not chat_id or chat_id in maintenance or chat_id in user_ids:
            continue
        user_ids.append(chat_id)
    if len(user_ids) == 1:
        return user_ids
    return []


def confirmation_chat_ids(actor: Optional[Dict[str, Any]] = None) -> List[int]:
    """Wartung plus der Nutzer, der selbst geschaltet hat."""
    ids = set(load_notify_chat_ids())
    if isinstance(actor, dict) and actor.get("chat_id") not in (None, ""):
        try:
            ids.add(int(actor["chat_id"]))
        except (TypeError, ValueError):
            pass
    return sorted(ids)


def load_connected_chat_ids(path: Optional[Path] = None) -> List[int]:
    p = path or CHAT_IDS_PATH
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return sorted({int(x) for x in data})
    except Exception:
        return []


def _load_bot_tokens(path: Optional[Path] = None) -> List[str]:
    """Nur Benachrichtigungs-Tokens aus telegram_config.json (kein Fehlerbericht)."""
    config_path = path or CONFIG_PATH
    if not config_path.is_file():
        return []
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    tokens: List[str] = []
    raw_list = data.get("telegram_tokens") if isinstance(data, dict) else None
    if isinstance(raw_list, list):
        for item in raw_list:
            value = str(item or "").strip()
            if value and value not in tokens:
                tokens.append(value)
    primary = str((data or {}).get("telegram_token") or "").strip() if isinstance(data, dict) else ""
    if primary and primary not in tokens:
        tokens.insert(0, primary)
    return tokens


def _load_bot_token(path: Optional[Path] = None) -> str:
    tokens = _load_bot_tokens(path)
    return tokens[0] if tokens else ""


def _post_telegram_message(token: str, chat_id: int, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = urllib.parse.urlencode(
        {"chat_id": str(chat_id), "text": text}
    ).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read(256)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"Telegram-Broadcast an {chat_id} fehlgeschlagen: {exc}")


def broadcast_text(text: str, *, chat_ids: Optional[Iterable[int]] = None) -> int:
    """Sendet an die Wartung, nicht an alle Bot-Nutzer. Rückgabe: Anzahl Versuche."""
    tokens = _load_bot_tokens()
    if not tokens or not text:
        return 0
    ids = list(chat_ids) if chat_ids is not None else load_notify_chat_ids()
    sent = 0
    for token in tokens:
        for chat_id in ids:
            _post_telegram_message(token, int(chat_id), text)
            sent += 1
    return sent


def send_hand_switch_text(
    text: str,
    *,
    config_path: Optional[Path] = None,
    chats_path: Optional[Path] = None,
    energy_path: Optional[Path] = None,
    error_config_path: Optional[Path] = None,
    tailscale_path: Optional[Path] = None,
) -> int:
    """Ein Token, ein Chat, ein sendMessage. Kein Fan-out, keine Doppelzustellung."""
    token = _load_bot_token(config_path)
    if not token or not text:
        return 0
    ids = load_hand_switch_chat_ids(
        config_path=config_path,
        chats_path=chats_path,
        energy_path=energy_path,
        error_config_path=error_config_path,
        tailscale_path=tailscale_path,
    )
    if len(ids) != 1:
        return 0
    _post_telegram_message(token, ids[0], text)
    return 1


def notify_manual_switch(
    device: Optional[Dict[str, Any]],
    action: str,
    *,
    actor: Optional[Dict[str, Any]] = None,
    background: bool = True,
) -> Optional[str]:
    """Nur Ein/Aus. Läuft im Hintergrund, blockiert die Schaltung nicht."""
    if not is_manual_switch_action(action):
        return None
    text = format_manual_switch_message(
        actor,
        device_display_name(device),
        action,
        ip=device_ip(device),
    )

    def _run() -> None:
        try:
            send_hand_switch_text(text)
        except Exception as exc:
            print(f"Manuelle-Schalt-Nachricht fehlgeschlagen: {exc}")

    if background:
        threading.Thread(target=_run, name="tg-manual-switch", daemon=True).start()
    else:
        _run()
    return text
