# -*- coding: utf-8 -*-
"""Anlagen-Backup: Steuerwerte, Lernstände und Historie.

Das öffentliche Repo enthält das verschlüsselte Archiv und die Geräteliste
mit Name, Seriennummer und Backup-Schlüssel. Passwörter, Tokens und
Einladungscodes werden vor dem Packen entfernt und beim Zurückspielen nicht
überschrieben.
"""
from __future__ import annotations

import base64
import calendar
import hashlib
import io
import json
import os
import re
import socket
import tarfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

BACKEND_DIR = Path(__file__).resolve().parent
SCHEDULE_FILE = BACKEND_DIR / "anlagen_backup_schedule.json"
AUTO_KEY_FILE = BACKEND_DIR / "anlagen_backup_auto.json"
DEFAULT_INTERVAL_MONTHS = 3
RETRY_GAP = timedelta(hours=24)
OWNER = "MikeBu21"
REPO_NAME = "piminer-anlagenstand"
BRANCH = "main"
CODE_PREFIX = "pim1"
CATALOG_NAME = "katalog.json"
RAW_URL = (
    f"https://raw.githubusercontent.com/{OWNER}/{REPO_NAME}/{BRANCH}/backups/{{backup_id}}.bin"
)
API_ROOT = "https://api.github.com"

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 40 * 1024 * 1024

SECRET_KEYS = {
    "password",
    "login_password",
    "telegram_token",
    "token",
    "refresh_token",
    "access_token",
    "api_key",
    "secret",
    "chat_id",
    "chat_ids",
    "user_chat_id",
    "invite_code",
    "invite_codes",
}

# Beim Zurückspielen bleiben die lokalen Zugangsdaten stehen.
PRESERVE_KEYS = {
    "dashboard_settings.json": ("login_password",),
    "telegram_config.json": ("telegram_token",),
    "energiegemeinschaft_settings.json": ("invite_code", "invite_codes"),
}

EXACT_FILES = {
    "energie_steuerung.json",
    "boersenhandel_settings.json",
    "bms_test_settings.json",
    "control_algorithm_config.json",
    "ha_devices.json",
    "gpio_pins.json",
    "miners.json",
    "commands.json",
    "energiegemeinschaft_settings.json",
    "telegram_config.json",
    "dashboard_settings.json",
    "control_algorithm_learning_store.json",
    "control_algorithm_state.json",
    "control_algorithm_steering_history.json",
    "control_latches.json",
    "energy_monitor/control_latches.json",
    "energy_monitor/grundverbrauch_rechner.json",
    "hashrate_timeseries_24h.json",
    "bms_test_log.json",
    "maintenance_watchdog_state.json",
    "energy_monitor/action_log.txt",
}

DENIED_NAMES = {
    "telegram_chats.json",
    "credentials.json",
    "energy_chat_ids.json",
    "tailscaled.state",
    "anlagen_backup_auto.json",
    "anlagen_backup_schedule.json",
}

_TOKEN_RE = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b|\btskey-[A-Za-z0-9_-]{10,}")
_GITHUB_TOKEN_RE = re.compile(r"\b(?:ghp_|github_pat_|gho_|ghu_|ghs_)[A-Za-z0-9_]{20,}\b")
_CODE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def is_allowed(rel: str) -> bool:
    """Nur relative Datenpfade aus der Allowlist. Kein Programmcode."""
    rel = str(rel or "").replace("\\", "/").strip()
    if not rel or rel.startswith("/") or rel.startswith("files/"):
        return False
    parts = [part for part in rel.split("/") if part != ""]
    if not parts or any(part in ("..", ".") for part in parts):
        return False
    if any(part.startswith(".") or part == "__pycache__" for part in parts):
        return False
    name = parts[-1]
    if name in DENIED_NAMES or name.endswith((".py", ".pyc")):
        return False
    if rel in EXACT_FILES:
        return True
    if (
        len(parts) == 2
        and parts[0] == "energy_monitor"
        and name.endswith(".json")
    ):
        return True
    if (
        len(parts) == 3
        and parts[0] == "energy_monitor"
        and parts[1] == "energy_timeseries_days"
        and name.endswith(".json")
    ):
        return True
    return False


def strip_secrets(node: Any) -> Any:
    """Schlüssel und erkennbare Tokens aus JSON entfernen."""
    if isinstance(node, dict):
        cleaned: Dict[str, Any] = {}
        for key, value in node.items():
            if str(key) in SECRET_KEYS:
                continue
            cleaned[str(key)] = strip_secrets(value)
        return cleaned
    if isinstance(node, list):
        return [strip_secrets(item) for item in node]
    if isinstance(node, str):
        return _redact_text(node)
    return node


def _redact_text(text: str) -> str:
    text = _TOKEN_RE.sub("", text)
    return _GITHUB_TOKEN_RE.sub("", text)


def prepare_bytes(rel: str, raw: bytes) -> bytes:
    if rel.endswith(".json"):
        try:
            loaded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"{rel} ist kein lesbares JSON.") from exc
        return (json.dumps(strip_secrets(loaded), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    return _redact_text(text).encode("utf-8")


def collect_files(root: Path) -> Dict[str, bytes]:
    found: Dict[str, bytes] = {}
    if not root.is_dir():
        raise RuntimeError("Backup-Quelle fehlt.")
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root).as_posix()
        if not is_allowed(rel):
            continue
        raw = path.read_bytes()
        if len(raw) > MAX_FILE_BYTES:
            raise RuntimeError(f"{rel} ist zu groß für ein Backup.")
        found[rel] = prepare_bytes(rel, raw)
    if not found:
        raise RuntimeError("Keine Sicherungsdateien gefunden.")
    return found


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_archive(files: Dict[str, bytes]) -> bytes:
    manifest = {
        "format": 1,
        "files": [
            {"path": rel, "size": len(data), "sha256": _sha256(data)}
            for rel, data in sorted(files.items())
        ],
    }
    total = sum(item["size"] for item in manifest["files"])
    if total > MAX_ARCHIVE_BYTES:
        raise RuntimeError("Das Backup ist zu groß.")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        _add_bytes(tar, "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
        for rel, data in sorted(files.items()):
            _add_bytes(tar, f"files/{rel}", data)
    return buffer.getvalue()


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mtime = 0
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def encrypt_archive(archive: bytes, backup_id: str, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(key) != 32:
        raise RuntimeError("Sicherungsschlüssel hat nicht 32 Bytes.")
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, archive, _aad(backup_id))
    envelope = {
        "v": 1,
        "alg": "AES-256-GCM",
        "id": backup_id,
        "nonce": _b64(nonce),
        "ct": _b64(ct),
    }
    return (json.dumps(envelope) + "\n").encode("utf-8")


def decrypt_archive(blob: bytes, backup_id: str, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        envelope = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Das Backup ist kein lesbares Archiv.") from exc
    if not isinstance(envelope, dict) or envelope.get("id") != backup_id:
        raise RuntimeError("Die Backup-Kennung passt nicht zum Archiv.")
    try:
        nonce = base64.b64decode(str(envelope.get("nonce") or ""))
        ct = base64.b64decode(str(envelope.get("ct") or ""))
        return AESGCM(key).decrypt(nonce, ct, _aad(backup_id))
    except Exception as exc:
        raise RuntimeError("Der Backup-Code öffnet dieses Archiv nicht.") from exc


def _aad(backup_id: str) -> bytes:
    return f"piminer-backup:{backup_id}".encode("utf-8")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def new_identity() -> Tuple[str, bytes]:
    backup_id = base64.urlsafe_b64encode(os.urandom(18)).decode("ascii").rstrip("=")
    key = os.urandom(32)
    return backup_id, key


def format_code(backup_id: str, key: bytes) -> str:
    key_text = base64.urlsafe_b64encode(key).decode("ascii").rstrip("=")
    return f"{CODE_PREFIX}.{backup_id}.{key_text}"


def parse_code(text: str) -> Tuple[str, bytes]:
    raw = str(text or "").strip()
    parts = raw.split(".", 2)
    if len(parts) != 3 or parts[0] != CODE_PREFIX or not _CODE_ID_RE.fullmatch(parts[1]):
        raise RuntimeError("Der Backup-Code hat nicht das erwartete Format.")
    padded = parts[2] + "=" * (-len(parts[2]) % 4)
    try:
        key = base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as exc:
        raise RuntimeError("Der Schlüssel im Backup-Code ist ungültig.") from exc
    if len(key) != 32:
        raise RuntimeError("Der Schlüssel im Backup-Code ist ungültig.")
    return parts[1], key


def raw_url(backup_id: str) -> str:
    return RAW_URL.format(backup_id=backup_id)


def build_encrypted(root: Path | None = None) -> Dict[str, Any]:
    files = collect_files(Path(root or BACKEND_DIR))
    archive = build_archive(files)
    backup_id, key = new_identity()
    blob = encrypt_archive(archive, backup_id, key)
    return {
        "id": backup_id,
        "key": key,
        "blob": blob,
        "files": len(files),
        "code": format_code(backup_id, key),
        "url": raw_url(backup_id),
    }


def community_label() -> str:
    """Frei eingetragener Name auf der Seite Energiegemeinschaft."""
    try:
        from energiegemeinschaft_mesh import mesh_settings

        return str(mesh_settings().get("display_name") or "").strip()
    except Exception:
        return ""


def controller_label() -> str:
    return socket.gethostname().split(".")[0].strip() or "unbekannt"


def device_name() -> str:
    """Anzeigename dieser Steuerung: Hüttenname, sonst der Hostname."""
    hut = community_label()
    name = controller_label()
    if hut and name and hut != name:
        return f"{hut} ({name})"
    return hut or name or "Unbekannt"


def controller_serial() -> str:
    """Dieselbe Seriennummer, aus der die Gerätekennung gebildet wird."""
    try:
        from energiegemeinschaft_mesh import device_serial

        return str(device_serial() or "").strip()
    except Exception:
        return ""


def backup_list_text(devices: List[Dict[str, Any]]) -> str:
    """Gerätename, darunter Dateiname und Zeitpunkt jedes Backups."""
    lines = ["Backup-Liste"]
    rows = [item for item in devices if isinstance(item, dict)]
    rows.sort(key=lambda item: str(item.get("name") or "").lower())
    if not rows:
        lines.append("Keine Backups vorhanden.")
        return "\n".join(lines)
    for device in rows:
        lines.append(str(device.get("name") or "Unbekannt"))
        backups = [item for item in (device.get("backups") or []) if isinstance(item, dict)]
        backups.sort(key=lambda item: str(item.get("at") or ""), reverse=True)
        for item in backups:
            stamp = str(item.get("at") or "").replace("T", " ")[:16]
            lines.append(f"{item.get('file') or ''}  {stamp}".rstrip())
    text = "\n".join(lines)
    if len(text) > 3500:
        text = text[:3400].rstrip() + "\n…"
    return text


def _backup_item(filename: str, at: str, code: str = "") -> Dict[str, str]:
    item = {"file": filename, "at": at}
    if code:
        item["code"] = code
    return item


def merge_catalog(
    catalog: Dict[str, Any],
    *,
    device_id: str,
    name: str,
    filename: str,
    at: str,
    remote_files: Optional[List[str]] = None,
    serial: str = "",
    code: str = "",
) -> Dict[str, Any]:
    """Hängt das neue Backup an das Gerät. Andere Geräte bleiben stehen."""
    devices: List[Dict[str, Any]] = []
    for raw in catalog.get("devices") or []:
        if not isinstance(raw, dict) or raw.get("id") == "_unbekannt":
            continue
        backups = []
        for item in raw.get("backups") or []:
            if isinstance(item, dict) and str(item.get("file") or "").endswith(".bin"):
                backups.append(
                    _backup_item(
                        str(item.get("file")),
                        str(item.get("at") or ""),
                        str(item.get("code") or ""),
                    )
                )
        devices.append(
            {
                "id": str(raw.get("id") or ""),
                "name": str(raw.get("name") or "Unbekannt"),
                "serial": str(raw.get("serial") or ""),
                "backups": backups,
            }
        )
    target = next((item for item in devices if item["id"] == device_id), None)
    if target is None:
        target = {
            "id": device_id,
            "name": name or "Unbekannt",
            "serial": serial,
            "backups": [],
        }
        devices.append(target)
    else:
        if name:
            target["name"] = name
        if serial:
            target["serial"] = serial
    found = False
    for item in target["backups"]:
        if item["file"] == filename:
            item["at"] = at
            if code:
                item["code"] = code
            found = True
    if not found:
        target["backups"].append(_backup_item(filename, at, code))
    if remote_files is not None:
        present = {item for item in remote_files if str(item).endswith(".bin")}
        present.add(filename)
        owned = set()
        for device in devices:
            device["backups"] = [item for item in device["backups"] if item["file"] in present]
            owned.update(item["file"] for item in device["backups"])
        missing = sorted(present - owned)
        if missing:
            devices.append(
                {
                    "id": "_unbekannt",
                    "name": "Unbekannt",
                    "backups": [{"file": item, "at": ""} for item in missing],
                }
            )
    devices = [item for item in devices if item["backups"]]
    devices.sort(key=lambda item: str(item["name"]).lower())
    return {"v": 1, "devices": devices}


def _github_json(method: str, url: str, payload: Optional[dict] = None) -> Tuple[int, Any]:
    """Wie die GitHub-Hilfe, aber Verzeichnislisten bleiben Listen."""
    from public_update import _github_auth

    username, password = _github_auth()
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "piminer-anlagen-backup",
            "Authorization": f"Basic {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            raw = response.read().decode("utf-8")
            body = json.loads(raw) if raw.strip() else {}
            return int(response.status), body
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw.strip() else {}
        except Exception:
            body = {"message": raw[:200]}
        return int(exc.code), body
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Backup-Liste konnte nicht geladen werden.") from exc


def _backup_dir_url() -> str:
    return f"{API_ROOT}/repos/{OWNER}/{REPO_NAME}/contents/backups?ref={BRANCH}"


def _catalog_url() -> str:
    return f"{API_ROOT}/repos/{OWNER}/{REPO_NAME}/contents/backups/{CATALOG_NAME}"


def _remote_backup_names() -> List[str]:
    code, body = _github_json("GET", _backup_dir_url())
    if code == 404:
        return []
    if code in (401, 403):
        raise RuntimeError("Hinterlegte GitHub-Anmeldung fehlt oder wurde abgelehnt.")
    if code != 200 or not isinstance(body, list):
        raise RuntimeError(f"Backup-Liste nicht lesbar ({code}).")
    names: List[str] = []
    for item in body:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if item.get("type") == "file" and name.endswith(".bin"):
            names.append(name)
    return names


def _read_catalog() -> Tuple[Dict[str, Any], Optional[str]]:
    code, body = _github_json("GET", _catalog_url())
    if code == 404:
        return {"v": 1, "devices": []}, None
    if code in (401, 403):
        raise RuntimeError("Hinterlegte GitHub-Anmeldung fehlt oder wurde abgelehnt.")
    if code != 200 or not isinstance(body, dict):
        raise RuntimeError(f"Backup-Katalog nicht lesbar ({code}).")
    try:
        data = json.loads(base64.b64decode(str(body.get("content") or "")).decode("utf-8"))
    except Exception as exc:
        raise RuntimeError("Backup-Katalog ist unlesbar.") from exc
    if not isinstance(data, dict):
        data = {"v": 1, "devices": []}
    sha = str(body.get("sha") or "").strip() or None
    return data, sha


def _write_catalog(catalog: Dict[str, Any], sha: Optional[str]) -> int:
    payload: Dict[str, Any] = {
        "message": "Backup-Liste aktualisiert",
        "content": base64.b64encode(
            json.dumps(catalog, ensure_ascii=False, indent=2).encode("utf-8")
        ).decode("ascii"),
        "branch": BRANCH,
    }
    if sha:
        payload["sha"] = sha
    code, _body = _github_json("PUT", _catalog_url(), payload)
    return code


def publish_backup_index(entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Schreibt den Gerätenamen und die Datei in den Katalog und gibt alle Geräte zurück."""
    filename = str(entry.get("file") or "")
    if not filename.endswith(".bin"):
        raise RuntimeError("Backup-Dateiname fehlt.")
    code = 0
    for attempt in range(3):
        remote = _remote_backup_names()
        catalog, sha = _read_catalog()
        merged = merge_catalog(
            catalog,
            device_id=str(entry.get("device_id") or "steuerung"),
            name=str(entry.get("name") or "Unbekannt"),
            filename=filename,
            at=str(entry.get("at") or ""),
            remote_files=remote,
            serial=str(entry.get("serial") or ""),
            code=str(entry.get("code") or ""),
        )
        code = _write_catalog(merged, sha)
        if code in (200, 201):
            return list(merged["devices"])
        if code in (409, 422) and attempt < 2:
            time.sleep(1)
            continue
        break
    if code in (401, 403):
        raise RuntimeError("Hinterlegte GitHub-Anmeldung fehlt oder wurde abgelehnt.")
    raise RuntimeError(f"Backup-Katalog nicht geschrieben ({code}).")


def _notice_entry(
    backup_id: str,
    device_id: Optional[str] = None,
    code: str = "",
) -> Dict[str, str]:
    return {
        "device_id": device_id or controller_identity(),
        "name": device_name(),
        "serial": controller_serial(),
        "file": f"{backup_id}.bin",
        "code": code,
        "at": datetime.now().isoformat(timespec="seconds"),
    }


def notify_backup(entry: Dict[str, Any]) -> str:
    """Schreibt die Geräteliste fort. Es wird nichts per Telegram gesendet."""
    try:
        publish_backup_index(entry)
    except Exception as exc:
        return str(exc)
    return ""


def backup_device_rows() -> List[Dict[str, str]]:
    """Name, neuester Backup-Schlüssel und Seriennummer je Gerät aus dem Katalog."""
    catalog, _sha = _read_catalog()
    rows: List[Dict[str, str]] = []
    for device in catalog.get("devices") or []:
        if not isinstance(device, dict) or device.get("id") == "_unbekannt":
            continue
        backups = [item for item in (device.get("backups") or []) if isinstance(item, dict)]
        backups.sort(key=lambda item: str(item.get("at") or ""), reverse=True)
        key = ""
        for item in backups:
            key = str(item.get("code") or "").strip()
            if key:
                break
        rows.append(
            {
                "name": str(device.get("name") or "Unbekannt"),
                "serial": str(device.get("serial") or ""),
                "key": key,
            }
        )
    rows.sort(key=lambda item: item["name"].lower())
    return rows


def create_and_upload(root: Path | None = None) -> Dict[str, Any]:
    packed = build_encrypted(root)
    upload_blob(packed["blob"], packed["id"])
    listed = notify_backup(_notice_entry(packed["id"], code=packed["code"]))
    message = (
        f"Backup mit {packed['files']} Dateien hochgeladen. "
        "Passwort, Telegram-Token und Einladungscodes sind nicht enthalten."
    )
    if listed:
        message += " Die Geräteliste wurde nicht aktualisiert: " + listed
    return {
        "code": packed["code"],
        "url": packed["url"],
        "files": packed["files"],
        "message": message,
        "telegram": listed,
    }


def ensure_backup_repo() -> None:
    from public_update import _github_api

    code, body = _github_api("GET", f"{API_ROOT}/repos/{OWNER}/{REPO_NAME}")
    if code == 200:
        if body.get("private") is True:
            raise RuntimeError("Das Backup-Repo existiert, ist aber privat. Es muss öffentlich sein.")
        return
    if code in (401, 403):
        raise RuntimeError("Hinterlegte GitHub-Anmeldung fehlt oder wurde abgelehnt.")
    if code not in (404, 301):
        raise RuntimeError(f"Backup-Repo nicht prüfbar ({code}).")
    code, body = _github_api(
        "POST",
        f"{API_ROOT}/user/repos",
        {
            "name": REPO_NAME,
            "private": False,
            "description": "Verschlüsselte Anlagenstände der Steuerung.",
            "auto_init": True,
        },
    )
    if code not in (200, 201, 422):
        detail = str(body.get("message") or "").strip() or f"HTTP {code}"
        raise RuntimeError(f"Öffentliches Backup-Repo konnte nicht angelegt werden: {detail}")
    code, body = _github_api("GET", f"{API_ROOT}/repos/{OWNER}/{REPO_NAME}")
    if code != 200:
        raise RuntimeError(
            "Das Backup-Repo liegt nicht unter MikeBu21/piminer-anlagenstand. "
            "Die hinterlegte GitHub-Anmeldung kann es dort nicht anlegen."
        )
    if body.get("private") is True:
        raise RuntimeError("Das Backup-Repo wurde privat angelegt. Es muss öffentlich sein.")


def controller_identity() -> str:
    """Hardware der Steuerung, nicht die geklonte SD-Karte.

    Dieselbe Quelle wie die Energiegemeinschaft: Seriennummer des Raspberry Pi,
    als SHA-256 gekürzt. Fehlt sie, bleibt der Hostname.
    """
    try:
        from energiegemeinschaft_mesh import device_fingerprint

        ident = str(device_fingerprint() or "").strip()
        if ident:
            return ident
    except Exception:
        pass
    host = socket.gethostname().split(".")[0].strip() or "steuerung"
    return hashlib.sha256(host.encode("utf-8")).hexdigest()[:32]


def auto_backup_id(identity: Optional[str] = None) -> str:
    """Stabiler Dateiname pro Steuerung: backups/auto<kennung>.bin."""
    ident = identity or controller_identity()
    safe = "".join(ch for ch in ident if ch.isalnum())
    if len(safe) < 16:
        safe = hashlib.sha256(ident.encode("utf-8")).hexdigest()
    return "auto" + safe[:32]


def load_auto_key(identity: str, path: Optional[Path] = None) -> bytes:
    """Fester 32-Byte-Schlüssel dieser Steuerung. Liegt nur lokal.

    Eine kopierte SD-Karte auf anderer Hardware bekommt einen neuen Schlüssel,
    damit sie die Datei der Ursprungssteuerung nicht öffnet oder überschreibt.
    """
    path = Path(path or AUTO_KEY_FILE)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            raw = base64.b64decode(str(data.get("key") or ""))
            if str(data.get("device") or "") == identity and len(raw) == 32:
                return raw
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    key = os.urandom(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"device": identity, "key": base64.b64encode(key).decode("ascii")},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key


def _existing_blob_sha(backup_id: str) -> Optional[str]:
    from public_update import _github_api

    code, body = _github_api(
        "GET",
        f"{API_ROOT}/repos/{OWNER}/{REPO_NAME}/contents/backups/{backup_id}.bin",
    )
    if code == 200:
        sha = str(body.get("sha") or "").strip()
        return sha or None
    if code == 404:
        return None
    if code in (401, 403):
        raise RuntimeError("Hinterlegte GitHub-Anmeldung fehlt oder wurde abgelehnt.")
    raise RuntimeError(f"Bestehende Backup-Datei nicht prüfbar ({code}).")


def upload_blob(blob: bytes, backup_id: str, replace: bool = False) -> str:
    from public_update import _github_api

    ensure_backup_repo()
    sha = _existing_blob_sha(backup_id) if replace else None
    url = f"{API_ROOT}/repos/{OWNER}/{REPO_NAME}/contents/backups/{backup_id}.bin"
    last: Dict[str, Any] = {}
    code = 0
    for attempt in range(3):
        payload = {
            "message": f"Anlagenstand {backup_id}",
            "content": base64.b64encode(blob).decode("ascii"),
            "branch": BRANCH,
        }
        if sha:
            payload["sha"] = sha
        code, body = _github_api("PUT", url, payload)
        if code in (200, 201):
            return raw_url(backup_id)
        last = body if isinstance(body, dict) else {}
        if replace and code in (409, 422) and attempt < 2:
            sha = _existing_blob_sha(backup_id)
            time.sleep(1)
            continue
        if code in (404, 409, 422) and attempt < 2:
            time.sleep(1)
            continue
        break
    detail = str(last.get("message") or "").strip() or "Upload abgelehnt"
    if code in (401, 403):
        raise RuntimeError("Hinterlegte GitHub-Anmeldung fehlt oder wurde abgelehnt.")
    raise RuntimeError(f"Backup wurde nicht hochgeladen: {detail}")


def download_blob(backup_id: str) -> bytes:
    request = urllib.request.Request(
        raw_url(backup_id),
        headers={"User-Agent": "piminer-anlagen-backup", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = response.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Backup nicht gefunden ({exc.code}).") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Backup konnte nicht geladen werden.") from exc
    if len(data) > MAX_ARCHIVE_BYTES * 2:
        raise RuntimeError("Das geladene Backup ist zu groß.")
    return data


def read_archive(archive: bytes) -> Dict[str, bytes]:
    if len(archive) > MAX_ARCHIVE_BYTES:
        raise RuntimeError("Das Backup ist zu groß.")
    try:
        tar = tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz")
    except tarfile.TarError as exc:
        raise RuntimeError("Das Backup-Archiv ist beschädigt.") from exc
    manifest_bytes = None
    packed: Dict[str, bytes] = {}
    with tar:
        for member in tar.getmembers():
            if member.issym() or member.islnk() or not member.isfile():
                raise RuntimeError("Das Archiv enthält unerlaubte Einträge.")
            name = str(member.name or "").replace("\\", "/")
            while name.startswith("./"):
                name = name[2:]
            if name.startswith("/") or ".." in name.split("/"):
                raise RuntimeError("Das Archiv enthält einen unsicheren Pfad.")
            if member.size > MAX_FILE_BYTES:
                raise RuntimeError("Eine Datei im Archiv ist zu groß.")
            handle = tar.extractfile(member)
            if handle is None:
                raise RuntimeError("Eine Datei im Archiv ist nicht lesbar.")
            data = handle.read()
            if len(data) != member.size:
                raise RuntimeError("Eine Datei im Archiv ist unvollständig.")
            if name == "manifest.json":
                manifest_bytes = data
                continue
            if not name.startswith("files/"):
                raise RuntimeError("Das Archiv enthält eine unbekannte Datei.")
            rel = name[len("files/") :]
            if not is_allowed(rel):
                raise RuntimeError(f"Nicht erlaubte Datei im Backup: {rel}")
            packed[rel] = data
    if manifest_bytes is None:
        raise RuntimeError("Dem Backup fehlt das Manifest.")
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Das Manifest ist unlesbar.") from exc
    entries = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(entries, list) or not entries:
        raise RuntimeError("Das Manifest enthält keine Dateien.")
    expected = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise RuntimeError("Das Manifest ist unvollständig.")
        rel = str(entry.get("path") or "")
        if not is_allowed(rel):
            raise RuntimeError(f"Nicht erlaubte Datei im Manifest: {rel}")
        expected[rel] = entry
    if set(expected) != set(packed):
        raise RuntimeError("Archiv und Manifest passen nicht zusammen.")
    for rel, entry in expected.items():
        data = packed[rel]
        try:
            size = int(entry.get("size"))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Das Manifest nennt eine ungültige Größe.") from exc
        if size != len(data) or str(entry.get("sha256") or "") != _sha256(data):
            raise RuntimeError(f"Prüfsumme stimmt nicht: {rel}")
    return packed


def _preserved_from(dest: Path) -> Dict[str, Dict[str, Any]]:
    kept: Dict[str, Dict[str, Any]] = {}
    for rel, keys in PRESERVE_KEYS.items():
        path = dest / rel
        if not path.is_file():
            continue
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(loaded, dict):
            continue
        values = {key: loaded[key] for key in keys if key in loaded}
        if values:
            kept[rel] = values
    return kept


def _apply_preserved(rel: str, data: bytes, kept: Dict[str, Dict[str, Any]]) -> bytes:
    if rel not in PRESERVE_KEYS:
        return data
    try:
        loaded = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{rel} ist kein lesbares JSON.") from exc
    if not isinstance(loaded, dict):
        return data
    loaded = strip_secrets(loaded)
    for key, value in (kept.get(rel) or {}).items():
        loaded[key] = value
    return (json.dumps(loaded, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def restore_files(files: Dict[str, bytes], dest: Path) -> List[str]:
    dest = dest.resolve()
    kept = _preserved_from(dest)
    written: List[str] = []
    for rel, data in sorted(files.items()):
        if not is_allowed(rel):
            raise RuntimeError(f"Nicht erlaubte Datei: {rel}")
        payload = _apply_preserved(rel, data, kept)
        target = (dest / rel).resolve()
        if dest != target and dest not in target.parents:
            raise RuntimeError(f"Unsicherer Zielpfad: {rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".partial")
        partial.write_bytes(payload)
        os.replace(partial, target)
        written.append(rel)
    return written


def content_fingerprint(files: Dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for rel, data in sorted(files.items()):
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def _interval_months(state: Dict[str, Any]) -> int:
    try:
        months = int(state.get("interval_months") or DEFAULT_INTERVAL_MONTHS)
    except (TypeError, ValueError):
        months = DEFAULT_INTERVAL_MONTHS
    return max(1, min(36, months))


def _parse_iso(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


def _add_months(moment: datetime, months: int) -> datetime:
    index = moment.month - 1 + int(months)
    year = moment.year + index // 12
    month = index % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def _load_schedule(path: Path) -> Dict[str, Any]:
    data: Dict[str, Any] = {"interval_months": DEFAULT_INTERVAL_MONTHS}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    data.pop("key", None)
    data["interval_months"] = _interval_months(data)
    return data


def _save_schedule(path: Path, state: Dict[str, Any]) -> None:
    stored = {key: value for key, value in state.items() if key != "key"}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")


def run_auto_backup(
    root: Optional[Path] = None,
    identity: Optional[str] = None,
    key_path: Optional[Path] = None,
    state_path: Optional[Path] = None,
    upload: Optional[Callable[..., str]] = None,
) -> Dict[str, Any]:
    """Ein Archiv mit dem festen Schlüssel. Unverändert: nicht packen, nicht hochladen."""
    identity = identity or controller_identity()
    backup_id = auto_backup_id(identity)
    files = collect_files(Path(root or BACKEND_DIR))
    fingerprint = content_fingerprint(files)
    state = _load_schedule(Path(state_path or SCHEDULE_FILE))
    if fingerprint == state.get("content_sha256") and state.get("backup_id") == backup_id:
        return {
            "uploaded": False,
            "reason": "unchanged",
            "backup_id": backup_id,
            "fingerprint": fingerprint,
        }
    key = load_auto_key(identity, key_path)
    blob = encrypt_archive(build_archive(files), backup_id, key)
    sender = upload or (lambda body, name: upload_blob(body, name, replace=True))
    url = sender(blob, backup_id)
    telegram = notify_backup(
        _notice_entry(backup_id, identity, code=format_code(backup_id, key))
    )
    return {
        "uploaded": True,
        "reason": "changed",
        "backup_id": backup_id,
        "fingerprint": fingerprint,
        "url": url,
        "files": len(files),
        "telegram": telegram,
    }


def maybe_scheduled_backup(
    now: Optional[datetime] = None,
    root: Optional[Path] = None,
    state_path: Optional[Path] = None,
    key_path: Optional[Path] = None,
    upload: Optional[Callable[..., str]] = None,
) -> Dict[str, Any]:
    """Alle interval_months Monate, Standard drei. Der Schlüssel bleibt lokal."""
    moment = now or datetime.now()
    if moment.tzinfo is not None:
        moment = moment.replace(tzinfo=None)
    path = Path(state_path or SCHEDULE_FILE)
    state = _load_schedule(path)
    months = _interval_months(state)
    last = _parse_iso(state.get("last_run_at"))
    if last is not None and moment < _add_months(last, months):
        return {"uploaded": False, "reason": "interval", "interval_months": months}
    attempt = _parse_iso(state.get("last_attempt_at"))
    if state.get("last_error") and attempt is not None and moment < attempt + RETRY_GAP:
        return {"uploaded": False, "reason": "retry", "interval_months": months}
    try:
        outcome = run_auto_backup(
            root=root,
            key_path=key_path,
            state_path=path,
            upload=upload,
        )
    except Exception as exc:
        state["last_attempt_at"] = moment.isoformat(timespec="seconds")
        state["last_error"] = str(exc)
        _save_schedule(path, state)
        raise
    state["last_run_at"] = moment.isoformat(timespec="seconds")
    state["last_attempt_at"] = state["last_run_at"]
    state["last_error"] = ""
    state["backup_id"] = outcome.get("backup_id")
    state["content_sha256"] = outcome.get("fingerprint")
    _save_schedule(path, state)
    outcome["interval_months"] = months
    return outcome


def restore_from_code(code: str, dest: Path | None = None, confirm: bool = False) -> Dict[str, Any]:
    if not confirm:
        raise RuntimeError("Wiederherstellen ersetzt Lernstände und Historie. Bitte bestätigen.")
    backup_id, key = parse_code(code)
    archive = decrypt_archive(download_blob(backup_id), backup_id, key)
    files = read_archive(archive)
    written = restore_files(files, Path(dest or BACKEND_DIR))
    return {
        "files": written,
        "message": (
            f"{len(written)} Dateien wiederhergestellt. "
            "Dienste neu starten, damit der Stand gelesen wird. "
            "Passwort, Telegram-Token und Einladungscodes wurden nicht überschrieben."
        ),
    }
