# -*- coding: utf-8 -*-
"""Notstrom: fester Generatorsatz unter Sonderbetrieb Wechselrichter.

Zahlenwerte sind verstellbar. Die Notstrom-Häkchen bleiben fest an.
Schreiben nur nach Insel-Bestätigung und nur auf die Notstrom-Register.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BACKEND_DIR = Path(__file__).resolve().parent
STORE_FILE = BACKEND_DIR / "notstrom.json"

WARNING_MESSAGE = (
    "Die Insel muss vom Wechselrichter-Netz genommen und auf Notstrom-Arregat geschaltet werden, "
    "sonst funktioniert Notstrom-Arregat nicht."
)
CONFIRM_REQUIRED_MESSAGE = WARNING_MESSAGE + " Bitte zuerst bestätigen."
SUCCESS_MESSAGE = "Notstrom-Arregat erfolgreich reingeschrieben"
OFF_MESSAGE = "Notstrom-Arregat aus. Elektriker-Werte werden wiederhergestellt."

PROGRAM_SLOTS = 6
PROGRAM_TIMES = (100, 500, 900, 1300, 1700, 2100)  # 01:00 … 21:00
PROGRAM_TIME_LABELS = (
    "01:00–05:00",
    "05:00–09:00",
    "09:00–13:00",
    "13:00–17:00",
    "17:00–21:00",
    "21:00–01:00",
)

# Register, die der Notstromsatz setzt. BMS und Elektriker-Rückschreiben lassen sie in Ruhe,
# solange Notstrom aktiv ist.
NOTSTROM_REGISTERS = frozenset(
    {
        0x0062,
        0x0066,
        0x006C,
        0x006D,
        0x0079,
        0x007A,
        0x007C,
        0x007D,
        0x007F,
        0x0080,
        0x0081,
        0x0082,
        0x0084,
        0x0085,
        0x008C,
        0x0092,
        *range(0x0094, 0x009A),
        *range(0x009A, 0x00A0),
        *range(0x00A6, 0x00AC),
        *range(0x00AC, 0x00B2),
    }
)

DEFAULTS: Dict[str, Any] = {
    "max_charge_a": 300,
    "max_discharge_a": 300,
    "gen_start_pct": 20,
    "gen_charge_a": 300,
    "program_power": [20000] * PROGRAM_SLOTS,
    "program_soc": [100] * PROGRAM_SLOTS,
}

# Feste Begleitwerte aus den Wechselrichter-Screenshots.
FIXED_RAW: Dict[int, int] = {
    0x0062: 1,  # BMS / Lithium
    0x0066: 800,  # 800 Ah
    0x0079: 240,  # 24,0 h, Scale 0,1
    0x007A: 0,  # 0,0 h
    0x007F: 30,  # Netz-Start 30 %
    0x0080: 40,  # Netz-Ladestrom 40 A
    0x0081: 1,  # Laden vom Generator an
    0x0082: 0,  # Laden vom Netz aus
    0x0084: 1,  # Gen Force an
    0x0085: 0,  # Generator-Eingang
    0x008C: 2,  # Ladesignal Generator
    0x0092: 0x00FF,  # Zeitplan an, alle Tage
}
for _index, _start in enumerate(PROGRAM_TIMES):
    FIXED_RAW[0x0094 + _index] = _start
    FIXED_RAW[0x00AC + _index] = 2  # Laden = Generator


def _int(value: Any, default: int, lowest: int, highest: int) -> int:
    try:
        number = int(round(float(str(value).replace(",", "."))))
    except (TypeError, ValueError):
        number = default
    return max(lowest, min(highest, number))


def _slot_list(raw: Any, default: int, lowest: int, highest: int) -> List[int]:
    values: List[int] = []
    source = raw if isinstance(raw, (list, tuple)) else []
    for index in range(PROGRAM_SLOTS):
        item = source[index] if index < len(source) else default
        values.append(_int(item, default, lowest, highest))
    return values


def normalize_values(raw: Any = None) -> Dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    return {
        "max_charge_a": _int(data.get("max_charge_a"), DEFAULTS["max_charge_a"], 0, 350),
        "max_discharge_a": _int(data.get("max_discharge_a"), DEFAULTS["max_discharge_a"], 0, 350),
        "gen_start_pct": _int(data.get("gen_start_pct"), DEFAULTS["gen_start_pct"], 0, 100),
        "gen_charge_a": _int(data.get("gen_charge_a"), DEFAULTS["gen_charge_a"], 0, 350),
        "program_power": _slot_list(data.get("program_power"), 20000, 0, 128000),
        "program_soc": _slot_list(data.get("program_soc"), 100, 0, 100),
    }


def _load_payload() -> Dict[str, Any]:
    if not STORE_FILE.is_file():
        return {}
    try:
        payload = json.loads(STORE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _load_store() -> Dict[str, Any]:
    payload = _load_payload()
    if isinstance(payload.get("values"), dict):
        return normalize_values(payload["values"])
    return normalize_values(payload if payload else DEFAULTS)


def is_wanted() -> bool:
    return bool(_load_payload().get("wanted"))


def _write_payload(values: Dict[str, Any], wanted: Optional[bool] = None) -> None:
    flag = is_wanted() if wanted is None else bool(wanted)
    STORE_FILE.write_text(
        json.dumps({"wanted": flag, "values": values}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _save_store(values: Dict[str, Any]) -> Dict[str, Any]:
    clean = normalize_values(values)
    _write_payload(clean)
    return clean


def set_wanted(wanted: Any) -> Dict[str, Any]:
    flag = _confirmed(wanted) if not isinstance(wanted, bool) else wanted
    if isinstance(wanted, str) and wanted.strip().lower() in {"0", "false", "no", "nein", "off", "aus"}:
        flag = False
    _write_payload(_load_store(), wanted=flag)
    view = load_view()
    view["message"] = (
        "Notstrom-Arregat ist aktiv. Der Telegram-Knopf Notstrom-Arregat ist sichtbar."
        if flag
        else "Notstrom-Arregat ist aus. Der Telegram-Knopf Notstrom-Arregat bleibt verborgen."
    )
    return view


def is_active(settings: Optional[Dict[str, Any]] = None) -> bool:
    if settings is None:
        from bms_seite import load_settings

        settings = load_settings()
    return bool(settings.get("notstrom_active"))


def filter_writes(writes: List[tuple], settings: Optional[Dict[str, Any]] = None) -> List[tuple]:
    """Notstrom-Register aus BMS- und Elektriker-Schreiben nehmen, solange Notstrom aktiv ist."""
    if not writes or not is_active(settings):
        return list(writes)
    kept: List[tuple] = []
    for row in writes:
        try:
            address = int(row[0])
        except (TypeError, ValueError, IndexError):
            kept.append(row)
            continue
        if address not in NOTSTROM_REGISTERS:
            kept.append(row)
    return kept


def overlay_raw(values: Optional[Dict[str, Any]] = None) -> Dict[int, int]:
    clean = normalize_values(values if values is not None else _load_store())
    raw = dict(FIXED_RAW)
    raw[0x006C] = int(clean["max_charge_a"])
    raw[0x006D] = int(clean["max_discharge_a"])
    raw[0x007C] = int(clean["gen_start_pct"])
    raw[0x007D] = int(clean["gen_charge_a"])
    for index in range(PROGRAM_SLOTS):
        raw[0x009A + index] = int(clean["program_power"][index])
        raw[0x00A6 + index] = int(clean["program_soc"][index])
        raw[0x00AC + index] = 2
    return raw


def _view_from_raw(raw_map: Dict[int, int], values: Dict[str, Any]) -> Dict[str, Any]:
    shown = normalize_values(values)
    if 0x006C in raw_map:
        shown["max_charge_a"] = _int(raw_map[0x006C], shown["max_charge_a"], 0, 350)
    if 0x006D in raw_map:
        shown["max_discharge_a"] = _int(raw_map[0x006D], shown["max_discharge_a"], 0, 350)
    if 0x007C in raw_map:
        shown["gen_start_pct"] = _int(raw_map[0x007C], shown["gen_start_pct"], 0, 100)
    if 0x007D in raw_map:
        shown["gen_charge_a"] = _int(raw_map[0x007D], shown["gen_charge_a"], 0, 350)
    powers = list(shown["program_power"])
    socs = list(shown["program_soc"])
    for index in range(PROGRAM_SLOTS):
        if 0x009A + index in raw_map:
            powers[index] = _int(raw_map[0x009A + index], powers[index], 0, 128000)
        if 0x00A6 + index in raw_map:
            socs[index] = _int(raw_map[0x00A6 + index], socs[index], 0, 100)
    shown["program_power"] = powers
    shown["program_soc"] = socs
    return shown


def load_view() -> Dict[str, Any]:
    values = _load_store()
    return {
        "ok": True,
        "active": is_active(),
        "wanted": is_wanted(),
        "warning": WARNING_MESSAGE,
        "values": values,
        "fixed": {
            "gen_force": True,
            "gen_charge": True,
            "gen_signal": True,
            "battery_schedule": True,
            "gen_slots": [True] * PROGRAM_SLOTS,
            "battery_mode": "BMS",
            "capacity_ah": 800,
            "deep_discharge_wake": False,
            "grid_charge": False,
            "grid_signal": False,
            "grid_start_pct": 30,
            "grid_charge_a": 40,
            "gen_max_runtime_h": 24.0,
            "gen_downtime_h": 0.0,
            "grid_slots": [False] * PROGRAM_SLOTS,
            "program_times": list(PROGRAM_TIME_LABELS),
        },
    }


def save_values(raw: Any = None) -> Dict[str, Any]:
    values = _save_store(raw if isinstance(raw, dict) else _load_store())
    view = load_view()
    view["message"] = "Gespeichert."
    view["values"] = values
    return view


def _read_registers() -> Tuple[Dict[int, int], Optional[str]]:
    from bms_seite import read_holding
    from sonderbetrieb import _connection

    try:
        host, port, unit, serial = _connection()
    except OSError as exc:
        return {}, str(exc)
    found: Dict[int, int] = {}
    for address in sorted(NOTSTROM_REGISTERS):
        try:
            found[address] = int(read_holding(host, port, unit, serial, address)) & 0xFFFF
        except OSError as exc:
            return found, f"Lesen 0x{address:04X}: {exc}"
    return found, None


def read_from_inverter() -> Dict[str, Any]:
    raw_map, error = _read_registers()
    values = _view_from_raw(raw_map, _load_store())
    if error:
        view = load_view()
        view["ok"] = False
        view["message"] = error
        view["values"] = values
        return view
    _save_store(values)
    view = load_view()
    view["message"] = "Vom Wechselrichter gelesen."
    view["values"] = values
    view["registers"] = {f"{address:04X}": word for address, word in sorted(raw_map.items())}
    return view


def _confirmed(flag: Any) -> bool:
    if flag is True:
        return True
    text = str(flag or "").strip().lower()
    return text in {"1", "true", "yes", "ja", "on", "bestätigt", "bestaetigt"}


def write_to_inverter(values: Any = None, confirmed: Any = False) -> Dict[str, Any]:
    from sonderbetrieb import WRITE_BLOCKED_MESSAGE, _connection, _send_register, steuerung_blocks

    if not _confirmed(confirmed):
        view = load_view()
        view["ok"] = False
        view["needs_confirm"] = True
        view["message"] = CONFIRM_REQUIRED_MESSAGE
        return view
    if steuerung_blocks():
        view = load_view()
        view["ok"] = False
        view["blocked"] = True
        view["message"] = WRITE_BLOCKED_MESSAGE
        return view
    clean = _save_store(values if isinstance(values, dict) else _load_store())
    wanted = overlay_raw(clean)
    try:
        host, port, unit, serial = _connection()
    except OSError as exc:
        view = load_view()
        view["ok"] = False
        view["message"] = str(exc)
        return view
    # Aktuellen Stand lesen: übrige Register bleiben unangetastet, wir schreiben nur den Overlay.
    _read_registers()
    written: List[str] = []
    for address in sorted(wanted):
        try:
            _send_register(host, port, unit, serial, address, int(wanted[address]))
        except OSError as exc:
            view = load_view()
            view["ok"] = False
            view["message"] = f"Schreiben 0x{address:04X}: {exc}"
            view["writes"] = written
            return view
        written.append(f"0x{address:04X}={wanted[address]}")
    raw_map, error = _read_registers()
    mismatches: List[str] = []
    if error:
        mismatches.append(error)
    else:
        for address, word in wanted.items():
            actual = raw_map.get(address)
            if actual != word:
                mismatches.append(f"0x{address:04X} ist {actual}, erwartet {word}")
    from bms_seite import save_settings

    if mismatches:
        view = load_view()
        view["ok"] = False
        view["message"] = "Prüfung fehlgeschlagen: " + "; ".join(mismatches)
        view["writes"] = written
        view["values"] = clean
        return view
    save_settings({"notstrom_active": True})
    view = load_view()
    view["message"] = SUCCESS_MESSAGE
    view["writes"] = written
    view["values"] = clean
    return view


def deactivate() -> Dict[str, Any]:
    from bms_seite import load_settings, save_settings
    from sonderbetrieb import restore_electrician_if_idle

    save_settings({"notstrom_active": False, "electrician_restore_done": False})
    settings = load_settings()
    restored = restore_electrician_if_idle(settings)
    view = load_view()
    view["ok"] = bool(restored.get("ok", True))
    extra = str(restored.get("message") or "").strip()
    view["message"] = OFF_MESSAGE if not extra else f"{OFF_MESSAGE} {extra}"
    return view
