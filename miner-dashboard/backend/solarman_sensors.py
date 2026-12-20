# -*- coding: utf-8 -*-
"""Ausgabewerte des Deye-Profils. Dieselben Namen und Register wie die Solarman-Sensoren."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import math
import time

import yaml

PROFILE_CANDIDATES = (
    Path("/home/piminer/homeassistant/config/custom_components/solarman/inverter_definitions/deye_sg04lp3.yaml"),
    Path(__file__).resolve().parents[2] / "homeassistant/config/custom_components/solarman/inverter_definitions/deye_sg04lp3.yaml",
)

# Dieselben Blöcke wie im Profil, ohne den Einstellbereich ab 0x0003 in einem Rutsch.
# Die kurzen Blöcke am Anfang sind nur Seriennummer und Versionsnummern.
SENSOR_SPANS: Tuple[Tuple[int, int], ...] = (
    (0x0003, 5),
    (0x000D, 1),
    (0x0011, 1),
    (0x0085, 1),
    (0x0202, 0x022E - 0x0202 + 1),
    (0x024A, 0x024F - 0x024A + 1),
    (0x0256, 0x027C - 0x0256 + 1),
    # UPS-Last 0x0280–0x0283, danach Load 0x0284–0x028D (wie Deye-P3).
    (0x0280, 0x028D - 0x0280 + 1),
    # High-Words für 32-Bit-Last (Load Power / Load UPS Power).
    (0x0290, 0x0293 - 0x0290 + 1),
    (0x0295, 0x029F - 0x0295 + 1),
    (0x02A0, 0x02A7 - 0x02A0 + 1),
    (0x02B8, 0x02BB - 0x02B8 + 1),
)

# Anschluss Generator / Smart Load / Mikroinverter, Register wie im Deye-P3-Profil.
IO_MODE_REGISTER = 0x0085
_PORT_PREFIX = {0: "Generator", 1: "SmartLoad", 2: "Microinverter"}
_PORT_GROUP = "Generator/SmartLoad/Microinverter"
_PORT_SENSORS: Tuple[Tuple[str, str, float, bool, Tuple[int, ...]], ...] = (
    ("L1 Voltage", "V", 0.1, False, (0x0295,)),
    ("L2 Voltage", "V", 0.1, False, (0x0296,)),
    ("L3 Voltage", "V", 0.1, False, (0x0297,)),
    ("L1 Power", "W", 1.0, True, (0x0298, 0x029C)),
    ("L2 Power", "W", 1.0, True, (0x0299, 0x029D)),
    ("L3 Power", "W", 1.0, True, (0x029A, 0x029E)),
    ("Power", "W", 1.0, True, (0x029B, 0x029F)),
)

# UPS-Bauer / Loadbauer: dieselben Register wie in deye_p3.yaml (nicht Upload-Gruppe,
# sonst filtert die Stromfluss-Sensorliste sie heraus). Load L1–L3 kommen schon
# aus dem Profil; hier nur die Summen, die bisher nur über Home Assistant kamen.
_LOAD_SENSORS: Tuple[Tuple[str, str, str, bool, Tuple[int, ...]], ...] = (
    ("Load UPS L1 Power", "UPS", "W", True, (0x0280, 0x02B8)),
    ("Load UPS L2 Power", "UPS", "W", True, (0x0281, 0x02B9)),
    ("Load UPS L3 Power", "UPS", "W", True, (0x0282, 0x02BA)),
    ("Load UPS Power", "UPS", "W", True, (0x0283, 0x02BB)),
    ("Load Power", "Load", "W", True, (0x028D, 0x0293)),
)

SOURCE = "Solarman direkt"
SENSOR_HOLD_SEC = 60.0
_HOLD: Dict[str, Tuple[float, Any]] = {}

# Im Stromfluss-Dialog oben halten — sonst liegen die Gesamtlasten am Listenende
# hinter Dutzenden Profilsensoren und wirken „fehlend“.
_FLOW_PICKER_PRIORITY: Tuple[str, ...] = (
    "Load UPS Power",
    "Load Power",
    "Total Load Power",
    "Load UPS L1 Power",
    "Load UPS L2 Power",
    "Load UPS L3 Power",
)
# Upload-Gruppe wird sonst komplett versteckt; diese Last-Gesamtwerte bleiben sichtbar.
_FLOW_PICKER_KEEP_UPLOAD: Tuple[str, ...] = (
    "Total Load Power",
    "Load Power",
    "Load UPS Power",
)


def flow_picker_sensor_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Sensorliste für den Zuordnungs-Dialog (ohne Update-/Upload-Ballast).

    Load UPS Power und Load Power bleiben erhalten und stehen vorn, damit sie
    in der Dropdown-Liste nicht hinter Phasen und Versionsnummern verschwinden.
    """
    list_rows = [row for row in (rows or []) if isinstance(row, dict)]
    counts: Dict[str, int] = {}
    for row in list_rows:
        name = str(row.get("name") or "").strip()
        if name:
            counts[name] = counts.get(name, 0) + 1

    keep_upload = {name.casefold() for name in _FLOW_PICKER_KEEP_UPLOAD}
    mapped: List[Dict[str, Any]] = []
    for row in list_rows:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        group = str(row.get("group") or "").strip()
        group_fold = group.casefold()
        name_fold = name.casefold()
        if "update" in name_fold:
            continue
        if group_fold == "upload" and name_fold not in keep_upload:
            continue
        value = row.get("value")
        missing = value in (None, "")
        source = str(row.get("source") or SOURCE)
        entity_id = name
        if counts.get(name, 0) > 1 and group:
            entity_id = f"{group} · {name}"
        mapped.append(
            {
                "entity_id": entity_id,
                "name": name,
                "group": group,
                "device": source,
                "state": "–" if missing else str(value),
                "unit": str(row.get("unit") or ""),
                "source": source,
                "available": True,
                "direct": True,
            }
        )

    priority = {name: idx for idx, name in enumerate(_FLOW_PICKER_PRIORITY)}
    mapped.sort(key=lambda item: (priority.get(str(item.get("name") or ""), 10_000), str(item.get("name") or "")))
    return mapped


def profile_path() -> Optional[Path]:
    for path in PROFILE_CANDIDATES:
        if path.is_file():
            return path
    return None


@lru_cache(maxsize=1)
def sensor_catalog() -> Tuple[Dict[str, Any], ...]:
    path = profile_path()
    if path is None:
        return ()
    profile = yaml.safe_load(path.read_text(encoding="utf-8"))
    catalog: List[Dict[str, Any]] = []
    for group in profile.get("parameters") or []:
        group_name = str(group.get("group") or "")
        for item in group.get("items") or []:
            if not isinstance(item, dict) or "registers" not in item:
                continue
            registers = tuple(int(reg) for reg in item["registers"])
            catalog.append(
                {
                    "name": str(item.get("name") or ""),
                    "group": group_name,
                    "unit": str(item.get("uom") or ""),
                    "rule": int(item.get("rule") or 0),
                    "scale": float(item.get("scale") or 1),
                    "registers": registers,
                    "validation": item.get("validation") if isinstance(item.get("validation"), dict) else {},
                }
            )
    return tuple(catalog)


def _join(words: Dict[int, int], registers: Tuple[int, ...], signed: bool) -> Optional[int]:
    value = 0
    shift = 0
    for register in registers:
        raw = words.get(register)
        if raw is None:
            return None
        value += (int(raw) & 0xFFFF) << shift
        shift += 16
    if not signed:
        return value
    bits = 16 * len(registers)
    if value >= (1 << (bits - 1)):
        value -= 1 << bits
    return value


def _ascii(words: Dict[int, int], registers: Tuple[int, ...]) -> Optional[str]:
    text = ""
    for register in registers:
        raw = words.get(register)
        if raw is None:
            return None
        word = int(raw) & 0xFFFF
        text += chr((word >> 8) & 0xFF) + chr(word & 0xFF)
    return text.strip("\x00 ").strip()


def _number(value: float) -> float | int:
    rounded = round(float(value), 3)
    if rounded == int(rounded):
        return int(rounded)
    return rounded


def _within(value: float, validation: Dict[str, Any]) -> bool:
    low = validation.get("min")
    high = validation.get("max")
    if low is not None and value < float(low):
        return False
    if high is not None and value > float(high):
        return False
    return True


def port_prefix(words: Dict[int, int]) -> str:
    """Name des Zusatzanschlusses aus Register 0x0085. Sonst Generator."""
    raw = words.get(IO_MODE_REGISTER)
    if raw is None:
        return _PORT_PREFIX[0]
    return _PORT_PREFIX.get(int(raw) & 0xFFFF, _PORT_PREFIX[0])


def _port_rows(words: Dict[int, int]) -> List[Dict[str, Any]]:
    prefix = port_prefix(words)
    rows: List[Dict[str, Any]] = []
    for suffix, unit, scale, signed, registers in _PORT_SENSORS:
        raw = _join(words, registers, signed=signed)
        value = None if raw is None else _number(raw * scale)
        rows.append(
            {
                "name": f"{prefix} {suffix}",
                "group": _PORT_GROUP,
                "value": value,
                "unit": unit,
                "source": SOURCE,
            }
        )
    return rows


def _load_rows(words: Dict[int, int]) -> List[Dict[str, Any]]:
    """UPS-Last und Loadbauer (Load Power) wie im Deye-P3-Profil."""
    rows: List[Dict[str, Any]] = []
    for name, group, unit, signed, registers in _LOAD_SENSORS:
        # High-Word optional: fehlt es, reicht das Low-Word (wie Total Load Power).
        raw = _join(words, registers, signed=signed)
        if raw is None and len(registers) > 1:
            raw = _join(words, registers[:1], signed=signed)
        value = None if raw is None else _number(float(raw))
        rows.append(
            {
                "name": name,
                "group": group,
                "value": value,
                "unit": unit,
                "source": SOURCE,
            }
        )
    return rows


def clear_sensor_hold() -> None:
    _HOLD.clear()


def finite_number(value: Any) -> Optional[float]:
    """Endliche Zahl oder None. NaN, Inf, NA und leere Texte sind keine Messung."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or text.upper() in {"NA", "N/A", "NAN", "NONE", "NULL"}:
            return None
        try:
            value = float(text.replace(",", "."))
        except ValueError:
            return None
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            return None
        return number
    return None


def _is_reading(value: Any) -> bool:
    if finite_number(value) is not None:
        return True
    if not isinstance(value, str):
        return False
    text = value.strip()
    return bool(text) and text.upper() not in {"NA", "N/A", "NAN", "NONE", "NULL"}


def hold_sensor_rows(
    rows: List[Dict[str, Any]],
    now: Optional[float] = None,
    fresh: bool = False,
) -> List[Dict[str, Any]]:
    """Letzten Messwert eine Minute halten. Danach steht NA.

    Gilt für jeden Sensor gleich: Netz, PV, Mikroinverter und die übrigen.
    Ein Wert, der noch nie ankam, bleibt leer.
    Solange die Direktprobe frisch ist und die letzte Lesung eine Zahl war,
    bleibt auch eine kleine Wattzahl eine Zahl und wird nicht zu NA.
    """
    clock = time.time() if now is None else float(now)
    kept: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        name = str(item.get("name") or "")
        value = item.get("value")
        number = finite_number(value)
        if name and number is not None:
            _HOLD[name] = (clock, number)
            item["value"] = number
            kept.append(item)
            continue
        if name and _is_reading(value) and number is None and not isinstance(value, (int, float)):
            _HOLD[name] = (clock, value)
            kept.append(item)
            continue
        saved = _HOLD.get(name) if name else None
        saved_number = finite_number(saved[1]) if saved is not None else None
        if saved is not None and saved_number is not None and fresh:
            item["value"] = saved_number
        elif saved is not None and clock - saved[0] <= SENSOR_HOLD_SEC:
            item["value"] = saved_number if saved_number is not None else saved[1]
        elif saved is not None:
            item["value"] = "NA"
        elif value is not None and number is None and isinstance(value, (int, float)):
            item["value"] = None
        kept.append(item)
    return kept


def readings_expired(sampled_at: Any, now: Optional[float] = None, limit: float = SENSOR_HOLD_SEC) -> bool:
    if sampled_at is None:
        return False
    clock = time.time() if now is None else float(now)
    try:
        return clock - float(sampled_at) > float(limit)
    except (TypeError, ValueError):
        return False


def decode_sensors(words: Dict[int, int]) -> List[Dict[str, Any]]:
    """Jeden Profilsensor mit Zahl, Einheit und Quelle. Fehlende Register bleiben leer."""
    rows: List[Dict[str, Any]] = []
    for item in sensor_catalog():
        registers = item["registers"]
        rule = item["rule"]
        value: Any = None
        if rule in (1, 3):
            raw = _join(words, registers, signed=False)
            value = None if raw is None else _number(raw * item["scale"])
        elif rule in (2, 4):
            raw = _join(words, registers, signed=True)
            value = None if raw is None else _number(raw * item["scale"])
        elif rule == 5:
            value = _ascii(words, registers)
        elif rule == 6:
            parts = []
            missing = False
            for register in registers:
                raw = words.get(register)
                if raw is None:
                    missing = True
                    break
                parts.append(hex(int(raw) & 0xFFFF))
            value = None if missing else " ".join(parts)
        if isinstance(value, (int, float)) and not _within(float(value), item["validation"]):
            value = None
        rows.append(
            {
                "name": item["name"],
                "group": item["group"],
                "value": value,
                "unit": item["unit"],
                "source": SOURCE,
            }
        )
    rows.extend(_port_rows(words))
    rows.extend(_load_rows(words))
    return rows
