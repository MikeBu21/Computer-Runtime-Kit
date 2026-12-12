# -*- coding: utf-8 -*-
"""Sonderbetrieb: benannte Wechselrichter-Parameter, getrennt vom Elektriker-Normalbetrieb.

Der Normalbetrieb liest diese Datei nicht. Schreiben ist nur erlaubt, wenn unter
Steuerung die drei Nutzen-Schalter aus sind.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

BACKEND_DIR = Path(__file__).resolve().parent
STORE_FILE = BACKEND_DIR / "sonderbetrieb.json"
WRITE_BLOCKED_MESSAGE = (
    "Bitte schalten Sie zuerst unter Steuerung alles aus: "
    "Behinderung der Netzspitzen, Energiegemeinschaft und Bärsentarif."
)
SUCCESS_MESSAGE = "Erfolgreich reingeschrieben"

_PROFILE_CANDIDATES = (
    Path("/home/piminer/homeassistant/config/custom_components/solarman/inverter_definitions/deye_hybrid.yaml"),
    BACKEND_DIR.parents[2] / "homeassistant/config/custom_components/solarman/inverter_definitions/deye_hybrid.yaml",
)
_WRITABLE = {"number", "switch", "select"}
_SWITCH_ON = {"1", "an", "ein", "on", "true", "yes", "ja"}


def profile_path() -> Optional[Path]:
    for path in _PROFILE_CANDIDATES:
        if path.is_file():
            return path
    return None


def _scale(raw: Any) -> float:
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else 1
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 1.0
    if value == 0:
        return 1.0
    return value


def _lookup_options(item: Dict[str, Any]) -> List[Dict[str, str]]:
    options: List[Dict[str, str]] = []
    for row in item.get("lookup") or []:
        if not isinstance(row, dict) or "key" not in row:
            continue
        key = row.get("key")
        if isinstance(key, (list, tuple)):
            key = key[0] if key else None
        try:
            number = int(key)
        except (TypeError, ValueError):
            continue
        options.append({"value": str(number & 0xFFFF), "label": str(row.get("value") or number)})
    return options


def _catalog_row(group: str, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    platform = str(item.get("platform") or "").strip().lower()
    if platform not in _WRITABLE:
        return None
    registers = item.get("registers") or []
    if not isinstance(registers, list) or len(registers) != 1:
        return None
    try:
        register = int(registers[0]) & 0xFFFF
    except (TypeError, ValueError):
        return None
    name = str(item.get("name") or "").strip()
    if not name:
        return None
    kind = platform
    options = _lookup_options(item) if kind == "select" else []
    if kind == "switch":
        options = [{"value": "0", "label": "Aus"}, {"value": "1", "label": "An"}]
    return {
        "id": f"{register:04X}",
        "name": name,
        "group": group,
        "register": register,
        "kind": kind,
        "unit": str(item.get("uom") or ""),
        "scale": _scale(item.get("scale", 1)),
        "signed": int(item.get("rule") or 0) == 2,
        "description": str(item.get("description") or ""),
        "options": options,
    }


@lru_cache(maxsize=1)
def catalog() -> tuple:
    path = profile_path()
    if path is None:
        return ()
    profile = yaml.safe_load(path.read_text(encoding="utf-8"))
    rows: List[Dict[str, Any]] = []
    seen = set()
    for group in profile.get("parameters") or []:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("group") or "")
        for item in group.get("items") or []:
            if not isinstance(item, dict):
                continue
            row = _catalog_row(group_name, item)
            if row is None or row["register"] in seen:
                continue
            seen.add(row["register"])
            rows.append(row)
    return tuple(rows)


def catalog_by_register() -> Dict[int, Dict[str, Any]]:
    return {int(item["register"]): item for item in catalog()}


def steuerung_blocks() -> bool:
    """True, wenn Netzspitzen-Planung, Energiegemeinschaft oder Börsentarif an ist."""
    from energie_steuerung import load_settings

    data = load_settings()
    return bool(
        data.get("algorithmische_planung")
        or data.get("gemeinschaft_nutzen")
        or data.get("boersentarif_nutzen")
    )


def _load_raw() -> List[Dict[str, Any]]:
    if not STORE_FILE.is_file():
        return []
    try:
        payload = json.loads(STORE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    fields = payload.get("fields") if isinstance(payload, dict) else None
    if not isinstance(fields, list):
        return []
    return _normalize(fields)


def _normalize(fields: Any) -> List[Dict[str, Any]]:
    known = catalog_by_register()
    out: List[Dict[str, Any]] = []
    if not isinstance(fields, list):
        return out
    for row in fields:
        if not isinstance(row, dict):
            continue
        try:
            register = int(row.get("register")) & 0xFFFF
        except (TypeError, ValueError):
            continue
        if register not in known:
            continue
        value = "" if row.get("value") is None else str(row.get("value")).strip()
        out.append(
            {
                "name": str(row.get("name") or "").strip(),
                "register": register,
                "value": value,
            }
        )
    return out


def _store(fields: List[Dict[str, Any]]) -> None:
    STORE_FILE.write_text(
        json.dumps({"fields": fields}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def load_view() -> Dict[str, Any]:
    return {"ok": True, "catalog": list(catalog()), "fields": _load_raw()}


def save_fields(fields: Any) -> Dict[str, Any]:
    stored = _normalize(fields)
    _store(stored)
    return {"ok": True, "message": "Gespeichert.", "fields": stored}


def to_raw(item: Dict[str, Any], value: str) -> int:
    text = str(value).strip()
    if text == "":
        raise ValueError("Wert fehlt")
    kind = item["kind"]
    if kind == "switch":
        return 1 if text.lower() in _SWITCH_ON else 0
    if kind == "select":
        for option in item.get("options") or []:
            if text == str(option.get("value")) or text.lower() == str(option.get("label") or "").lower():
                return int(option["value"]) & 0xFFFF
        return int(round(float(text.replace(",", ".")))) & 0xFFFF
    number = float(text.replace(",", "."))
    scale = float(item.get("scale") or 1)
    raw = int(round(number / scale))
    if item.get("signed"):
        if raw < -32768 or raw > 32767:
            raise ValueError("Wert außerhalb des Registers")
        return raw & 0xFFFF
    if raw < 0 or raw > 65535:
        raise ValueError("Wert außerhalb des Registers")
    return raw


def from_raw(item: Dict[str, Any], raw: int) -> str:
    word = int(raw) & 0xFFFF
    if item["kind"] == "switch":
        return "1" if word else "0"
    if item["kind"] == "select":
        return str(word)
    signed = word - 0x10000 if item.get("signed") and word >= 0x8000 else word
    shown = signed * float(item.get("scale") or 1)
    if abs(shown - round(shown)) < 1e-6:
        return str(int(round(shown)))
    return f"{shown:.6f}".rstrip("0").rstrip(".")


def _connection() -> tuple:
    from bms_seite import _writer_serial, load_settings

    settings = load_settings()
    host = str(settings.get("modbus_host") or "").strip()
    port = int(settings.get("modbus_port") or 8899)
    unit = int(settings.get("modbus_unit") or 1)
    serial = int(_writer_serial(settings) or 0)
    if not host:
        raise OSError("Keine Wechselrichter-Adresse gespeichert.")
    return host, port, unit, serial


def _send_register(host: str, port: int, unit: int, serial: int, address: int, raw: int) -> None:
    """Ein Register schreiben. Am Logger Funktionscode 16, sonst der Modbus-Einzelweg."""
    from bms_seite import write_register, write_solarman_multiple

    if int(port) == 8899 or serial:
        if not serial:
            raise OSError("Solarman-Seriennummer fehlt")
        write_solarman_multiple(host, port, unit, serial, address, raw)
        return
    write_register(host, port, unit, address, raw, serial)


def _rows(fields: Any) -> List[Dict[str, Any]]:
    return _normalize(fields) if fields is not None else _load_raw()


def _named(rows: List[Dict[str, Any]]) -> Optional[str]:
    if not rows:
        return "Keine Felder zum Schreiben."
    missing = [row for row in rows if not row["name"]]
    if missing:
        return "Jedes Feld braucht einen eigenen Namen."
    empty = [row["name"] for row in rows if row["value"] == ""]
    if empty:
        return "Wert fehlt bei " + empty[0] + "."
    return None


def read_fields(fields: Any = None) -> Dict[str, Any]:
    from bms_seite import read_holding

    rows = _rows(fields)
    if not rows:
        return {"ok": False, "message": "Keine Felder zum Lesen.", "fields": []}
    unnamed = [row for row in rows if not row["name"]]
    if unnamed:
        return {"ok": False, "message": "Jedes Feld braucht einen eigenen Namen.", "fields": rows}
    known = catalog_by_register()
    try:
        host, port, unit, serial = _connection()
    except OSError as exc:
        return {"ok": False, "message": str(exc), "fields": rows}
    updated: List[Dict[str, Any]] = []
    for row in rows:
        item = known[row["register"]]
        try:
            raw = read_holding(host, port, unit, serial, row["register"])
        except OSError as exc:
            return {"ok": False, "message": f"{row['name']}: {exc}", "fields": rows}
        updated.append({**row, "value": from_raw(item, raw)})
    _store(updated)
    return {"ok": True, "message": "Vom Wechselrichter gelesen.", "fields": updated}


def write_fields(fields: Any = None) -> Dict[str, Any]:
    if steuerung_blocks():
        return {"ok": False, "blocked": True, "message": WRITE_BLOCKED_MESSAGE, "fields": _rows(fields)}
    rows = _rows(fields)
    problem = _named(rows)
    if problem:
        return {"ok": False, "message": problem, "fields": rows}
    known = catalog_by_register()
    try:
        host, port, unit, serial = _connection()
    except OSError as exc:
        return {"ok": False, "message": str(exc), "fields": rows}
    for row in rows:
        item = known[row["register"]]
        try:
            raw = to_raw(item, row["value"])
            _send_register(host, port, unit, serial, row["register"], raw)
        except (OSError, ValueError) as exc:
            return {"ok": False, "message": f"{row['name']}: {exc}", "fields": rows}
    _store(rows)
    return {"ok": True, "message": SUCCESS_MESSAGE, "fields": rows}
