# -*- coding: utf-8 -*-
"""Sonderbetrieb: Wechselrichter-Parameter wie DEWEZ Cloud (SG04LP3).

Getrennt vom Elektriker-/BMS-Normalbetrieb. Schreiben nur, wenn unter Steuerung
die drei Nutzen-Schalter aus sind. Nutzt von bms_seite nur Verbindungs-I/O.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import yaml

BACKEND_DIR = Path(__file__).resolve().parent
STORE_FILE = BACKEND_DIR / "sonderbetrieb.json"
EXTRA_FILE = BACKEND_DIR / "sonderbetrieb_extra.yaml"
WRITE_BLOCKED_MESSAGE = (
    "Bitte schalten Sie zuerst unter Steuerung alles aus: "
    "Behinderung der Netzspitzen, Energiegemeinschaft und Bärsentarif."
)
SUCCESS_MESSAGE = "Erfolgreich reingeschrieben"

_PROFILE_CANDIDATES = (
    Path("/home/piminer/homeassistant/config/custom_components/solarman/inverter_definitions/deye_p3.yaml"),
    BACKEND_DIR.parents[2] / "homeassistant/config/custom_components/solarman/inverter_definitions/deye_p3.yaml",
    Path("/home/piminer/minersteuerung/homeassistant/config/custom_components/solarman/inverter_definitions/deye_p3.yaml"),
)
_WRITABLE = {"number", "switch", "select", "time"}
_SKIP_NAMES = {
    "self-check time",
    "device modbus address",
}
_SIDEBAR_ORDER = (
    "Battery Setting",
    "System Work Mode-1",
    "System Work Mode-2",
    "Grid Code Selection",
    "Grid Setting-Connect",
    "Grid Setting-IP Protection",
    "Grid Setting-F(W)",
    "Grid Setting-V(W)V(Q)",
    "Grid Setting-P(Q)P(F)",
    "H/LVRT",
    "SmartLoad-Einrichtung",
    "Basic Setting",
    "Advanced Function-1",
    "Advanced Function-2",
    "EV_Charge_Mode",
    "Fan Function",
)
_SWITCH_ON = {"1", "an", "ein", "on", "true", "yes", "ja"}

# LP3-Register → DEWEZ-Gruppe, Anzeigename, Sichtbarkeit
# visibility: always | percent_mode | voltage_mode | lead_stages | smartload_mode
_REG_META: Dict[int, Dict[str, str]] = {
    0x0062: {"group": "Battery Setting", "label": "Akku-Typ", "visibility": "always"},
    0x0063: {"group": "Battery Setting", "label": "Equalization", "visibility": "lead_stages"},
    0x0064: {"group": "Battery Setting", "label": "Absorption", "visibility": "lead_stages"},
    0x0065: {"group": "Battery Setting", "label": "Float", "visibility": "lead_stages"},
    0x0066: {"group": "Battery Setting", "label": "Akku-Kapazität", "visibility": "always"},
    0x0067: {"group": "Battery Setting", "label": "Empty V", "visibility": "lead_stages"},
    0x0068: {"group": "System Work Mode-1", "label": "Exportleistung Null", "visibility": "always"},
    0x0069: {"group": "Battery Setting", "label": "Equalization Cycle", "visibility": "lead_stages"},
    0x006A: {"group": "Battery Setting", "label": "Equalization Time", "visibility": "lead_stages"},
    0x006B: {"group": "Battery Setting", "label": "Temp. Compensation", "visibility": "lead_stages"},
    0x006C: {"group": "Battery Setting", "label": "Max A Laden", "visibility": "always"},
    0x006D: {"group": "Battery Setting", "label": "Max A Entladen", "visibility": "always"},
    0x006F: {"group": "Battery Setting", "label": "Akku-Betrieb (V/% / keine)", "visibility": "always"},
    0x0071: {"group": "Battery Setting", "label": "Akku-Widerstand", "visibility": "always"},
    0x0072: {"group": "Battery Setting", "label": "Effizienz des Akku-Ladens", "visibility": "always"},
    0x0073: {"group": "Battery Setting", "label": "Akku-Abschaltung %", "visibility": "percent_mode"},
    0x0074: {"group": "Battery Setting", "label": "Akku-Neustart %", "visibility": "percent_mode"},
    0x0075: {"group": "Battery Setting", "label": "Akku Niedrig %", "visibility": "percent_mode"},
    0x0076: {"group": "Battery Setting", "label": "Akku-Abschaltung V", "visibility": "voltage_mode"},
    0x0077: {"group": "Battery Setting", "label": "Akku-Neustart V", "visibility": "voltage_mode"},
    0x0078: {"group": "Battery Setting", "label": "Akku Niedrig V", "visibility": "voltage_mode"},
    0x0079: {"group": "Battery Setting", "label": "Gen Max. Laufzeit", "visibility": "always"},
    0x007A: {"group": "Battery Setting", "label": "Gen-Ausfallzeit", "visibility": "always"},
    0x007B: {"group": "Battery Setting", "label": "Gen-Start V", "visibility": "voltage_mode"},
    0x007C: {"group": "Battery Setting", "label": "Gen-Start %", "visibility": "percent_mode"},
    0x007D: {"group": "Battery Setting", "label": "Gen-Ladestrom", "visibility": "always"},
    0x007E: {"group": "Battery Setting", "label": "Netz-Start V", "visibility": "voltage_mode"},
    0x007F: {"group": "Battery Setting", "label": "Netz-Start %", "visibility": "percent_mode"},
    0x0080: {"group": "Battery Setting", "label": "Netzladestrom", "visibility": "always"},
    0x0081: {"group": "Battery Setting", "label": "Aktivieren Sie Akku", "visibility": "always"},
    0x0082: {"group": "Battery Setting", "label": "Netzladung", "visibility": "always"},
    0x0084: {"group": "Battery Setting", "label": "Gen Force", "visibility": "always"},
    0x0085: {"group": "SmartLoad-Einrichtung", "label": "SmartLoad-Einrichtung", "visibility": "always"},
    0x0086: {"group": "SmartLoad-Einrichtung", "label": "SmartLoad Off V", "visibility": "smartload_voltage"},
    0x0087: {"group": "SmartLoad-Einrichtung", "label": "SmartLoad Off %", "visibility": "smartload_percent"},
    0x0088: {"group": "SmartLoad-Einrichtung", "label": "SmartLoad On V", "visibility": "smartload_voltage"},
    0x0089: {"group": "SmartLoad-Einrichtung", "label": "SmartLoad On %", "visibility": "smartload_percent"},
    0x008A: {"group": "Grid Code Selection", "label": "Grid Level", "visibility": "always"},
    0x008B: {"group": "SmartLoad-Einrichtung", "label": "Generator Min PV Power", "visibility": "always"},
    0x008C: {"group": "Battery Setting", "label": "Netz-/Gen-Signal", "visibility": "always"},
    0x008D: {"group": "System Work Mode-1", "label": "Energie-Muster", "visibility": "always"},
    0x008E: {"group": "System Work Mode-1", "label": "System Arbeits-Modus", "visibility": "always"},
    0x008F: {"group": "System Work Mode-1", "label": "Max. Verkaufsleistung", "visibility": "always"},
    0x0091: {"group": "System Work Mode-1", "label": "Solarverkauf", "visibility": "always"},
    0x0092: {"group": "System Work Mode-2", "label": "Zeit der Verwendung", "visibility": "always"},
    0x0094: {"group": "System Work Mode-2", "label": "Time 1 Start", "visibility": "always"},
    0x0095: {"group": "System Work Mode-2", "label": "Time 2 Start", "visibility": "always"},
    0x0096: {"group": "System Work Mode-2", "label": "Time 3 Start", "visibility": "always"},
    0x0097: {"group": "System Work Mode-2", "label": "Time 4 Start", "visibility": "always"},
    0x0098: {"group": "System Work Mode-2", "label": "Time 5 Start", "visibility": "always"},
    0x0099: {"group": "System Work Mode-2", "label": "Time 6 Start", "visibility": "always"},
    0x009A: {"group": "System Work Mode-2", "label": "Time 1 Power", "visibility": "always"},
    0x009B: {"group": "System Work Mode-2", "label": "Time 2 Power", "visibility": "always"},
    0x009C: {"group": "System Work Mode-2", "label": "Time 3 Power", "visibility": "always"},
    0x009D: {"group": "System Work Mode-2", "label": "Time 4 Power", "visibility": "always"},
    0x009E: {"group": "System Work Mode-2", "label": "Time 5 Power", "visibility": "always"},
    0x009F: {"group": "System Work Mode-2", "label": "Time 6 Power", "visibility": "always"},
    0x00A0: {"group": "System Work Mode-2", "label": "Time 1 Batt V", "visibility": "voltage_mode"},
    0x00A1: {"group": "System Work Mode-2", "label": "Time 2 Batt V", "visibility": "voltage_mode"},
    0x00A2: {"group": "System Work Mode-2", "label": "Time 3 Batt V", "visibility": "voltage_mode"},
    0x00A3: {"group": "System Work Mode-2", "label": "Time 4 Batt V", "visibility": "voltage_mode"},
    0x00A4: {"group": "System Work Mode-2", "label": "Time 5 Batt V", "visibility": "voltage_mode"},
    0x00A5: {"group": "System Work Mode-2", "label": "Time 6 Batt V", "visibility": "voltage_mode"},
    0x00A6: {"group": "System Work Mode-2", "label": "Time 1 Batt %", "visibility": "percent_mode"},
    0x00A7: {"group": "System Work Mode-2", "label": "Time 2 Batt %", "visibility": "percent_mode"},
    0x00A8: {"group": "System Work Mode-2", "label": "Time 3 Batt %", "visibility": "percent_mode"},
    0x00A9: {"group": "System Work Mode-2", "label": "Time 4 Batt %", "visibility": "percent_mode"},
    0x00AA: {"group": "System Work Mode-2", "label": "Time 5 Batt %", "visibility": "percent_mode"},
    0x00AB: {"group": "System Work Mode-2", "label": "Time 6 Batt %", "visibility": "percent_mode"},
    0x00AC: {"group": "System Work Mode-2", "label": "Time 1 Laden", "visibility": "always"},
    0x00AD: {"group": "System Work Mode-2", "label": "Time 2 Laden", "visibility": "always"},
    0x00AE: {"group": "System Work Mode-2", "label": "Time 3 Laden", "visibility": "always"},
    0x00AF: {"group": "System Work Mode-2", "label": "Time 4 Laden", "visibility": "always"},
    0x00B0: {"group": "System Work Mode-2", "label": "Time 5 Laden", "visibility": "always"},
    0x00B1: {"group": "System Work Mode-2", "label": "Time 6 Laden", "visibility": "always"},
    0x00B2: {"group": "Advanced Function-1", "label": "Special Function Bits (0xB2)", "visibility": "always"},
    0x00B3: {"group": "System Work Mode-1", "label": "Off Grid", "visibility": "always"},
    0x00B4: {"group": "Grid Setting-Connect", "label": "Grid Reconnection time", "visibility": "always"},
    0x00B5: {"group": "Advanced Function-1", "label": "ARC-Einrichtung", "visibility": "always"},
    0x00B6: {"group": "Grid Code Selection", "label": "Grid Mode", "visibility": "always"},
    0x00B7: {"group": "Grid Code Selection", "label": "Grid Frequency", "visibility": "always"},
    0x00B8: {"group": "Grid Code Selection", "label": "Phase Type", "visibility": "always"},
    0x00B9: {"group": "Grid Setting-Connect", "label": "Grid V High (Reconnect)", "visibility": "always"},
    0x00BA: {"group": "Grid Setting-Connect", "label": "Grid V Low (Reconnect)", "visibility": "always"},
    0x00BB: {"group": "Grid Setting-Connect", "label": "Grid Hz High (Reconnect)", "visibility": "always"},
    0x00BC: {"group": "Grid Setting-Connect", "label": "Grid Hz Low (Reconnect)", "visibility": "always"},
    0x00BD: {"group": "SmartLoad-Einrichtung", "label": "GEN an das Netz verbinden", "visibility": "always"},
    0x00BE: {"group": "Advanced Function-1", "label": "Generator Spitzenleistung", "visibility": "always"},
    0x00BF: {"group": "Advanced Function-1", "label": "Netz-Spitzenleistung", "visibility": "always"},
    0x00D1: {"group": "Advanced Function-1", "label": "Backup Verzögerung", "visibility": "always"},
    0x00DF: {"group": "Battery Setting", "label": "Lithium-Modus", "visibility": "always"},
    0x00E4: {"group": "Basic Setting", "label": "Basic Setting Bits", "visibility": "always"},
    0x00E7: {"group": "System Work Mode-1", "label": "Grid Max Export", "visibility": "always"},
    0x00E9: {"group": "System Work Mode-1", "label": "Grid Max Import", "visibility": "always"},
    0x00EA: {"group": "SmartLoad-Einrichtung", "label": "AC couple Setup", "visibility": "always"},
    0x00ED: {"group": "Advanced Function-1", "label": "Asymmetrische Phasenspeisung", "visibility": "always"},
    0x0051: {"group": "Basic Setting", "label": "Werkseinstellung", "visibility": "always"},
    0x001B: {"group": "Fan Function", "label": "Fan Configuration", "visibility": "always"},
    0x0103: {"group": "EV_Charge_Mode", "label": "EV Charge Mode", "visibility": "always"},
    0x0104: {"group": "EV_Charge_Mode", "label": "Max charge power", "visibility": "always"},
    0x0150: {"group": "Advanced Function-2", "label": "Parallel", "visibility": "always"},
    0x0151: {"group": "Advanced Function-2", "label": "Geräte-Modus / Parallel-2", "visibility": "always"},
    0x0154: {"group": "System Work Mode-1", "label": "Max solar power", "visibility": "always"},
    0x0155: {"group": "Advanced Function-2", "label": "MPPT Scan", "visibility": "always"},
    0x0158: {"group": "Advanced Function-2", "label": "Messuhr / CT", "visibility": "always"},
    0x015B: {"group": "Advanced Function-2", "label": "Stromwandler-Verhältnis", "visibility": "always"},
    0x015C: {"group": "Advanced Function-2", "label": "Meter CT ratio", "visibility": "always"},
    0x017C: {"group": "H/LVRT", "label": "LHVRT Enable", "visibility": "always"},
    0x017D: {"group": "H/LVRT", "label": "HV2", "visibility": "always"},
    0x017E: {"group": "H/LVRT", "label": "HV1", "visibility": "always"},
    0x017F: {"group": "H/LVRT", "label": "LV1", "visibility": "always"},
    0x0180: {"group": "H/LVRT", "label": "LV2", "visibility": "always"},
    0x0181: {"group": "H/LVRT", "label": "LV3", "visibility": "always"},
    0x0182: {"group": "H/LVRT", "label": "HV2-T", "visibility": "always"},
    0x0183: {"group": "H/LVRT", "label": "HV1-T", "visibility": "always"},
    0x0184: {"group": "H/LVRT", "label": "LV1-T", "visibility": "always"},
    0x0185: {"group": "H/LVRT", "label": "LV2-T", "visibility": "always"},
    0x0186: {"group": "H/LVRT", "label": "LV3-T", "visibility": "always"},
    0x0190: {"group": "Grid Setting-V(W)V(Q)", "label": "V(Q) Enable", "visibility": "always"},
    0x0199: {"group": "Grid Setting-F(W)", "label": "F(W) Enable", "visibility": "always"},
    0x019F: {"group": "Grid Setting-Connect", "label": "Normal Ramp rate", "visibility": "always"},
    0x01A0: {"group": "Grid Setting-Connect", "label": "Reconnect Ramp rate", "visibility": "always"},
    0x026D: {"group": "Grid Setting-Connect", "label": "PF", "visibility": "always"},
}

_PROGRAM_CHARGE_OPTIONS = [
    {"value": "0", "label": "Disabled"},
    {"value": "1", "label": "Grid"},
    {"value": "2", "label": "Generator"},
    {"value": "3", "label": "Both"},
    {"value": "32", "label": "Sell"},
    {"value": "33", "label": "Grid + Sell"},
    {"value": "34", "label": "Generator + Sell"},
    {"value": "35", "label": "Both + Sell"},
]

_AC_COUPLE_OPTIONS = [
    {"value": "0", "label": "Disable"},
    {"value": "1", "label": "AC Couple on Grid Side"},
    {"value": "2", "label": "AC Couple on Load Side"},
]

_IO_MODE_OPTIONS = [
    {"value": "0", "label": "Generator Input"},
    {"value": "1", "label": "Smart Load Output"},
    {"value": "2", "label": "Mikroinverter Input"},
]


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
        if not isinstance(row, dict):
            continue
        if "key" in row:
            key = row.get("key")
            if isinstance(key, (list, tuple)):
                key = key[0] if key else None
            try:
                number = int(key)
            except (TypeError, ValueError):
                continue
            options.append({"value": str(number & 0xFFFF), "label": str(row.get("value") or number)})
        elif "bit" in row:
            try:
                bit = int(row.get("bit"))
            except (TypeError, ValueError):
                continue
            options.append({"value": str(1 << bit), "label": str(row.get("value") or bit)})
    return options


def _optional_number(raw: Any) -> Optional[float]:
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _bounds(item: Dict[str, Any], kind: str, scale: float) -> tuple:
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


def _sidebar_for(register: int, source: str, name: str) -> Optional[str]:
    meta = _REG_META.get(register)
    if meta:
        return meta["group"]
    if source.strip().lower() == "control":
        return None
    text = name.strip().lower()
    if text in _SKIP_NAMES:
        return None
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
    if name.strip().lower() in _SKIP_NAMES:
        return None
    sidebar = _sidebar_for(register, group, name)
    if sidebar is None:
        return None
    meta = _REG_META.get(register) or {}
    label = meta.get("label") or name
    visibility = meta.get("visibility") or "always"
    options = _lookup_options(item) if kind == "select" else []
    if kind == "switch":
        value_map = item.get("value") if isinstance(item.get("value"), dict) else {}
        try:
            on_value = int(value_map.get("on", value_map.get(True, 1))) & 0xFFFF
            off_value = int(value_map.get("off", value_map.get(False, 0))) & 0xFFFF
        except (TypeError, ValueError):
            on_value, off_value = 1, 0
        options = [
            {"value": str(off_value), "label": "Disable"},
            {"value": str(on_value), "label": "Enable"},
        ]
    if register in range(0x00AC, 0x00B2):
        kind = "select"
        options = list(_PROGRAM_CHARGE_OPTIONS)
    if register == 0x00EA and options:
        options = list(_AC_COUPLE_OPTIONS)
    if register == 0x0085:
        options = list(_IO_MODE_OPTIONS)
    scale = _scale(item.get("scale", 1))
    minimum, maximum, step = _bounds(item, kind, scale)
    return {
        "id": f"{register:04X}",
        "name": label,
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
        "visibility": visibility,
    }


def _iter_profile_items(path: Path) -> List[tuple]:
    profile = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out: List[tuple] = []
    for group in profile.get("parameters") or []:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("group") or "")
        for item in group.get("items") or []:
            if isinstance(item, dict):
                out.append((group_name, item))
    return out


@lru_cache(maxsize=1)
def catalog() -> tuple:
    path = profile_path()
    rows: List[Dict[str, Any]] = []
    seen: Set[int] = set()
    sources: List[Path] = []
    if path is not None:
        sources.append(path)
    if EXTRA_FILE.is_file():
        sources.append(EXTRA_FILE)
    for source in sources:
        for group_name, item in _iter_profile_items(source):
            row = _catalog_row(group_name, item)
            if row is None or row["register"] in seen:
                continue
            # Nur Register mit bekannter DEWEZ-Zuordnung oder Extra-Meta
            if row["register"] not in _REG_META and source == path:
                continue
            seen.add(row["register"])
            rows.append(row)
    # Leere Außenpunkte ohne Felder trotzdem als Hinweiszeile? UI baut Nav aus catalog groups + _SIDEBAR_ORDER
    order = {name: index for index, name in enumerate(_SIDEBAR_ORDER)}
    rows.sort(key=lambda row: (order.get(row["group"], len(order)), row["register"]))
    return tuple(rows)


def catalog_by_register() -> Dict[int, Dict[str, Any]]:
    return {int(item["register"]): item for item in catalog()}


def sidebar_groups() -> List[str]:
    return list(_SIDEBAR_ORDER)


def _value_int(values: Dict[int, str], register: int, default: int = 0) -> int:
    text = str(values.get(register) or "").strip()
    if text == "":
        return default
    try:
        return int(round(float(text.replace(",", "."))))
    except (TypeError, ValueError):
        return default


def visible_for(item: Dict[str, Any], values: Dict[int, str]) -> bool:
    """Lithium/% vs Volt und SmartLoad-abhängige Felder."""
    rule = str(item.get("visibility") or "always")
    if rule == "always":
        return True
    control = _value_int(values, 0x0062, 1)  # Default Lithium-Ansicht
    operation = _value_int(values, 0x006F, 1)  # Default Capacity/%
    lithium = control == 1
    percent = operation == 1 or lithium
    voltage = operation == 0 and not lithium
    io_mode = _value_int(values, 0x0085, 0)
    smartload = io_mode == 1
    if rule == "percent_mode":
        return percent
    if rule == "voltage_mode":
        return voltage
    if rule == "lead_stages":
        return voltage and not lithium
    if rule == "smartload_percent":
        return smartload and percent
    if rule == "smartload_voltage":
        return smartload and voltage
    return True


def steuerung_blocks() -> bool:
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
    values = _load_values()
    items = []
    for item in catalog():
        row = dict(item)
        row["visible"] = visible_for(item, values)
        items.append(row)
    return {
        "ok": True,
        "catalog": items,
        "groups": sidebar_groups(),
        "values": _public_values(values),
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
    from bms_seite import write_register, write_solarman_multiple

    if int(port) == 8899 or serial:
        if not serial:
            raise OSError("Solarman-Seriennummer fehlt")
        write_solarman_multiple(host, port, unit, serial, address, raw)
        return
    write_register(host, port, unit, address, raw, serial)


def _filled(fields: Any) -> List[Dict[str, Any]]:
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


def _blank_register(raw: Any) -> bool:
    return str(raw if raw is not None else "").strip().lower() in (
        "",
        "none",
        "unavailable",
        "unknown",
        "n/a",
        "–",
    )


def electrician_targets(settings: Dict[str, Any]) -> Dict[str, int]:
    """Elektriker-Stand, der bei ausgeschaltetem Schreiben im Wechselrichter stehen muss."""
    from bms_seite import (
        _idle_grid_w,
        _install_grid_charge,
        _install_solar_sell,
        _install_value,
    )

    powers = settings.get("program_power") or []
    charges = settings.get("program_charging") or []
    try:
        power5 = int(powers[4])
    except (TypeError, ValueError, IndexError):
        power5 = 0
    try:
        charge5 = int(charges[4])
    except (TypeError, ValueError, IndexError):
        charge5 = 0
    return {
        "zero_export_w": int(_idle_grid_w(settings)),
        "solar_sell": int(_install_solar_sell(settings)),
        "max_export_w": int(_install_value(settings, "install_max_sell_w")),
        "max_charge_a": int(_install_value(settings, "install_max_charge_a")),
        "grid_charge": int(_install_grid_charge(settings)),
        "program5_power": power5,
        "program5_charge": charge5,
    }


def electrician_registers_differ(settings: Dict[str, Any], registers: Any) -> bool:
    """real_mode aus und kritische Elektrikerwerte weichen ab (inkl. Max-Laden, Netzladen)."""
    if not settings or settings.get("real_mode"):
        return False
    if not isinstance(registers, dict):
        return False
    needed = (
        "zero_export_w",
        "solar_sell",
        "max_export_w",
        "max_charge_a",
        "grid_charge",
        "program_power",
        "program_charging",
    )
    if any(_blank_register(registers.get(key)) for key in needed):
        return False
    targets = electrician_targets(settings)
    try:
        zero = int(round(float(str(registers["zero_export_w"]).replace(",", "."))))
        export = int(round(float(str(registers["max_export_w"]).replace(",", "."))))
        power = int(round(float(str(registers["program_power"]).replace(",", "."))))
        max_charge = int(round(float(str(registers["max_charge_a"]).replace(",", "."))))
    except (TypeError, ValueError):
        return False
    sell = str(registers["solar_sell"]).strip().lower()
    sell_on = sell in {"1", "on", "an", "ein"}
    grid = str(registers["grid_charge"]).strip().lower()
    grid_on = grid in {"1", "on", "an", "ein"}
    charge = str(registers["program_charging"]).strip().lower()
    charge_grid = charge == "grid" or charge.startswith("grid") or charge == "1"
    return (
        zero != targets["zero_export_w"]
        or sell_on != (targets["solar_sell"] == 1)
        or export != targets["max_export_w"]
        or max_charge != targets["max_charge_a"]
        or grid_on != (targets["grid_charge"] == 1)
        or power != targets["program5_power"]
        or charge_grid != bool(int(targets["program5_charge"]) & 1)
    )


def _restore_serial(settings: Dict[str, Any]) -> int:
    """Logger-Seriennummer für Lesen und Schreiben, ohne Home-Assistant-Pflicht."""
    from bms_seite import _serial_for_logger, _writer_serial

    host = str(settings.get("modbus_host") or "")
    hinted = _writer_serial(settings)
    serial = _serial_for_logger(host, hinted, settings, refresh=False)
    return int(serial or hinted or 0)


def _read_restore_word(settings: Dict[str, Any], serial: int, address: int) -> int:
    from bms_seite import read_holding

    return int(
        read_holding(
            str(settings.get("modbus_host") or ""),
            int(settings.get("modbus_port") or 8899),
            int(settings.get("modbus_unit") or 1),
            int(serial),
            int(address),
        )
    ) & 0xFFFF


def _restore_program_list(settings: Dict[str, Any], key: str, fallback: int) -> List[int]:
    raw = settings.get(key)
    if isinstance(raw, (list, tuple)) and len(raw) == 6:
        try:
            return [int(value) for value in raw]
        except (TypeError, ValueError):
            pass
    return [int(fallback)] * 6


def _restore_check_rows(settings: Dict[str, Any], item: Dict[str, Any]) -> List[tuple]:
    from bms_seite import (
        _idle_grid_w,
        _idle_peak_w,
        _idle_tou_power_w,
        _idle_work_mode,
        _install_grid_charge,
        _install_time_of_use,
        _max_discharge_a,
    )

    checks: List[tuple] = []
    register = item.get("register")
    if register is not None:
        checks.append((int(register), "Zero Export power", int(_idle_grid_w(settings))))
    peak_register = item.get("grid_peak_power_register")
    if peak_register is not None:
        checks.append((int(peak_register), "Grid Peak shaving", int(_idle_peak_w(settings))))
    charge_register = item.get("grid_charge_register")
    if charge_register is not None:
        checks.append((int(charge_register), "Battery Grid Charging", int(_install_grid_charge(settings))))
    if item.get("work_mode_register") is not None:
        checks.append((int(item["work_mode_register"]), "Work Mode", int(_idle_work_mode(settings))))
    if item.get("time_of_use_register") is not None:
        checks.append((int(item["time_of_use_register"]), "Time of Use", int(_install_time_of_use(settings))))
    if item.get("max_discharge_register") is not None:
        checks.append((int(item["max_discharge_register"]), "Battery Max Discharging Current", int(_max_discharge_a(settings))))
    powers = _restore_program_list(settings, "program_power", _idle_tou_power_w(settings))
    charges = _restore_program_list(settings, "program_charging", 1)
    for index in range(6):
        checks.append((0x009A + index, f"Program {index + 1} Power", powers[index]))
        checks.append((0x00AC + index, f"Program {index + 1} Charging", charges[index]))
    return checks


def _verify_electrician_restore(
    settings: Dict[str, Any],
    item: Dict[str, Any],
    serial: int,
) -> List[str]:
    """Liest Elektrikerwerte inkl. Programmleistung, TOU, Laden, Work Mode und Entladestrom."""
    from bms_seite import (
        GRID_PEAK_ENABLE_BIT,
        MICRO_EXPORT_CUTOFF_BIT,
        _flag_pref,
    )

    errors: List[str] = []
    if not serial:
        return ["Logger-Seriennummer fehlt, Elektrikerwerte ungeprüft."]
    for address, name, wanted in _restore_check_rows(settings, item):
        try:
            actual = _read_restore_word(settings, serial, address)
        except OSError as exc:
            errors.append(f"{name} 0x{address:04X} nicht gelesen: {exc}")
            continue
        if actual != (int(wanted) & 0xFFFF):
            errors.append(f"{name} 0x{address:04X} ist {actual}, erwartet {int(wanted) & 0xFFFF}")
    enable = item.get("grid_peak_enable_register")
    if enable is not None:
        try:
            actual = _read_restore_word(settings, serial, int(enable))
        except OSError as exc:
            errors.append(f"System work switch 0x{int(enable):04X} nicht gelesen: {exc}")
        else:
            peak_on = _flag_pref(settings, "install_peak_shaving", True)
            cutoff_on = _flag_pref(settings, "install_export_cutoff", False)
            peak_bit = bool(actual & (1 << GRID_PEAK_ENABLE_BIT))
            cutoff_bit = bool(actual & (1 << MICRO_EXPORT_CUTOFF_BIT))
            if peak_bit != peak_on or cutoff_bit != cutoff_on:
                errors.append(
                    f"System work switch 0x{int(enable):04X} ist {actual}, "
                    f"erwartet Spitzenkappung {'an' if peak_on else 'aus'} "
                    f"und Export-Abschaltung {'an' if cutoff_on else 'aus'}"
                )
    return errors


def _rewrite_restore_mismatches(
    settings: Dict[str, Any],
    item: Dict[str, Any],
    serial: int,
) -> List[tuple]:
    """Schreibt abweichende Restore-Register gezielt nach."""
    from bms_seite import _send_verified, _idle_grid_w

    writes: List[tuple] = []
    for address, name, wanted in _restore_check_rows(settings, item):
        try:
            actual = _read_restore_word(settings, serial, address)
        except OSError:
            writes.append((int(address), name, int(wanted)))
            continue
        if actual != (int(wanted) & 0xFFFF):
            writes.append((int(address), name, int(wanted)))
    if writes:
        _send_verified(settings, serial, writes, _idle_grid_w(settings))
    return writes


def _mark_electrician_restore_done(settings: Dict[str, Any]) -> None:
    from bms_seite import _clear_release_pending, save_settings

    import bms_seite as bms

    bms._needs_release = False
    bms._release_sent = True
    _clear_release_pending(settings)
    settings["electrician_restore_done"] = True
    save_settings({"electrician_restore_done": True})


def restore_electrician_if_idle(settings: Dict[str, Any], registers: Any = None) -> Dict[str, Any]:
    """Einmal beim Ausschalten prüfen. Danach bleiben manuelle Befehle unangetastet.

    Passen die kritischen Elektrikerwerte inkl. Max-Laden und Netzladen, wird nichts
    geschrieben. Weichen sie ab, ein Schreibvorgang mit Abschluss-Verifikation.
    Erst nach erfolgreichem Schreiben (oder wenn nichts nötig war) gilt die Freigabe als erledigt.
    0x00B2, Peak, 0x0068 und Netzladen müssen dafür wirklich zurückgelesen sein.
    """
    if not settings or settings.get("real_mode"):
        if isinstance(settings, dict):
            settings["electrician_restore_done"] = False
        return {"ok": True, "wrote": False, "message": ""}
    if settings.get("notstrom_active"):
        return {"ok": True, "wrote": False, "message": "Notstrom-Arregat aktiv. Elektrikerwerte bleiben unangetastet."}
    if settings.get("electrician_restore_done"):
        return {"ok": True, "wrote": False, "message": ""}
    if registers is None:
        from bms_seite import read_register_state

        registers = read_register_state()
    needed = (
        "zero_export_w",
        "solar_sell",
        "max_export_w",
        "max_charge_a",
        "grid_charge",
        "program_power",
        "program_charging",
    )
    if not isinstance(registers, dict) or any(_blank_register(registers.get(key)) for key in needed):
        return {"ok": True, "wrote": False, "message": ""}
    from bms_seite import (
        DEFAULT_INVERTER,
        INVERTERS,
        _control_item,
        _forget_confirmed,
        _idle_grid_w,
        _read_peak_flags,
        _release_flag_row,
        _release_writes,
        _send_verified,
        resolve_ha_link,
    )

    base = INVERTERS.get(settings.get("inverter"), INVERTERS[DEFAULT_INVERTER])
    link = resolve_ha_link(str(settings.get("inverter") or ""), settings.get("known_entry_ids") or [])
    item = _control_item(base, link)
    serial = _restore_serial(settings)
    host = str(settings.get("modbus_host") or "")
    cache_matches = not electrician_registers_differ(settings, registers)
    if cache_matches:
        errors = _verify_electrician_restore(settings, item, serial)
        if not errors:
            _mark_electrician_restore_done(settings)
            return {"ok": True, "wrote": False, "message": ""}
        rewritten = _rewrite_restore_mismatches(settings, item, serial)
        errors = _verify_electrician_restore(settings, item, serial)
        if not errors:
            _mark_electrician_restore_done(settings)
            return {"ok": True, "wrote": bool(rewritten), "message": "Abweichende Elektrikerwerte nachgeschrieben."}
        # Abweichung bleibt: nicht als erledigt werten, sondern vollständig schreiben.

    writes = _release_writes(item, settings, keep_cloud_charge=False)
    peak_flags = _read_peak_flags(item, settings, serial) if serial else None
    if item.get("grid_peak_enable_register") is not None and peak_flags is None:
        return {
            "ok": False,
            "wrote": False,
            "message": "Elektrikerwerte nicht geschrieben: 0x00B2 mit Logger-Seriennummer nicht gelesen.",
        }
    writes = list(writes) + _release_flag_row(item, peak_flags, settings)
    if not host or not writes:
        return {"ok": False, "wrote": False, "message": "Elektrikerwerte nicht geschrieben."}

    last_message = ""
    wrote = False
    for _attempt in range(2):
        _forget_confirmed()
        result = _send_verified(settings, serial, writes, _idle_grid_w(settings))
        wrote = True
        last_message = str(result.get("write_text") or "")
        errors = _verify_electrician_restore(settings, item, serial)
        if errors:
            rewritten = _rewrite_restore_mismatches(settings, item, serial)
            if rewritten:
                wrote = True
                last_message = (last_message + " Nachgeschrieben: " + ", ".join(name for _a, name, _v in rewritten)).strip()
            errors = _verify_electrician_restore(settings, item, serial)
        if result.get("command_sent") and not errors:
            _mark_electrician_restore_done(settings)
            return {
                "ok": True,
                "wrote": True,
                "message": last_message,
                "writes": writes,
            }
        if errors:
            last_message = (last_message + " Prüfung fehlgeschlagen: " + "; ".join(errors)).strip()
        # Prüfung fehlgeschlagen: nicht abschließen, im selben Aufruf erneut schreiben.
    return {
        "ok": False,
        "wrote": wrote,
        "message": last_message or "Elektrikerwerte nach dem Schreiben nicht bestätigt.",
        "writes": writes,
    }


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
