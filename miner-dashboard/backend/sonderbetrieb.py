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
_WRITABLE = {"number", "switch", "select", "time"}
# Seitenleiste wie in der DA Cloud. Control ist die Selbstprüfung und der
# Geräte-Ein/Aus-Schalter; die kommen nicht in den Sonderbetrieb.
# Menüs aus dem Handbuch SUN-5/12K-SG04LP3, Kapitel 5.5 bis 5.10.
# Control (Selbstprüfung, Geräte-Ein/Aus) und die Ladeeffizienz sind dort keine Einstellfelder.
_SKIP_NAMES = {"battery charging efficiency"}
_SIDEBAR_ORDER = (
    "Battery Setting",
    "System Work Mode",
    "Grid Setting",
    "Generator Port",
    "Advanced Function",
)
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


def _optional_number(raw: Any) -> Optional[float]:
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _bounds(item: Dict[str, Any], kind: str, scale: float) -> tuple:
    """Anzeige-Grenzen. configurable ist schon in der Einheit, range steht im Rohwert."""
    if kind in ("switch", "select"):
        return None, None, None
    configurable = item.get("configurable") if isinstance(item.get("configurable"), dict) else {}
    minimum = _optional_number(configurable.get("min"))
    maximum = _optional_number(configurable.get("max"))
    step = _optional_number(configurable.get("step"))
    if minimum is None and maximum is None:
        span = item.get("range") if isinstance(item.get("range"), dict) else {}
        raw_min = _optional_number(span.get("min"))
        raw_max = _optional_number(span.get("max"))
        if kind == "time":
            minimum, maximum = raw_min, raw_max
        else:
            if raw_min is not None:
                minimum = raw_min * scale
            if raw_max is not None:
                maximum = raw_max * scale
    if kind == "number" and step is None:
        step = scale if scale < 1 else 1.0
    return minimum, maximum, step


def _sidebar_group(source: str, name: str) -> Optional[str]:
    """Menü wie im Handbuch des SUN-12K-SG04LP3. None bleibt aus der Seitenleiste."""
    if source.strip().lower() == "control":
        return None
    text = name.strip().lower()
    if text in _SKIP_NAMES:
        return None
    if text in {
        "work mode",
        "energy pattern",
        "pv power",
        "off grid",
        "time of use",
        "zero export power",
        "export surplus",
        "export surplus power",
        "grid peak shaving",
    } or text.startswith("program "):
        return "System Work Mode"
    if text.startswith("grid"):
        return "Grid Setting"
    if text.startswith("smartload") or text in {"io mode", "generator min pv power", "generator grid side"} or "microinverter" in text:
        return "Generator Port"
    if text in {"generator peak shaving", "meter"}:
        return "Advanced Function"
    if text.startswith("generator") or text == "charging signal" or text.startswith("battery"):
        return "Battery Setting"
    return None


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
    kind = platform
    name = str(item.get("name") or "").strip()
    if not name and kind == "switch":
        name = "Ein/Aus"
    if not name:
        return None
    sidebar = _sidebar_group(group, name)
    if sidebar is None:
        return None
    options = _lookup_options(item) if kind == "select" else []
    if kind == "switch":
        value_map = item.get("value") if isinstance(item.get("value"), dict) else {}
        try:
            on_value = int(value_map.get("on", value_map.get(True, 1))) & 0xFFFF
            off_value = int(value_map.get("off", value_map.get(False, 0))) & 0xFFFF
        except (TypeError, ValueError):
            on_value, off_value = 1, 0
        options = [
            {"value": str(off_value), "label": "Aus"},
            {"value": str(on_value), "label": "An"},
        ]
    scale = _scale(item.get("scale", 1))
    minimum, maximum, step = _bounds(item, kind, scale)
    return {
        "id": f"{register:04X}",
        "name": name,
        "group": sidebar,
        "register": register,
        "kind": kind,
        "unit": str(item.get("uom") or ""),
        "scale": scale,
        "signed": int(item.get("rule") or 0) == 2,
        "description": str(item.get("description") or ""),
        "options": options,
        "minimum": minimum,
        "maximum": maximum,
        "step": step,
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
    order = {name: index for index, name in enumerate(_SIDEBAR_ORDER)}
    rows.sort(key=lambda row: order.get(row["group"], len(order)))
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


def _public_values(values: Dict[int, str]) -> Dict[str, str]:
    return {str(register): text for register, text in sorted(values.items())}


def _register_of(raw: Any) -> Optional[int]:
    try:
        return int(raw) & 0xFFFF
    except (TypeError, ValueError):
        return None


def _load_payload() -> Dict[str, Any]:
    if not STORE_FILE.is_file():
        return {}
    try:
        payload = json.loads(STORE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _display_value(register: int, value: str) -> str:
    item = catalog_by_register().get(register)
    if item is None or item["kind"] != "time" or not value or ":" in value:
        return value
    try:
        return from_raw(item, int(round(float(value.replace(",", ".")))))
    except (TypeError, ValueError):
        return value


def _remember(out: Dict[int, str], register: Optional[int], value: Any) -> None:
    if register is None or register not in catalog_by_register():
        return
    text = "" if value is None else str(value).strip()
    if text == "":
        return
    out[register] = _display_value(register, text)


def _load_values() -> Dict[int, str]:
    """Wert je Register. Neue Datei unter values, ältere benannte Zeilen unter fields."""
    payload = _load_payload()
    out: Dict[int, str] = {}
    values = payload.get("values")
    if isinstance(values, dict):
        for key, value in values.items():
            _remember(out, _register_of(key), value)
    for row in payload.get("fields") or []:
        if not isinstance(row, dict):
            continue
        register = _register_of(row.get("register"))
        if register in out:
            continue
        _remember(out, register, row.get("value"))
    return out


def _parse_submission(fields: Any) -> Dict[int, str]:
    out: Dict[int, str] = {}
    if isinstance(fields, dict):
        rows = [{"register": key, "value": value} for key, value in fields.items()]
    elif isinstance(fields, list):
        rows = fields
    else:
        return out
    for row in rows:
        if not isinstance(row, dict):
            continue
        register = _register_of(row.get("register"))
        if register is None or register not in catalog_by_register():
            continue
        text = "" if row.get("value") is None else str(row.get("value")).strip()
        out[register] = _display_value(register, text) if text else ""
    return out


def _load_name() -> str:
    return str(_load_payload().get("name") or "").strip()


def _store(values: Dict[int, str], name: Optional[str] = None) -> None:
    kept = {register: text for register, text in values.items() if str(text).strip() != ""}
    label = _load_name() if name is None else str(name).strip()
    STORE_FILE.write_text(
        json.dumps({"name": label, "values": _public_values(kept)}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def load_view() -> Dict[str, Any]:
    return {
        "ok": True,
        "catalog": list(catalog()),
        "values": _public_values(_load_values()),
        "name": _load_name(),
    }


def save_fields(fields: Any, name: Any = None) -> Dict[str, Any]:
    stored = {register: value for register, value in _parse_submission(fields).items() if value != ""}
    label = _load_name() if name is None else str(name or "").strip()
    _store(stored, name=label)
    return {"ok": True, "message": "Gespeichert.", "values": _public_values(stored), "name": label}


def _time_raw(text: str) -> int:
    cleaned = text.strip().replace(".", ":")
    if ":" in cleaned:
        hour_text, minute_text = cleaned.split(":", 1)
        hour = int(hour_text or 0)
        minute = int(minute_text or 0)
    else:
        digits = "".join(ch for ch in cleaned if ch.isdigit())
        if not digits:
            raise ValueError("Uhrzeit ungültig")
        if len(digits) <= 2:
            hour, minute = int(digits), 0
        else:
            hour, minute = int(digits[:-2] or 0), int(digits[-2:])
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        raise ValueError("Uhrzeit ungültig")
    return hour * 100 + minute


def to_raw(item: Dict[str, Any], value: str) -> int:
    text = str(value).strip()
    if text == "":
        raise ValueError("Wert fehlt")
    kind = item["kind"]
    if kind == "time":
        return _time_raw(text)
    if kind == "switch":
        for option in item.get("options") or []:
            if text == str(option.get("value")) or text.lower() == str(option.get("label") or "").lower():
                return int(option["value"]) & 0xFFFF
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
    if item["kind"] == "time":
        hour, minute = divmod(word, 100)
        if hour > 23 or minute > 59:
            return f"{word:04d}"
        return f"{hour:02d}:{minute:02d}"
    if item["kind"] == "switch":
        return str(word) if word else "0"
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


def _filled(fields: Any) -> List[Dict[str, Any]]:
    """Nur gesetzte Werte. fields is None nimmt den gespeicherten Stand."""
    source = _load_values() if fields is None else _parse_submission(fields)
    known = catalog_by_register()
    rows: List[Dict[str, Any]] = []
    for register, value in sorted(source.items()):
        if value == "" or register not in known:
            continue
        rows.append({"register": register, "value": value, "name": known[register]["name"]})
    return rows


def _answer_values(fields: Any) -> Dict[str, str]:
    source = _load_values() if fields is None else _parse_submission(fields)
    return _public_values({register: value for register, value in source.items() if value != ""})


def read_fields(fields: Any = None) -> Dict[str, Any]:
    """Jedes Katalog-Register lesen. fields wird nicht ausgewertet."""
    del fields
    from bms_seite import read_holding

    items = list(catalog())
    if not items:
        return {"ok": False, "message": "Keine Felder zum Lesen.", "values": {}}
    try:
        host, port, unit, serial = _connection()
    except OSError as exc:
        return {"ok": False, "message": str(exc), "values": _public_values(_load_values())}
    updated: Dict[int, str] = {}
    for item in items:
        try:
            raw = read_holding(host, port, unit, serial, item["register"])
        except OSError as exc:
            return {
                "ok": False,
                "message": f"{item['name']}: {exc}",
                "values": _public_values(_load_values()),
            }
        updated[item["register"]] = from_raw(item, raw)
    _store(updated)
    return {"ok": True, "message": "Vom Wechselrichter gelesen.", "values": _public_values(updated)}


def write_fields(fields: Any = None) -> Dict[str, Any]:
    if steuerung_blocks():
        return {
            "ok": False,
            "blocked": True,
            "message": WRITE_BLOCKED_MESSAGE,
            "values": _answer_values(fields),
        }
    rows = _filled(fields)
    if not rows:
        return {"ok": False, "message": "Keine Felder zum Schreiben.", "values": _answer_values(fields)}
    known = catalog_by_register()
    try:
        host, port, unit, serial = _connection()
    except OSError as exc:
        return {"ok": False, "message": str(exc), "values": _answer_values(fields)}
    for row in rows:
        item = known[row["register"]]
        try:
            raw = to_raw(item, row["value"])
            _send_register(host, port, unit, serial, row["register"], raw)
        except (OSError, ValueError) as exc:
            return {"ok": False, "message": f"{row['name']}: {exc}", "values": _answer_values(fields)}
    _store({row["register"]: row["value"] for row in rows})
    return {"ok": True, "message": SUCCESS_MESSAGE, "values": _answer_values(fields)}
