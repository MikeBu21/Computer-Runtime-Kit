# -*- coding: utf-8 -*-
"""BMS-Netzbezug: Live-Anzeige, Rechnung und optionales Modbus-Schreiben.

Das Häkchen „Ins Register schreiben“ hält den Netzbezug auf dem Soll:
Hauslast darüber kommt aus der Batterie (Netzspitzenkappung), Hauslast darunter
wird durch Netzladung in die Batterie ausgeglichen. Die Zeitschaltuhr bleibt an.
Ausgelassen bleibt es eine reine Anzeige.
Register stammen aus den Solarman-Dateien (Deye) und der Fronius-SunSpec-Anleitung.
"""
from __future__ import annotations

import json
import os
import random
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

BACKEND_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = BACKEND_DIR / "bms_test_settings.json"
LOG_FILE = BACKEND_DIR / "bms_test_log.json"
DAUERZUKAUF_TEST_FILE = BACKEND_DIR / "dauerzukauf_test.json"
TZ = ZoneInfo("Europe/Vienna")

# Solarman-Logger-Discovery (MAC/IP/Serial). Verbindung/Modbus läuft über Port 8899.
LOGGER_DISCOVERY_PORT = 48899
LOGGER_DISCOVERY_TIMEOUT = 1.5
LOGGER_DISCOVERY_MESSAGES = (b"WIFIKIT-214028-READ", b"HF-A11ASSISTHREAD")
# Stündliche MAC-Prüfung: IP-Wechsel → Settings + Home Assistant nachziehen.
LOGGER_TRACK_GAP_SEC = 3600
DEFAULT_LOGGER_MAC = "d4:27:87:0a:d7:b4"


def _ha_storage_dir() -> Optional[Path]:
    """Live-Home-Assistant zuerst, dann Repo-Kopie."""
    candidates = (
        Path.home() / "homeassistant" / "config" / ".storage",
        BACKEND_DIR.parents[1] / "homeassistant" / "config" / ".storage",
    )
    for path in candidates:
        if (path / "core.config_entries").is_file():
            return path
    return None


def _ha_config_entries_path() -> Path:
    root = _ha_storage_dir()
    if root is not None:
        return root / "core.config_entries"
    return BACKEND_DIR.parents[1] / "homeassistant" / "config" / ".storage" / "core.config_entries"


def _ha_device_registry_path() -> Path:
    root = _ha_storage_dir()
    if root is not None:
        return root / "core.device_registry"
    return BACKEND_DIR.parents[1] / "homeassistant" / "config" / ".storage" / "core.device_registry"


# Rückwärtskompatibel für bestehenden Code.
HA_CONFIG_ENTRIES = _ha_config_entries_path()
HA_DEVICE_REGISTRY = _ha_device_registry_path()

SOC_EMPTY = 10.0
SOC_FULL = 98.0
BATTERY_LIMIT_KW = 12.0
# Unterkante des Niedervolt-Fensters. Der Ladestrom wird so bemessen, dass der
# ganze Zukauf auch dort noch in die Batterie passt. Register 0x0080 zählt Ampere.
GRID_CHARGE_SIZING_VOLT = 40
GRID_CHARGE_CURRENT_MAX = 350
LOG_LIMIT = 30
SAMPLE_GAP_SEC = 6
# 20 Sekunden ohne bestätigtes Register: der Schreibpfad hängt, der Durchgang wird zurückgesetzt.
# Ein Durchgang, der Register für Register vorankommt, darf zu Ende laufen.
# Der 40-Sekunden-Watchdog bleibt die Obergrenze für den ganzen Takt.
WRITE_TICK_BUDGET_SEC = 20
WRITE_TICK_LIMIT_SEC = 40
RELAUNCH_COOLDOWN_SEC = 90
# BMS-Register-Snapshot (inkl. sampled_at) ohne Änderung: echter Hänger, nicht Lastschwankung.
REGISTER_STALE_TICKS = 30
# Fehlgeschlagenes Elektriker-Lesen: ein späterer Nachzug, nicht jeder Writer-Tick.
AUTOCAPTURE_RETRY_SEC = 900
# Rechnung alle 3 s aus dem RAM. Die schnellen Werte bleiben dort und gehen nicht auf die SD-Karte.
CONTROL_SAMPLE_SEC = 3

# Deye-Adressen aus den Solarman-Definitionen, Fronius aus der GEN24-Anleitung
# (float): WMaxLimPct ist dort Register 40242, Basic Storage Control beginnt bei
# 40353. OutWRte/InWRte sind SunSpec-Modell 124, Offset 12 und 13.
INVERTER_LIST: List[Dict[str, Any]] = [
    {
        "id": "deye_hybrid",
        "label": "DE Hybrid 1,5 Volt Wechselrichter 12 kW",
        "detail": "mein DE",
        "register": 0x00CE,
        "register_name": "Zero Export power",
        "writable": True,
        "encoding": "watts",
        "signed": True,
        "minimum": -20,
        "maximum": 12000,
        "note": "Soll-Netzbezug in Watt. Am dreiphasigen Niedervolt gilt Register 0x0068.",
    },
    {
        "id": "deye_p3",
        "label": "Deye P3",
        "detail": "Dreiphasen-Hybrid",
        "register": 0x0068,
        "register_name": "Zero Export power",
        "writable": True,
        "encoding": "watts",
        "signed": True,
        "minimum": -20,
        "maximum": 12000,
        "grid_charge_register": 0x0082,
        "grid_charge_current_register": 0x0080,
        "note": "Soll-Netzbezug in Watt. Dasselbe Register wie beim SG04LP3.",
    },
    {
        "id": "deye_micro",
        "label": "Deye Micro",
        "detail": "Mikrowechselrichter",
        "register": 0x0028,
        "register_name": "Active Power Regulation",
        "writable": True,
        "encoding": "pct10",
        "signed": False,
        "minimum": 0,
        "maximum": 1200,
        "note": "",
    },
    {
        "id": "deye_2mppt",
        "label": "Deye 2 MPPT",
        "detail": "String, zwei MPP-Tracker",
        "register": 0x0028,
        "register_name": "Active Power Regulations",
        "writable": True,
        "encoding": "pct10",
        "signed": False,
        "minimum": 0,
        "maximum": 1200,
        "note": "In der Solarman-Datei dasselbe Register 0x0028 wie beim Deye Micro.",
    },
    {
        "id": "deye_4mppt",
        "label": "Deye 4 MPPT",
        "detail": "String, vier MPP-Tracker",
        "register": 0x0028,
        "register_name": "Active Power Regulations",
        "writable": True,
        "encoding": "pct10",
        "signed": False,
        "minimum": 0,
        "maximum": 1200,
        "note": "In der Solarman-Datei dasselbe Register 0x0028 wie beim Deye Micro.",
    },
    {
        "id": "deye_string",
        "label": "Deye String",
        "detail": "Stringwechselrichter",
        "register": None,
        "register_name": "",
        "writable": False,
        "encoding": "",
        "signed": False,
        "minimum": 0,
        "maximum": 0,
        "note": "Die Datei deye_string.yaml hat kein Leistungs-Sollregister.",
    },
    {
        "id": "deye_sg04lp3",
        "label": "Deye SG04LP3",
        "detail": "Niedervolt, dreiphasig",
        "register": 0x0068,
        "register_name": "Zero Export power",
        "writable": True,
        "encoding": "watts",
        "signed": True,
        "minimum": -20,
        "maximum": 12000,
        "grid_charge_register": 0x0082,
        "grid_charge_current_register": 0x0080,
        "note": "Soll-Netzbezug in Watt. Die Messwertdatei hat kein eigenes Sollregister, der Niedervolt nutzt 0x0068.",
    },
    {
        "id": "fronius_drehstrom",
        "label": "Fronius Drehwechselrichter",
        "detail": "Symo, Primo, Eco, Galvo, GEN24",
        "register": 40242,
        "register_name": "WMaxLimPct",
        "writable": True,
        "encoding": "pct100",
        "signed": False,
        "minimum": 0,
        "maximum": 10000,
        "note": "Wirkleistungsgrenze in Prozent der Nennleistung.",
    },
    {
        "id": "fronius_hybrid",
        "label": "Fronius Hybrid",
        "detail": "GEN24 Plus, Symo Hybrid",
        "register": 40365,
        "register_name": "OutWRte",
        "writable": True,
        "encoding": "pct100",
        "signed": True,
        "minimum": -10000,
        "maximum": 10000,
        "note": "Basic Storage Control, Start 40353, SunSpec-Offset 12.",
    },
    {
        "id": "fronius_hochvolt",
        "label": "Fronius Hochvolt",
        "detail": "GEN24 Plus Hochvolt",
        "register": 40366,
        "register_name": "InWRte",
        "writable": True,
        "encoding": "pct100",
        "signed": True,
        "minimum": -10000,
        "maximum": 10000,
        "note": "Basic Storage Control, Start 40353, SunSpec-Offset 13.",
    },
    {
        "id": "fronius_tauro",
        "label": "Fronius Tauro",
        "detail": "Tauro",
        "register": None,
        "register_name": "",
        "writable": False,
        "encoding": "",
        "signed": False,
        "minimum": 0,
        "maximum": 0,
        "note": "Die Fronius-Anleitung nennt für Tauro kein festes Sollregister.",
    },
    {
        "id": "fronius_tauro_eco",
        "label": "Fronius Tauro ECO",
        "detail": "Tauro ECO",
        "register": None,
        "register_name": "",
        "writable": False,
        "encoding": "",
        "signed": False,
        "minimum": 0,
        "maximum": 0,
        "note": "Die Fronius-Anleitung nennt für Tauro ECO kein festes Sollregister.",
    },
    {
        "id": "fronius_verto",
        "label": "Fronius Verto",
        "detail": "Verto",
        "register": None,
        "register_name": "",
        "writable": False,
        "encoding": "",
        "signed": False,
        "minimum": 0,
        "maximum": 0,
        "note": "Die Fronius-Anleitung nennt für Verto kein festes Sollregister.",
    },
]

INVERTERS = {item["id"]: item for item in INVERTER_LIST}
DEFAULT_INVERTER = "deye_hybrid"
DE_INVERTER_ID = "deye_hybrid"
DE_INVERTER_LABEL = "DE Hybrid 1,5 Volt Wechselrichter 12 kW"
DE_LOOKUP_FILE = "deye_hybrid.yaml"
_ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

_lock = threading.Lock()
# Eine Solarman-Verbindung zur Zeit. Seite, Schreiber und Neulesen teilen sich
# denselben Logger, egal welche IP und welche Seriennummer.
_logger_io = threading.RLock()
_last_write: Dict[str, Any] = {"at": 0.0, "signature": None, "result": None}
_writer_started = False
_writer_thread: Optional[threading.Thread] = None
_read_supervisor_started = False
# Einmal lösen, nachdem wirklich ein Zukauf geschrieben wurde. Steht in den Einstellungen,
# damit ein Neustart den offenen Löschvorgang nicht vergisst.
_needs_release = False
_tou_hold_applied = False
_tou_soc_applied: Optional[tuple] = None
_release_sent = False
_release_attempts = 0
# Nach drei Fehlversuchen liegt die nächste Runde einen Schreib-Takt später. Kein neues Intervall.
_release_pause_until = 0.0
# Sockmin-Rückschreiben ist bestätigt. Solange der Ladestand auf oder unter dem Sockmin bleibt,
# startet kein zweites Rückschreiben und eine spätere Zwangsladung bleibt stehen.
_soc_floor_released = False
# Nutzer hat „Ins Register schreiben“ bei ausgeschalteter Netzspitzen-Planung selbst eingeschaltet.
# Der Planungs-Halt darf diesen Schalter danach nicht wieder ausmachen.
_manual_write_hold = False
RELEASE_ATTEMPT_LIMIT = 3
# Früherer Dauerstopp nach drei Fehlversuchen. Die Freigabe nutzt ihn nicht mehr:
# nach der Pause im Schreib-Takt beginnt eine neue Runde, bis die Prüfung stimmt.
_release_cooldown_until = 0.0
RELEASE_COOLDOWN_SEC = 30 * 60.0
# Einmaliger Elektriker-Leseversuch je Prozess. Erfolg steht in den Einstellungen.
_autocapture_failures: Dict[int, int] = {}
_autocapture_retry_at: Dict[int, float] = {}
_autocapture_done: Set[int] = set()
# Time of Use 255: alle Wochentage, eingeschaltet. Aus = Batterie steht, Hauslast aus dem Netz.
TOU_WEEK_ENABLED = 0x00FF
# Export First: Hauslast darf vom Netz kommen. Zero-Export-to-CT hält das Netz auf 0.
WORK_MODE_EXPORT_FIRST = 0
WORK_MODE_ZERO_EXPORT_CT = 2
ENERGY_PATTERN_BATTERY_FIRST = 0
ENERGY_PATTERN_LOAD_FIRST = 1
SOLAR_SELL_OFF = 0
SOLAR_SELL_ON = 1
# Soll-Netzbezug in Watt ins Zero-Export-Register, nicht nur 20 W Offset.
# Nach dem Ausschalten: externer Zugriff / Zero-Export-Offset 20 W.
ZERO_EXPORT_IDLE_W = 20
GRID_PEAK_ENABLE_BIT = 4
# Register 0x00B2, Bit 0: Microinverter Export cut-off. Aus, sobald kein Zukauf mehr gehalten wird.
MICRO_EXPORT_CUTOFF_BIT = 0
# Schalter Generator/Microinverter, Register 0x0084. 0 = aus.
REG_MICROINVERTER = 0x0084
REG_SOLAR_SELL = 0x0091
TOU_HOLD_SOC = 20
# Fallback-Defaults, wenn noch kein Elektrikerstand vorliegt. Der Regelkreis liest
# Ampere/Watt immer über _max_* / program_power aus den Elektrikerwerten.
TOU_HOLD_POWER_W = 12000
# Werte des Elektrikers bei der Installation (am SG04LP3 gelesen). Sie werden beim
# Ausschalten zurückgeschrieben; Ströme und Leistungen sind zugleich Obergrenzen.
INSTALL_DEFAULTS = {
    "install_max_charge_a": 240,
    "install_max_discharge_a": 240,
    "install_max_sell_w": 13180,
    "install_max_import_w": 8000,
    "install_shutdown_soc": 9,
    "install_restart_soc": 10,
    "install_low_soc": 11,
    # Solar Sell (0x0091): Elektriker-Soll, beim Release und beim BMS-Schreiben wiederherstellen.
    "install_solar_sell": SOLAR_SELL_ON,
}
# Alias für Tests/Defaults: entspricht INSTALL_DEFAULTS, ist kein Schreib-Cap mehr.
MAX_DISCHARGE_AMPS = INSTALL_DEFAULTS["install_max_discharge_a"]
INSTALL_RANGES = {
    # 16-Bit-Register. Was der Elektriker einträgt, bleibt die Obergrenze, auch 624 A oder mehr.
    "install_max_charge_a": (0, 65535),
    "install_max_discharge_a": (0, 65535),
    "install_max_sell_w": (0, 24000),
    "install_max_import_w": (0, 80000),
    "install_shutdown_soc": (0, 100),
    "install_restart_soc": (0, 100),
    "install_low_soc": (0, 100),
    "install_solar_sell": (0, 1),
}
REG_MAX_CHARGE = 0x006C
REG_MAX_DISCHARGE = 0x006D
REG_SELL_POWER = 0x008F
REG_MAX_IMPORT = 0x00E9
REG_SHUTDOWN_SOC = 0x0073
REG_RESTART_SOC = 0x0074
REG_LOW_SOC = 0x0075
REG_PROGRAM_TIME = 0x0094
REG_PROGRAM_POWER = 0x009A
REG_PROGRAM_SOC = 0x00A6
REG_PROGRAM_CHARGE = 0x00AC
PROGRAM_SLOTS = 6
# Elektriker-Register: (Adresse, Faktor Rohwert → gespeicherter Wert). 0x00E9 zählt 10-W-Schritte.
INSTALL_REGISTER_SCALE = {
    "install_max_charge_a": (REG_MAX_CHARGE, 1),
    "install_max_discharge_a": (REG_MAX_DISCHARGE, 1),
    "install_max_sell_w": (REG_SELL_POWER, 1),
    "install_max_import_w": (REG_MAX_IMPORT, 10),
    "install_shutdown_soc": (REG_SHUTDOWN_SOC, 1),
    "install_restart_soc": (REG_RESTART_SOC, 1),
    "install_low_soc": (REG_LOW_SOC, 1),
    "install_solar_sell": (REG_SOLAR_SELL, 1),
}


def _saved_int(settings: Optional[Dict[str, Any]], key: str, default: int, lowest: int, highest: int) -> int:
    """Gespeicherter Elektrikerwert. Fehlt er, gilt der bisherige Freigabe-Standard."""
    raw = default
    if settings is not None and key in settings and settings.get(key) not in (None, ""):
        raw = settings.get(key)
    try:
        value = int(round(float(str(raw).replace(",", ".").strip())))
    except (TypeError, ValueError):
        value = default
    return max(lowest, min(highest, value))


def _install_time_of_use(settings: Optional[Dict[str, Any]] = None) -> int:
    return _saved_int(settings, "install_time_of_use", TOU_WEEK_ENABLED, 0, 65535)


def _install_grid_charge(settings: Optional[Dict[str, Any]] = None) -> int:
    return 1 if _saved_int(settings, "install_grid_charge", 0, 0, 1) else 0


def _install_grid_charge_a(settings: Optional[Dict[str, Any]] = None) -> int:
    return _saved_int(settings, "install_grid_charge_a", 0, 0, 1000)


def _install_microinverter(settings: Optional[Dict[str, Any]] = None) -> int:
    return 1 if _saved_int(settings, "install_microinverter", 0, 0, 1) else 0


def _flag_pref(settings: Optional[Dict[str, Any]], key: str, default: bool) -> bool:
    if not settings or key not in settings or settings.get(key) in (None, ""):
        return default
    try:
        return bool(int(str(settings.get(key)).strip()))
    except (TypeError, ValueError):
        return default


def _flag_on(raw: Any) -> bool:
    """Schalter aus Formular oder JSON. Die Zeichenkette „0“ bleibt aus."""
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "on", "yes")
    return bool(raw)


def _ui_modbus_defaults(inverter_id: str) -> Dict[str, int]:
    """Vorschläge für Port/Unit im Formular. Deye läuft über Solarman (8899), sonst Modbus TCP 502."""
    family = _family(inverter_id)
    if family == "deye":
        return {"port": 8899, "unit": 1}
    return {"port": 502, "unit": 1}


def inverter_choices(selected: str = "") -> List[Dict[str, Any]]:
    # UI zeigt vorerst nur den aktiven Typ; andere Inverter sind noch nicht freigegeben.
    active_id = selected if selected in INVERTERS else DEFAULT_INVERTER
    link = resolve_ha_link(active_id, None) if active_id else None
    rows = []
    for item in INVERTER_LIST:
        if item["id"] != active_id:
            continue
        shown = _control_item(item, link) if item["id"] == active_id else item
        defaults = _ui_modbus_defaults(shown["id"])
        rows.append(
            {
                "id": shown["id"],
                "label": shown["label"],
                "detail": shown["detail"],
                "register_text": _register_text(shown),
                "note": shown.get("note") or "",
                "default_port": defaults["port"],
                "default_unit": defaults["unit"],
            }
        )
    return rows


def bms_type_choices(selected: str = "") -> List[Dict[str, Any]]:
    """Typwahl auf der BMS-Seite. Aktuell nur der DE-Wechselrichter."""
    del selected
    return [{"id": DE_INVERTER_ID, "label": DE_INVERTER_LABEL, "selected": True}]


def _register_text(item: Dict[str, Any]) -> str:
    register = item.get("register")
    if register is None:
        return "kein Sollregister"
    return f"Register {int(register)} (0x{int(register):04X}, {item['register_name']})"


def default_settings() -> Dict[str, Any]:
    return {
        "inverter": DEFAULT_INVERTER,
        "real_mode": False,
        "manual_off": False,
        "target_grid_kw": 2.0,
        "peak_cap_kw": 2.0,
        "idle_grid_w": 20,
        "idle_work_mode": WORK_MODE_ZERO_EXPORT_CT,
        "idle_energy_pattern": ENERGY_PATTERN_LOAD_FIRST,
        "idle_peak_w": 8000,
        "idle_tou_soc": 20,
        "idle_tou_charging": 1,
        "idle_tou_power_w": TOU_HOLD_POWER_W,
        "install_max_charge_a": INSTALL_DEFAULTS["install_max_charge_a"],
        "install_max_discharge_a": INSTALL_DEFAULTS["install_max_discharge_a"],
        "install_max_sell_w": INSTALL_DEFAULTS["install_max_sell_w"],
        "install_max_import_w": INSTALL_DEFAULTS["install_max_import_w"],
        "install_shutdown_soc": INSTALL_DEFAULTS["install_shutdown_soc"],
        "install_restart_soc": INSTALL_DEFAULTS["install_restart_soc"],
        "install_low_soc": INSTALL_DEFAULTS["install_low_soc"],
        "install_time_of_use": TOU_WEEK_ENABLED,
        "install_grid_charge": 0,
        "install_grid_charge_a": 0,
        "install_microinverter": 0,
        "install_peak_shaving": 1,
        "install_export_cutoff": 0,
        "modbus_host": "",
        "modbus_port": 502,
        "modbus_unit": 1,
        "logger_ip": "",
        "logger_mac": "",
        "logger_serial": 0,
        "logger_tracked_at": "",
        "tracked_inverters": [],
        "control_tracking_removed": False,
        "release_pending": False,
        "planning_hold": False,
        "community_hold": False,
        "exchange_hold": False,
        "linear_zukauf": False,
        "linear_hold": False,
        "install_captured": False,
        "install_captured_serial": 0,
        "program_soc": [],
        "program_power": [],
        "program_charging": [],
        "program_time": [],
        "soc_stop": False,
        "surplus_charge_hold": False,
        "surplus_charge_kw": 0.0,
        "electrician_restore_done": False,
        "discharge_throttle_via_tou": True,
        "notstrom_active": False,
    }


def _kw(value: Any, fallback: float, lowest: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return round(min(100.0, max(lowest, number)), 2)


def _grid_setpoint_word(target_grid_kw: Any) -> int:
    """Feld Zukauf/Einspeisung 1:1 in Watt für Register 0x0068. Vorzeichen bleibt."""
    try:
        kw = float(str(target_grid_kw).replace(",", ".").strip())
    except (TypeError, ValueError):
        return 0
    return int(round(kw * 1000.0))


def _idle_grid_w(settings: Optional[Dict[str, Any]] = None) -> int:
    """Standeinstellung nach Schreibstopp. Nie 0, Vorgabe 20 W."""
    raw = ZERO_EXPORT_IDLE_W
    if settings is not None and settings.get("idle_grid_w") not in (None, ""):
        raw = settings.get("idle_grid_w")
    try:
        watts = int(round(float(str(raw).replace(",", ".").strip())))
    except (TypeError, ValueError):
        watts = ZERO_EXPORT_IDLE_W
    return max(0, min(65535, watts))


def _idle_tou_soc(settings: Optional[Dict[str, Any]] = None) -> int:
    raw = TOU_HOLD_SOC
    if settings is not None and settings.get("idle_tou_soc") not in (None, ""):
        raw = settings.get("idle_tou_soc")
    try:
        value = int(round(float(str(raw).replace(",", ".").strip())))
    except (TypeError, ValueError):
        value = TOU_HOLD_SOC
    return max(0, min(100, value))


def _idle_tou_charging(settings: Optional[Dict[str, Any]] = None) -> int:
    raw = 1
    if settings is not None and settings.get("idle_tou_charging") not in (None, ""):
        raw = settings.get("idle_tou_charging")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 1
    return value if value in (0, 1, 2, 3) else 1


def _idle_work_mode(settings: Optional[Dict[str, Any]] = None) -> int:
    raw = WORK_MODE_ZERO_EXPORT_CT
    if settings is not None and settings.get("idle_work_mode") not in (None, ""):
        raw = settings.get("idle_work_mode")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = WORK_MODE_ZERO_EXPORT_CT
    return value if value in (WORK_MODE_EXPORT_FIRST, WORK_MODE_ZERO_EXPORT_CT) else WORK_MODE_ZERO_EXPORT_CT


def _idle_energy_pattern(settings: Optional[Dict[str, Any]] = None) -> int:
    raw = ENERGY_PATTERN_LOAD_FIRST
    if settings is not None and settings.get("idle_energy_pattern") not in (None, ""):
        raw = settings.get("idle_energy_pattern")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = ENERGY_PATTERN_LOAD_FIRST
    return value if value in (ENERGY_PATTERN_BATTERY_FIRST, ENERGY_PATTERN_LOAD_FIRST) else ENERGY_PATTERN_LOAD_FIRST


def _idle_peak_w(settings: Optional[Dict[str, Any]] = None) -> int:
    raw = 8000
    if settings is not None and settings.get("idle_peak_w") not in (None, ""):
        raw = settings.get("idle_peak_w")
    try:
        value = int(round(float(str(raw).replace(",", ".").strip())))
    except (TypeError, ValueError):
        value = 8000
    return max(0, min(65535, value))


def _idle_tou_power_w(settings: Optional[Dict[str, Any]] = None) -> int:
    raw = TOU_HOLD_POWER_W
    if settings is not None and settings.get("idle_tou_power_w") not in (None, ""):
        raw = settings.get("idle_tou_power_w")
    try:
        value = int(round(float(str(raw).replace(",", ".").strip())))
    except (TypeError, ValueError):
        value = TOU_HOLD_POWER_W
    return max(0, min(65535, value))


def _install_value(settings: Optional[Dict[str, Any]], key: str) -> int:
    raw = INSTALL_DEFAULTS[key]
    if settings is not None and settings.get(key) not in (None, ""):
        raw = settings.get(key)
    try:
        value = int(round(float(str(raw).replace(",", ".").strip())))
    except (TypeError, ValueError):
        value = INSTALL_DEFAULTS[key]
    lowest, highest = INSTALL_RANGES[key]
    return max(lowest, min(highest, value))


def _max_discharge_a(settings: Optional[Dict[str, Any]] = None) -> int:
    """Elektriker-Obergrenze Entladestrom (A)."""
    return _install_value(settings, "install_max_discharge_a")


def _max_charge_a(settings: Optional[Dict[str, Any]] = None) -> int:
    """Elektriker-Obergrenze Ladestrom (A)."""
    return _install_value(settings, "install_max_charge_a")


def _max_sell_w(settings: Optional[Dict[str, Any]] = None) -> int:
    """Elektriker-Obergrenze Einspeiseleistung (W)."""
    return _install_value(settings, "install_max_sell_w")


def _tou_hold_program_powers(settings: Optional[Dict[str, Any]] = None) -> List[int]:
    """Programmleistung aus Elektrikerwerten; fehlt der Snapshot, idle_tou_power_w."""
    powers = _coerce_program_list((settings or {}).get("program_power"))
    if powers is not None:
        return powers
    fallback = _idle_tou_power_w(settings)
    return [fallback] * PROGRAM_SLOTS


def _install_solar_sell(settings: Optional[Dict[str, Any]] = None) -> int:
    """Elektriker-Soll für Solar Sell (0/1). Nicht fest aus."""
    return _install_value(settings, "install_solar_sell")


def _coerce_program_list(raw: Any, highest: int = 65535) -> Optional[List[int]]:
    """Sechs gespeicherte Programmwerte. Unvollständig zählt als nicht gelesen."""
    if not isinstance(raw, (list, tuple)) or len(raw) != PROGRAM_SLOTS:
        return None
    values: List[int] = []
    for item in raw:
        try:
            number = int(round(float(str(item).replace(",", ".").strip())))
        except (TypeError, ValueError):
            return None
        values.append(max(0, min(highest, number)))
    return values


def install_caps_kw(settings: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    """Aktuelle Elektriker-Obergrenzen in kW, jedes Mal aus der Netzbezug-Einstellung."""
    if settings is None:
        settings = load_settings()
    return {
        "import_kw": _install_value(settings, "install_max_import_w") / 1000.0,
        "sell_kw": _install_value(settings, "install_max_sell_w") / 1000.0,
    }


def _install_caps(settings: Optional[Dict[str, Any]]) -> Dict[int, int]:
    """Obergrenzen je Register aus den Elektriker-Werten. Die Steuerung schreibt nie darüber."""
    charge_a = _install_value(settings, "install_max_charge_a")
    import_w = _install_value(settings, "install_max_import_w")
    caps = {
        REG_MAX_CHARGE: charge_a,
        0x0080: charge_a,
        0x006D: _install_value(settings, "install_max_discharge_a"),
        0x008F: _install_value(settings, "install_max_sell_w"),
        0x0068: import_w,
        0x00BF: import_w,
        0x00E9: import_w // 10,
        REG_SHUTDOWN_SOC: _install_value(settings, "install_shutdown_soc"),
        REG_RESTART_SOC: _install_value(settings, "install_restart_soc"),
        REG_LOW_SOC: _install_value(settings, "install_low_soc"),
    }
    for index, power in enumerate(_tou_hold_program_powers(settings)):
        caps[REG_PROGRAM_POWER + index] = power
    return caps


def _cap_rows(rows: List[tuple], settings: Optional[Dict[str, Any]]) -> List[tuple]:
    caps = _install_caps(settings)
    capped: List[tuple] = []
    for address, name, value in rows:
        try:
            addr = int(address)
            word = int(value)
        except (TypeError, ValueError):
            capped.append((address, name, value))
            continue
        if addr in caps:
            word = min(word, caps[addr])
            capped.append((address, name, word))
        else:
            capped.append((address, name, value))
    return capped


def _port(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 502
    return min(65535, max(1, number))


def _unit(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 1
    return min(247, max(1, number))


def _ha_entity_token(settings: Optional[Dict[str, Any]]) -> str:
    """Home-Assistant-Präfix aus der Logger-IP. Punkte werden Unterstriche."""
    data = settings or {}
    host = _host(data.get("logger_ip")) or _host(data.get("modbus_host"))
    return host.replace(".", "_") if host else ""


def _host(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > 253 or any(ch.isspace() for ch in text):
        return ""
    return text


def _format_mac(value: Any) -> str:
    text = str(value or "").strip().lower().replace("-", "").replace(":", "").replace(".", "")
    if len(text) != 12 or any(ch not in "0123456789abcdef" for ch in text):
        return ""
    return ":".join(text[i : i + 2] for i in range(0, 12, 2))


def _parse_discovery_payload(payload: bytes) -> Optional[Dict[str, Any]]:
    parts = payload.decode("utf-8", errors="ignore").strip().split(",")
    if len(parts) != 3:
        return None
    ip = _host(parts[0])
    mac = _format_mac(parts[1])
    try:
        serial = int(parts[2])
    except (TypeError, ValueError):
        serial = 0
    if not ip or not mac or not serial:
        return None
    return {"ip": ip, "mac": mac, "serial": serial, "port": 8899}


def _discovery_targets(preferred_host: str = "") -> List[str]:
    """Unicast- und Broadcast-Ziele für die Logger-Suche.

    Die lokale Broadcast-Adresse kommt von der LAN-Schnittstelle, nicht vom
    Hostnamen. piminer steht auf 127.0.1.1; Loopback und Tailscale zählen nicht.
    """
    import fcntl

    targets: List[str] = []
    preferred = _host(preferred_host)
    if preferred:
        targets.append(preferred)
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for _index, name in socket.if_nameindex():
            iface = str(name or "")
            lowered = iface.lower()
            if not iface or lowered in {"lo", "lo0"} or lowered.startswith("tailscale"):
                continue
            try:
                ifreq = struct.pack("256s", iface.encode("utf-8")[:15])
                ip = _host(socket.inet_ntoa(fcntl.ioctl(sock.fileno(), 0x8915, ifreq)[20:24]))
            except (OSError, ValueError, struct.error):
                continue
            if not ip or ip.startswith("127."):
                continue
            octets = ip.split(".")
            if len(octets) != 4:
                continue
            try:
                first = int(octets[0])
                second = int(octets[1])
            except ValueError:
                continue
            if first == 100 and 64 <= second <= 127:
                continue
            broadcast = ""
            try:
                raw_bcast = fcntl.ioctl(sock.fileno(), 0x8919, ifreq)[20:24]
                broadcast = _host(socket.inet_ntoa(raw_bcast))
            except (OSError, ValueError, struct.error):
                broadcast = ""
            if not broadcast or broadcast == ip or broadcast.startswith("127."):
                try:
                    raw_mask = fcntl.ioctl(sock.fileno(), 0x891B, ifreq)[20:24]
                    mask = socket.inet_ntoa(raw_mask)
                    ip_n = struct.unpack("!I", socket.inet_aton(ip))[0]
                    mask_n = struct.unpack("!I", socket.inet_aton(mask))[0]
                    broadcast = socket.inet_ntoa(struct.pack("!I", (ip_n | (~mask_n & 0xFFFFFFFF)) & 0xFFFFFFFF))
                except (OSError, ValueError, struct.error):
                    broadcast = ".".join(octets[:3] + ["255"])
            if broadcast and not broadcast.startswith("127.") and broadcast != ip:
                targets.append(broadcast)
    except OSError:
        pass
    finally:
        if sock is not None:
            sock.close()
    targets.append("255.255.255.255")
    out: List[str] = []
    for item in targets:
        if item and item not in out:
            out.append(item)
    return out


def _collect_discovery(
    host: str = "",
    timeout: float = LOGGER_DISCOVERY_TIMEOUT,
    stop_mac: str = "",
) -> List[Dict[str, Any]]:
    """Alle Solarman-Logger einsammeln, die im Zeitfenster antworten. Eine MAC pro Gerät."""
    want_mac = _format_mac(stop_mac)
    found: Dict[str, Dict[str, Any]] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(max(0.2, float(timeout) / 4.0))
    try:
        for target in _discovery_targets(host):
            for message in LOGGER_DISCOVERY_MESSAGES:
                try:
                    sock.sendto(message, (target, LOGGER_DISCOVERY_PORT))
                except OSError:
                    continue
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            try:
                payload, _addr = sock.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                break
            item = _parse_discovery_payload(payload)
            if not item:
                continue
            found[item["mac"]] = item
            if want_mac and item["mac"] == want_mac:
                break
    finally:
        sock.close()
    return list(found.values())


def discover_loggers(timeout: float = LOGGER_DISCOVERY_TIMEOUT) -> List[Dict[str, Any]]:
    """Alle Logger im lokalen Netz (Broadcast), nicht nur die bekannte MAC."""
    return _collect_discovery("", timeout=timeout)


def discover_logger(
    host: str = "",
    timeout: float = LOGGER_DISCOVERY_TIMEOUT,
    mac: str = "",
) -> Optional[Dict[str, Any]]:
    """Einen Logger per Solarman-UDP finden (IP und/oder Broadcast), optional nach MAC filtern."""
    want_mac = _format_mac(mac)
    items = _collect_discovery(host, timeout=timeout, stop_mac=want_mac)
    preferred = _host(host)
    for found in items:
        if want_mac and found["mac"] != want_mac:
            continue
        if preferred and preferred not in ("255.255.255.255", "<broadcast>"):
            if found["ip"] != preferred and not want_mac:
                continue
        return found
    if want_mac:
        return _discover_logger_via_arp(want_mac, timeout=timeout)
    return None


def _unicast_discover(host: str, timeout: float = 1.0) -> Optional[Dict[str, Any]]:
    """Nur Unicast an eine bekannte IP — ohne Broadcast/ARP-Rekursion."""
    target = _host(host)
    if not target:
        return None
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(max(0.2, float(timeout) / 2.0))
    try:
        for message in LOGGER_DISCOVERY_MESSAGES:
            try:
                sock.sendto(message, (target, LOGGER_DISCOVERY_PORT))
            except OSError:
                continue
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            try:
                payload, _addr = sock.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                break
            found = _parse_discovery_payload(payload)
            if found and found["ip"] == target:
                return found
    finally:
        sock.close()
    return None


def _arp_mac_for_ip(ip: str) -> str:
    """MAC aus der Nachbarschaftstabelle für genau diese IP. Unvollständig zählt nicht."""
    want = _host(ip)
    if not want:
        return ""
    try:
        text = Path("/proc/net/arp").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        if _host(parts[0]) != want:
            continue
        mac = _format_mac(parts[3])
        if not mac or mac == "00:00:00:00:00:00":
            return ""
        return mac
    return ""


def _confirm_logger_at_ip(ip: str) -> Optional[Dict[str, Any]]:
    """MAC nur an der eingetragenen IP bestätigen: Solarman-Probe oder ARP, nie umgekehrt.

    Liefern Probe und ARP verschiedene MAC-Adressen, gilt das als nicht bestätigt.
    """
    host = _host(ip)
    if not host:
        return None
    probed = _unicast_discover(host, timeout=2.0)
    arp_mac = _arp_mac_for_ip(host)
    probe_mac = _format_mac((probed or {}).get("mac"))
    if probe_mac == "00:00:00:00:00:00":
        probe_mac = ""
    if probe_mac and arp_mac and probe_mac != arp_mac:
        return None
    mac = probe_mac or arp_mac
    if not mac:
        return None
    serial = 0
    if probed:
        try:
            serial = int(probed.get("serial") or 0)
        except (TypeError, ValueError):
            serial = 0
    return {"ip": host, "mac": mac, "serial": serial, "port": 8899}


def _discover_logger_via_arp(mac: str, timeout: float = LOGGER_DISCOVERY_TIMEOUT) -> Optional[Dict[str, Any]]:
    """Fallback: Nachbarschaftstabelle nach MAC durchsuchen und per Unicast bestätigen."""
    want = _format_mac(mac)
    if not want:
        return None
    try:
        text = Path("/proc/net/arp").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        ip, hw = _host(parts[0]), _format_mac(parts[3])
        if ip and hw == want:
            confirmed = _unicast_discover(ip, timeout=min(1.0, timeout))
            if confirmed and _format_mac(confirmed.get("mac")) == want:
                return confirmed
            return {"ip": ip, "mac": want, "serial": 0, "port": 8899}
    return None


def _atomic_json_write(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _new_ha_entry_id() -> str:
    """ULID, wie Home Assistant Config-Entry-IDs erwartet."""
    millis = int(time.time() * 1000) & ((1 << 48) - 1)
    randomness = secrets.randbits(80)
    chars: List[str] = []
    for shift in range(45, -1, -5):
        chars.append(_ULID_ALPHABET[(millis >> shift) & 31])
    for shift in range(75, -1, -5):
        chars.append(_ULID_ALPHABET[(randomness >> shift) & 31])
    return "".join(chars)


def _entry_serial(entry: Dict[str, Any]) -> int:
    blob = _entry_blob(entry)
    for key in ("serial", "inverter_serial", "sn"):
        try:
            number = int(blob.get(key) or 0)
        except (TypeError, ValueError):
            number = 0
        if number:
            return number
    return 0


def _blank_config_entries() -> Dict[str, Any]:
    return {
        "version": 1,
        "minor_version": 5,
        "key": "core.config_entries",
        "data": {"entries": []},
    }


def _ha_entry_ids_for_serial(serial: int) -> List[str]:
    """Config-Entry-IDs, deren Gerät diese Logger-Seriennummer trägt."""
    try:
        serial_num = int(serial or 0)
    except (TypeError, ValueError):
        serial_num = 0
    if not serial_num:
        return []
    path = _ha_device_registry_path()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    devices = raw.get("data", {}).get("devices") if isinstance(raw, dict) else None
    if not isinstance(devices, list):
        return []
    needle = str(serial_num)
    out: List[str] = []
    for device in devices:
        if not isinstance(device, dict):
            continue
        identifiers = device.get("identifiers") or []
        serial_hit = str(device.get("serial_number") or "") == needle or any(
            isinstance(item, list) and len(item) > 1 and item[0] == "solarman" and str(item[1]) == needle
            for item in identifiers
        )
        if not serial_hit:
            continue
        for entry_id in device.get("config_entries") or []:
            text = str(entry_id or "").strip()
            if text and text not in out:
                out.append(text)
    return out


def _solarman_config_entry(host: str, serial: int, lookup_file: str = DE_LOOKUP_FILE) -> Dict[str, Any]:
    now = datetime.now(ZoneInfo("UTC")).isoformat()
    return {
        "created_at": now,
        "data": {
            "host": host,
            "inverter_mb_slaveid": 1,
            "lookup_file": lookup_file,
            "port": 8899,
            "serial": int(serial),
        },
        "disabled_by": None,
        "discovery_keys": {},
        "domain": "solarman",
        "entry_id": _new_ha_entry_id(),
        "minor_version": 0,
        "modified_at": now,
        "options": {
            "host": host,
            "lookup_file": lookup_file,
            "port": 8899,
        },
        "pref_disable_new_entities": False,
        "pref_disable_polling": False,
        "source": "user",
        "subentries": [],
        "title": DE_INVERTER_LABEL,
        "unique_id": None,
        "version": 2,
    }


def _ha_entry_ids_for_mac(mac: str) -> List[str]:
    """Config-Entry-IDs aus der Geräte-Registry, die zu dieser Logger-MAC gehören."""
    mac_text = _format_mac(mac)
    if not mac_text:
        return []
    path = _ha_device_registry_path()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    devices = raw.get("data", {}).get("devices") if isinstance(raw, dict) else None
    if not isinstance(devices, list):
        return []
    out: List[str] = []
    for device in devices:
        if not isinstance(device, dict):
            continue
        connections = device.get("connections") or []
        has_mac = any(
            isinstance(item, list) and len(item) > 1 and item[0] == "mac" and _format_mac(item[1]) == mac_text
            for item in connections
        )
        if not has_mac:
            continue
        for entry_id in device.get("config_entries") or []:
            text = str(entry_id or "").strip()
            if text and text not in out:
                out.append(text)
    return out


def sync_logger_to_ha(ip: str, mac: str, serial: int = 0) -> Dict[str, Any]:
    """Logger-IP und MAC in Home-Assistant Config/Device-Registry nachziehen."""
    host = _host(ip)
    mac_text = _format_mac(mac)
    result = {
        "ok": False,
        "config_updated": False,
        "device_updated": False,
        "ha_restarted": False,
        "message": "",
    }
    if not host or not mac_text:
        result["message"] = "IP oder MAC fehlt."
        return result
    try:
        serial_num = int(serial or 0)
    except (TypeError, ValueError):
        serial_num = 0

    config_path = _ha_config_entries_path()
    device_path = _ha_device_registry_path()
    serial_entry_ids = set(_ha_entry_ids_for_serial(serial_num))
    touched_entries: List[str] = []
    matched_entries = 0
    created_entry = False

    if config_path.is_file():
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = None
    else:
        raw = _blank_config_entries()
    entries = raw.get("data", {}).get("entries") if isinstance(raw, dict) else None
    if isinstance(raw, dict) and isinstance(entries, list):
        changed = False
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("domain") != "solarman":
                continue
            entry_id = str(entry.get("entry_id") or "")
            old_serial = _entry_serial(entry)
            match = bool(serial_num) and (
                entry_id in serial_entry_ids or (old_serial and old_serial == serial_num)
            )
            if not match:
                continue
            matched_entries += 1
            data = entry.setdefault("data", {})
            options = entry.setdefault("options", {})
            if not isinstance(data, dict):
                entry["data"] = {}
                data = entry["data"]
            if not isinstance(options, dict):
                entry["options"] = {}
                options = entry["options"]
            if data.get("host") != host:
                data["host"] = host
                changed = True
            if options.get("host") != host:
                options["host"] = host
                changed = True
            if serial_num and data.get("serial") != serial_num:
                data["serial"] = serial_num
                changed = True
            if data.get("port") in (None, "", 0):
                data["port"] = 8899
                changed = True
            touched_entries.append(entry_id)
        if matched_entries < 1 and serial_num:
            entries.append(_solarman_config_entry(host, serial_num))
            matched_entries = 1
            created_entry = True
            changed = True
        if changed:
            _atomic_json_write(config_path, raw)
            result["config_updated"] = True
        result["matched_entries"] = matched_entries
        result["created"] = created_entry

    if device_path.is_file():
        try:
            raw = json.loads(device_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = None
        devices = raw.get("data", {}).get("devices") if isinstance(raw, dict) else None
        if isinstance(devices, list):
            changed = False
            for device in devices:
                if not isinstance(device, dict):
                    continue
                identifiers = device.get("identifiers") or []
                solarman = any(
                    isinstance(item, list) and item and item[0] == "solarman" for item in identifiers
                )
                if not solarman:
                    continue
                config_ids = [str(item) for item in (device.get("config_entries") or [])]
                connections = device.get("connections") if isinstance(device.get("connections"), list) else []
                has_mac = any(
                    isinstance(item, list) and len(item) > 1 and item[0] == "mac" and _format_mac(item[1]) == mac_text
                    for item in connections
                )
                text = " ".join(
                    str(device.get(key) or "")
                    for key in ("name", "name_by_user", "configuration_url", "serial_number")
                )
                linked = any(item and item in config_ids for item in touched_entries)
                serial_hit = serial_num and (
                    str(serial_num) in text
                    or any(
                        isinstance(item, list) and len(item) > 1 and str(item[1]) == str(serial_num)
                        for item in identifiers
                    )
                )
                host_hit = host and host in text
                if not (has_mac or linked or serial_hit or host_hit):
                    continue
                if not isinstance(device.get("connections"), list):
                    device["connections"] = []
                    connections = device["connections"]
                mac_conn = ["mac", mac_text]
                if mac_conn not in connections:
                    connections[:] = [
                        item for item in connections
                        if not (isinstance(item, list) and item and item[0] == "mac")
                    ]
                    connections.append(mac_conn)
                    changed = True
                if serial_num and str(device.get("serial_number") or "") != str(serial_num):
                    device["serial_number"] = str(serial_num)
                    changed = True
                if serial_num:
                    serial_id = ["solarman", str(serial_num)]
                    if isinstance(identifiers, list) and serial_id not in identifiers:
                        identifiers.append(serial_id)
                        device["identifiers"] = identifiers
                        changed = True
                new_url = f"http://{host}/config_hide.html"
                if device.get("configuration_url") != new_url:
                    device["configuration_url"] = new_url
                    changed = True
                if str(device.get("name") or "").startswith("192.168.") and device.get("name") != host:
                    device["name"] = host
                    changed = True
            if changed:
                _atomic_json_write(device_path, raw)
                result["device_updated"] = True

    if result["config_updated"]:
        result["ha_restarted"] = _restart_home_assistant()

    result["ip"] = host
    result["mac"] = mac_text
    result["serial"] = serial_num
    result["matched_entries"] = matched_entries
    if matched_entries < 1:
        result["ok"] = False
        result["message"] = "Home Assistant: Seriennummer fehlt, Solarman-Eintrag nicht angelegt."
        return result
    result["ok"] = True
    parts = []
    if result.get("created"):
        parts.append("Eintrag angelegt")
    elif result["config_updated"]:
        parts.append("HA-Config")
    if result["device_updated"]:
        parts.append("Geräte-Registry")
    if result["ha_restarted"]:
        parts.append("HA neu gestartet")
    result["message"] = (
        "Home Assistant aktualisiert (" + ", ".join(parts) + ")."
        if parts
        else "Home Assistant war schon aktuell."
    )
    return result


def _entry_host(entry: Dict[str, Any]) -> str:
    blob = _entry_blob(entry)
    return _host(blob.get("host") or blob.get("ip") or blob.get("inverter_host"))


def _replace_device_serial(device: Dict[str, Any], old_serial: int, new_serial: int) -> bool:
    """Alte Solarman-Seriennummer am Gerät durch die Logger-Nummer ersetzen."""
    changed = False
    if str(device.get("serial_number") or "") == str(old_serial):
        device["serial_number"] = str(new_serial)
        changed = True
    identifiers = device.get("identifiers")
    if not isinstance(identifiers, list):
        return changed
    new_id = ["solarman", str(new_serial)]
    rewritten: List[Any] = []
    replaced = False
    for item in identifiers:
        if (
            isinstance(item, list)
            and len(item) > 1
            and item[0] == "solarman"
            and str(item[1]) == str(old_serial)
        ):
            if new_id not in rewritten:
                rewritten.append(new_id)
            replaced = True
            changed = True
            continue
        rewritten.append(item)
    if replaced:
        device["identifiers"] = rewritten
    return changed


def adopt_stale_solarman_serials() -> Dict[str, Any]:
    """Bestehende Solarman-Einträge auf die Seriennummer aus _serial_for_logger setzen.

    Legt keine Einträge an. Home Assistant wird nicht abgeschaltet; nach einer
    Änderung lädt derselbe Neustart wie beim bisherigen Abgleich die Config neu.
    """
    result: Dict[str, Any] = {
        "done": False,
        "changed": False,
        "updated": [],
        "ha_restarted": False,
        "message": "",
    }
    config_path = _ha_config_entries_path()
    if not config_path.is_file():
        result["message"] = "Home-Assistant-Config fehlt."
        return result
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        result["message"] = f"Home-Assistant-Config nicht lesbar ({exc})."
        return result
    entries = raw.get("data", {}).get("entries") if isinstance(raw, dict) else None
    if not isinstance(raw, dict) or not isinstance(entries, list):
        result["message"] = "Home-Assistant-Config ohne Einträge."
        return result

    settings = load_settings()
    pending: List[tuple] = []
    unresolved = False
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("domain") != "solarman":
            continue
        old_serial = _entry_serial(entry)
        if not old_serial:
            continue
        host = _entry_host(entry)
        if not host:
            unresolved = True
            continue
        correct = _serial_for_logger(host, 0, settings, refresh=True)
        if not correct:
            unresolved = True
            continue
        if int(correct) == int(old_serial):
            continue
        pending.append((entry, host, int(old_serial), int(correct)))

    if pending:
        device_path = _ha_device_registry_path()
        devices = None
        device_raw = None
        if device_path.is_file():
            try:
                device_raw = json.loads(device_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                device_raw = None
            if isinstance(device_raw, dict):
                devices = device_raw.get("data", {}).get("devices")
        device_changed = False
        for entry, host, old_serial, correct in pending:
            data = entry.get("data")
            if not isinstance(data, dict):
                entry["data"] = {}
                data = entry["data"]
            data["serial"] = correct
            options = entry.get("options")
            if isinstance(options, dict) and "serial" in options:
                options["serial"] = correct
            entry_id = str(entry.get("entry_id") or "")
            if isinstance(devices, list) and entry_id:
                for device in devices:
                    if not isinstance(device, dict):
                        continue
                    linked = entry_id in [str(item) for item in (device.get("config_entries") or [])]
                    if linked and _replace_device_serial(device, old_serial, correct):
                        device_changed = True
            result["updated"].append(
                {"entry_id": entry_id, "host": host, "old_serial": old_serial, "serial": correct}
            )
        _atomic_json_write(config_path, raw)
        if device_changed and isinstance(device_raw, dict):
            _atomic_json_write(device_path, device_raw)
        result["changed"] = True
        result["ha_restarted"] = _restart_home_assistant()
        shown = ", ".join(
            f"{item['old_serial']} → {item['serial']} ({item['host']})" for item in result["updated"]
        )
        result["message"] = f"Solarman-Seriennummer übernommen: {shown}."

    result["done"] = not unresolved
    if not result["message"]:
        result["message"] = (
            "Solarman-Seriennummer noch nicht vom Logger lesbar."
            if unresolved
            else "Solarman-Seriennummern stimmen schon."
        )
    return result


def _restart_home_assistant() -> bool:
    """HA neu laden, damit geänderte Logger-IP aus der Config greift."""
    try:
        import subprocess

        env = dict(**{k: v for k, v in __import__("os").environ.items()})
        uid = __import__("os").getuid()
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
        proc = subprocess.run(
            ["systemctl", "--user", "restart", "home-assistant.service"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def track_logger(host: Optional[str] = None, persist: bool = True) -> Dict[str, Any]:
    """Eingetragene IP bestätigen, dann MAC und IP ins Programm und nach Home Assistant schreiben."""
    settings = load_settings()
    target = _host(host) or _host(settings.get("logger_ip")) or _host(settings.get("modbus_host"))
    if not target:
        return {"ok": False, "message": "Keine IP eingetragen.", "mac": "", "ip": ""}
    found = _confirm_logger_at_ip(target)
    if not found:
        return {
            "ok": False,
            "message": f"An {target} konnte keine MAC bestätigt werden. Es wurde nichts gespeichert.",
            "mac": "",
            "ip": target,
        }
    ha = sync_logger_to_ha(found["ip"], found["mac"], int(found.get("serial") or settings.get("logger_serial") or 0))
    if not ha.get("ok"):
        return {
            "ok": False,
            "message": ha.get("message") or "Home Assistant hat MAC und IP nicht übernommen.",
            "mac": found["mac"],
            "ip": found["ip"],
            "ha": ha,
        }
    previous = {
        "ip": _host(settings.get("logger_ip") or settings.get("modbus_host")),
        "mac": _format_mac(settings.get("logger_mac")),
        "serial": int(settings.get("logger_serial") or 0),
    }
    changed = (
        previous["ip"] != found["ip"]
        or previous["mac"] != found["mac"]
        or (int(found["serial"]) and previous["serial"] != int(found["serial"]))
    )
    settings["logger_tracked_at"] = datetime.now(TZ).isoformat(timespec="seconds")
    _sync_control_logger(
        settings,
        found["ip"],
        found["mac"],
        int(found["serial"] or 0),
        settings["logger_tracked_at"],
    )
    if int(settings.get("modbus_port") or 0) in (0, 502) and _family(str(settings.get("inverter") or "")) == "deye":
        settings["modbus_port"] = 8899
    if persist:
        _persist_settings(settings)
    read_note = ""
    if _should_autocapture(previous["serial"], int(settings.get("logger_serial") or 0), settings):
        read = capture_install_from_inverter()
        read_note = " " + str(read.get("message") or "")
    return {
        "ok": True,
        "changed": changed,
        "ip": found["ip"],
        "mac": found["mac"],
        "serial": int(settings.get("logger_serial") or 0),
        "port": 8899,
        "tracked_at": settings["logger_tracked_at"],
        "interval_sec": LOGGER_TRACK_GAP_SEC,
        "ha": ha,
        "message": (
            f"Logger {found['ip']} · MAC {found['mac']}"
            + (" · aktualisiert" if changed else " · unverändert")
            + f". {ha.get('message') or ''}"
            + read_note
        ).strip(),
    }


# Nicht für die Anzeige. Ladestand, Batterie, Netz und PV kommen nur aus Home Assistant.
# 0x00BA–0x00BD sind Sollwerte, keine Messung, und werden nicht gelesen.
REG_BATTERY_SOC = 0x00B8
REG_BATTERY_POWER = 0x00BE
REG_GRID_POWER = 0x00A9
_last_discovery: List[Dict[str, Any]] = []


def _normalize_tracked_inverter(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    mac = _format_mac(raw.get("mac"))
    if not mac:
        return None
    try:
        serial = int(raw.get("serial") or 0)
    except (TypeError, ValueError):
        serial = 0
    try:
        pv_kw = float(raw["pv_kw"]) if raw.get("pv_kw") not in (None, "") else None
    except (TypeError, ValueError):
        pv_kw = None
    return {
        "id": str(raw.get("id") or ("wr" + mac.replace(":", ""))),
        "name": str(raw.get("name") or "Wechselrichter").strip() or "Wechselrichter",
        "mac": mac,
        "serial": serial,
        "ip": _host(raw.get("ip")),
        "port": 8899,
        "unit": _unit(raw.get("unit") or 1),
        "role": "erzeugung",
        "control": bool(raw.get("control")),
        "flow_field_id": str(raw.get("flow_field_id") or ""),
        "tracked_at": str(raw.get("tracked_at") or ""),
        "pv_kw": pv_kw,
    }


def _seed_control_inverter(items: List[Dict[str, Any]], settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Bekannten Steuer-Logger in die Liste nehmen, ohne einen zweiten Erzeugungs-Punkt."""
    if settings.get("control_tracking_removed"):
        return items
    mac = _format_mac(settings.get("logger_mac"))
    if not mac:
        return items
    if any(item["mac"] == mac for item in items):
        for item in items:
            if item["mac"] == mac:
                item["control"] = True
                if not item.get("ip"):
                    item["ip"] = _host(settings.get("logger_ip") or settings.get("modbus_host"))
                if not item.get("serial"):
                    item["serial"] = int(settings.get("logger_serial") or 0)
                if not item.get("tracked_at"):
                    item["tracked_at"] = str(settings.get("logger_tracked_at") or "")
        return items
    items.insert(0, {
        "id": "control",
        "name": "Steuer-Logger",
        "mac": mac,
        "serial": int(settings.get("logger_serial") or 0),
        "ip": _host(settings.get("logger_ip") or settings.get("modbus_host")),
        "port": 8899,
        "unit": _unit(settings.get("modbus_unit") or 1),
        "role": "erzeugung",
        "control": True,
        "flow_field_id": "",
        "tracked_at": str(settings.get("logger_tracked_at") or ""),
        "pv_kw": None,
    })
    return items


def _normalize_tracked_inverters(raw: Any, settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen: set = set()
    if isinstance(raw, list):
        for entry in raw:
            item = _normalize_tracked_inverter(entry)
            if not item or item["mac"] in seen:
                continue
            seen.add(item["mac"])
            items.append(item)
    return _seed_control_inverter(items, settings)


def annotate_discovery(
    found: List[Dict[str, Any]],
    tracked: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Scan-Ergebnis mit Markierung, ob die MAC schon gespeichert ist."""
    known = {_format_mac(item.get("mac")) for item in tracked}
    out: List[Dict[str, Any]] = []
    for item in found:
        mac = _format_mac(item.get("mac"))
        if not mac:
            continue
        out.append({
            "ip": _host(item.get("ip")),
            "mac": mac,
            "serial": int(item.get("serial") or 0),
            "port": 8899,
            "tracked": mac in known,
        })
    return out


def _attach_flow_field(name: str, field_id: str) -> bool:
    """Eigenen Stromfluss-Punkt mit Rolle Erzeugung anlegen. False, wenn kein Platz frei ist."""
    from dashboard_config import load_config, next_free_flow_slot, save_config

    cfg = load_config()
    fields = list(cfg.get("custom_flow_fields") or [])
    if any(str(field.get("id")) == field_id for field in fields):
        return True
    slot = next_free_flow_slot(cfg)
    if slot is None:
        return False
    fields.append({
        "id": field_id,
        "name": name,
        "icon": "☀️",
        "enabled": True,
        "sensors": [],
        "slot": slot,
        "role": "erzeugung",
    })
    cfg["custom_flow_fields"] = fields
    save_config(cfg)
    return True


def _detach_flow_field(field_id: str) -> None:
    if not field_id:
        return
    from dashboard_config import load_config, save_config

    cfg = load_config()
    fields = [
        field for field in (cfg.get("custom_flow_fields") or [])
        if str(field.get("id")) != field_id
    ]
    if len(fields) == len(cfg.get("custom_flow_fields") or []):
        return
    cfg["custom_flow_fields"] = fields
    save_config(cfg)


def scan_inverters() -> Dict[str, Any]:
    """LAN-Scan aller Solarman-Logger. Legt nichts an und schreibt nicht nach Home Assistant."""
    global _last_discovery
    found = discover_loggers()
    settings = load_settings()
    annotated = annotate_discovery(found, settings.get("tracked_inverters") or [])
    _last_discovery = annotated
    return {
        "ok": True,
        "found": annotated,
        "message": (
            f"{len(annotated)} Logger gefunden."
            if annotated
            else "Kein Solarman-Logger im Netz gefunden."
        ),
    }


def _usable_discovered_loggers(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Discovery-Antworten mit IP, MAC und Seriennummer."""
    usable: List[Dict[str, Any]] = []
    for item in items:
        ip = _host(item.get("ip"))
        mac = _format_mac(item.get("mac"))
        try:
            serial = int(item.get("serial") or 0)
        except (TypeError, ValueError):
            serial = 0
        if ip and mac and serial:
            usable.append({"ip": ip, "mac": mac, "serial": serial, "port": 8899})
    return usable


def scan_network_for_inverter(inverter_id: str = "") -> Dict[str, Any]:
    """Netz nach einem DE-Wechselrichter absuchen und IP, MAC und Seriennummer speichern."""
    chosen = str(inverter_id or DE_INVERTER_ID).strip() or DE_INVERTER_ID
    if chosen not in INVERTERS or _family(chosen) != "deye":
        return {
            "ok": False,
            "found": [],
            "message": "Dieser Wechselrichtertyp kann noch nicht gescannt werden.",
        }
    try:
        found = _usable_discovered_loggers(discover_loggers())
    except OSError as exc:
        return {"ok": False, "found": [], "message": f"Netzwerksuche fehlgeschlagen ({exc})."}
    settings = load_settings()
    try:
        known_serial = int(settings.get("logger_serial") or 0)
    except (TypeError, ValueError):
        known_serial = 0
    picked: Optional[Dict[str, Any]] = None
    if len(found) == 1:
        picked = found[0]
    elif known_serial:
        hits = [item for item in found if item["serial"] == known_serial]
        if len(hits) == 1:
            picked = hits[0]
    if picked is None:
        if not found:
            return {"ok": False, "found": [], "message": "Kein DE-Wechselrichter im Netz gefunden."}
        return {
            "ok": False,
            "found": found,
            "message": (
                f"{len(found)} Wechselrichter gefunden, keine eindeutige Seriennummer. "
                "Es wurde nichts gespeichert."
            ),
        }
    now = datetime.now(TZ).isoformat(timespec="seconds")
    settings["inverter"] = DE_INVERTER_ID
    tracked = list(settings.get("tracked_inverters") or [])
    if not any(item.get("control") for item in tracked):
        tracked.append({
            "id": "control",
            "name": DE_INVERTER_LABEL,
            "mac": picked["mac"],
            "serial": picked["serial"],
            "ip": picked["ip"],
            "port": 8899,
            "unit": 1,
            "role": "erzeugung",
            "control": True,
            "flow_field_id": "",
            "tracked_at": now,
            "pv_kw": None,
        })
        settings["tracked_inverters"] = tracked
    _sync_control_logger(settings, picked["ip"], picked["mac"], picked["serial"], now)
    settings["logger_last_known_ip"] = picked["ip"]
    if int(settings.get("modbus_port") or 0) in (0, 502):
        settings["modbus_port"] = 8899
    try:
        _persist_settings(settings)
    except OSError as exc:
        return {
            "ok": False,
            "found": found,
            "ip": picked["ip"],
            "mac": picked["mac"],
            "serial": picked["serial"],
            "message": f"Wechselrichter gefunden, Speichern fehlgeschlagen ({exc}).",
        }
    return {
        "ok": True,
        "ip": picked["ip"],
        "mac": picked["mac"],
        "serial": picked["serial"],
        "inverter": DE_INVERTER_ID,
        "found": found,
        "message": (
            f"DE-Wechselrichter gespeichert. "
            f"IP {picked['ip']} · MAC {picked['mac']} · Seriennummer {picked['serial']}."
        ),
    }


def _adopt_confirmed_logger(
    settings: Dict[str, Any],
    found: Dict[str, Any],
    name: str = "",
    serial_hint: int = 0,
) -> Dict[str, Any]:
    """Bestätigte MAC und IP ins Programm und nach Home Assistant. Vorher nichts schreiben."""
    ip = _host(found.get("ip"))
    mac_text = _format_mac(found.get("mac"))
    if not ip or not mac_text:
        return {"ok": False, "message": "MAC oder IP fehlt. Es wurde nichts gespeichert."}
    try:
        serial_num = int(serial_hint or found.get("serial") or 0)
    except (TypeError, ValueError):
        serial_num = 0
    ha = sync_logger_to_ha(ip, mac_text, serial_num or int(settings.get("logger_serial") or 0))
    if not ha.get("ok"):
        return {
            "ok": False,
            "message": ha.get("message") or "Home Assistant hat MAC und IP nicht übernommen.",
            "ha": ha,
        }
    now = datetime.now(TZ).isoformat(timespec="seconds")
    items: List[Dict[str, Any]] = []
    kept: Optional[Dict[str, Any]] = None
    for item in settings.get("tracked_inverters") or []:
        same = _format_mac(item.get("mac")) == mac_text
        if item.get("control") or same:
            if kept is None:
                kept = item
            continue
        item["control"] = False
        items.append(item)
    if kept is None:
        kept = {
            "id": "control",
            "name": "Steuer-Logger",
            "port": 8899,
            "unit": 1,
            "role": "erzeugung",
            "flow_field_id": "",
            "pv_kw": None,
        }
    kept.update(
        {
            "id": "control",
            "name": "Steuer-Logger" if not str(name or "").strip() else str(name).strip(),
            "mac": mac_text,
            "ip": ip,
            "port": 8899,
            "unit": 1,
            "control": True,
            "tracked_at": now,
            "serial": serial_num or int(kept.get("serial") or settings.get("logger_serial") or 0),
        }
    )
    items.insert(0, kept)
    settings["tracked_inverters"] = items
    settings["logger_mac"] = mac_text
    settings["logger_ip"] = ip
    settings["modbus_host"] = ip
    settings["logger_tracked_at"] = now
    settings["control_tracking_removed"] = False
    if serial_num:
        settings["logger_serial"] = serial_num
    elif kept.get("serial"):
        settings["logger_serial"] = int(kept["serial"])
    _persist_settings(settings)
    return {
        "ok": True,
        "inverter": kept,
        "ha": ha,
        "message": f"Logger {ip} · MAC {mac_text}. {ha.get('message') or ''}".strip(),
    }


def add_tracked_inverter(mac: str, name: str = "", serial: int = 0, host: str = "") -> Dict[str, Any]:
    """Wechselrichter speichern. Eine eingetragene IP ist die Quelle, die MAC wird daran bestätigt."""
    settings = load_settings()
    previous_serial = int(settings.get("logger_serial") or 0)
    mac_text = _format_mac(mac)
    ip = _host(host)
    if not mac_text and ip:
        found = _confirm_logger_at_ip(ip)
        if not found:
            return {
                "ok": False,
                "message": "An dieser IP konnte keine MAC bestätigt werden. Es wurde nichts gespeichert.",
            }
        try:
            serial_hint = int(serial or found.get("serial") or 0)
        except (TypeError, ValueError):
            serial_hint = 0
        return _adopt_confirmed_logger(settings, found, name, serial_hint)
    if not mac_text:
        return {"ok": False, "message": "MAC-Adresse fehlt."}
    for item in settings.get("tracked_inverters") or []:
        if item["mac"] == mac_text:
            return {"ok": True, "already": True, "message": "Dieser Wechselrichter ist schon gespeichert.", "inverter": item}
    try:
        serial_num = int(serial or 0)
    except (TypeError, ValueError):
        serial_num = 0
    if not ip:
        for item in _last_discovery:
            if _format_mac(item.get("mac")) == mac_text:
                ip = _host(item.get("ip"))
                if not serial_num:
                    serial_num = int(item.get("serial") or 0)
    if (not serial_num or not ip) and not _host(host):
        found = discover_logger(ip, mac=mac_text)
        if found:
            ip = ip or found["ip"]
            serial_num = serial_num or int(found.get("serial") or 0)
    if not serial_num:
        return {
            "ok": False,
            "need_serial": True,
            "message": "Seriennummer vom Scan fehlt. Bitte die Logger-Seriennummer eingeben.",
        }
    label = str(name or "").strip() or f"Wechselrichter {ip or mac_text}"
    control = bool(settings.get("logger_mac")) and mac_text == _format_mac(settings.get("logger_mac"))
    if not settings.get("logger_mac") and not any(item.get("control") for item in settings.get("tracked_inverters") or []):
        control = mac_text == DEFAULT_LOGGER_MAC or not settings.get("tracked_inverters")
    flow_field_id = ""
    if not control:
        flow_field_id = "wr" + mac_text.replace(":", "")
        if not _attach_flow_field(label, flow_field_id):
            return {
                "ok": False,
                "message": "Kein freier Platz im Stromfluss. Bitte zuerst ein Feld entfernen.",
            }
    entry = {
        "id": "control" if control else flow_field_id,
        "name": "Steuer-Logger" if control else label,
        "mac": mac_text,
        "serial": serial_num,
        "ip": ip,
        "port": 8899,
        "unit": 1,
        "role": "erzeugung",
        "control": control,
        "flow_field_id": flow_field_id,
        "tracked_at": datetime.now(TZ).isoformat(timespec="seconds"),
        "pv_kw": None,
    }
    settings["tracked_inverters"] = list(settings.get("tracked_inverters") or []) + [entry]
    if control:
        settings["logger_mac"] = mac_text
        settings["logger_serial"] = serial_num
        settings["logger_ip"] = ip or settings.get("logger_ip")
        settings["logger_tracked_at"] = entry["tracked_at"]
        settings["control_tracking_removed"] = False
        if ip:
            settings["modbus_host"] = ip
    _persist_settings(settings)
    message = (
        "Steuer-Logger gespeichert. Die Erzeugung bleibt am bestehenden PV-Punkt, BMS-Schreiben ebenfalls."
        if control
        else f"{label} hinzugefügt. MAC wird stündlich weiterverfolgt, Rolle Erzeugung."
    )
    if control and _should_autocapture(previous_serial, serial_num, settings):
        read = capture_install_from_inverter()
        note = str(read.get("message") or "").strip()
        if note:
            message = f"{message} {note}"
    return {"ok": True, "inverter": entry, "message": message}


def delete_tracked_inverter(mac: str, confirm_control: bool = False) -> Dict[str, Any]:
    """Tracking beenden. Der Steuer-Logger braucht eine ausdrückliche Bestätigung."""
    settings = load_settings()
    mac_text = _format_mac(mac)
    items = list(settings.get("tracked_inverters") or [])
    target = next((item for item in items if item["mac"] == mac_text), None)
    if not target:
        return {"ok": False, "message": "Wechselrichter nicht in der Liste."}
    if target.get("control") and not confirm_control:
        return {
            "ok": False,
            "needs_confirm": True,
            "message": (
                "Das ist der Steuer-Logger fürs BMS-Schreiben. "
                "Löschen stoppt nur das MAC-Tracking. Die letzte IP bleibt fürs Schreiben erhalten."
            ),
        }
    settings["tracked_inverters"] = [item for item in items if item["mac"] != mac_text]
    if target.get("flow_field_id"):
        _detach_flow_field(str(target["flow_field_id"]))
    if target.get("control"):
        settings["control_tracking_removed"] = True
    _persist_settings(settings)
    return {"ok": True, "message": f"{target.get('name') or mac_text} entfernt. Tracking gestoppt."}


def _signed16(raw: int) -> int:
    value = int(raw) & 0xFFFF
    return value - 0x10000 if value >= 0x8000 else value


def _empty_logger_powers() -> Dict[str, Optional[float]]:
    return {"soc_percent": None, "battery_kw": None, "grid_kw": None, "pv_kw": None}


# Anzeige-Felder. Nur die zugeordneten Home-Assistant-Sensoren, nie Modbus.
_HA_DISPLAY_FIELDS = (
    ("soc_percent", "battery_soc"),
    ("battery_kw", "battery_power"),
    ("grid_kw", "kelag"),
    ("pv_kw", "pv"),
)


def read_control_logger_powers() -> Dict[str, Optional[float]]:
    """Ladestand, Batterie, Netz und PV aus der letzten direkten Lesung."""
    try:
        from bms_handoff import direct_is_fresh, last_direct
    except Exception:
        return _empty_logger_powers()
    sample = last_direct()
    if not direct_is_fresh(sample):
        return _empty_logger_powers()
    out = _empty_logger_powers()
    for key, _field_name in _HA_DISPLAY_FIELDS:
        value = sample.get(key)
        out[key] = None if value is None else float(value)
    return out


def extra_inverter_flow_values() -> List[Dict[str, Any]]:
    """Keine Modbus-PV mehr im Stromfluss.

    Ein weiterer Wechselrichter erscheint nur, wenn sein HA-Sensor am
    zugehörigen Stromfluss-Feld hängt. Solarman-Register werden hier nicht gelesen.
    """
    return []


def _sync_control_logger(
    settings: Dict[str, Any],
    ip: str,
    mac: str,
    serial: int,
    tracked_at: str,
) -> None:
    """Gefundene Logger-Adresse in Einstellungen und Steuer-Eintrag schreiben.

    Der stündliche Refresh liest den Steuer-Eintrag. Bleibt dort die alte IP,
    überschreibt er die gerade gefundene Adresse wieder.
    """
    host = _host(ip)
    mac_text = _format_mac(mac)
    if host:
        settings["logger_ip"] = host
        settings["modbus_host"] = host
    if mac_text:
        settings["logger_mac"] = mac_text
    if serial:
        settings["logger_serial"] = int(serial)
    if tracked_at:
        settings["logger_tracked_at"] = tracked_at
    for item in settings.get("tracked_inverters") or []:
        if not item.get("control"):
            continue
        if host:
            item["ip"] = host
        if mac_text:
            item["mac"] = mac_text
        if serial:
            item["serial"] = int(serial)
        if tracked_at:
            item["tracked_at"] = tracked_at
        return


def refresh_tracked_inverters() -> Dict[str, Any]:
    """Gespeicherte Seriennummer neu suchen und die IP nachziehen."""
    settings = load_settings()
    found_by_mac: Dict[str, Dict[str, Any]] = {}
    found_by_serial: Dict[int, Dict[str, Any]] = {}
    for raw in discover_loggers(timeout=2.0):
        mac = _format_mac(raw.get("mac"))
        if not mac:
            continue
        record = dict(raw)
        record["mac"] = mac
        found_by_mac[mac] = record
        try:
            serial = int(raw.get("serial") or 0)
        except (TypeError, ValueError):
            serial = 0
        if serial:
            found_by_serial[serial] = record
    changed_control = False
    missing: List[str] = []
    previous_control_ip = ""
    now = datetime.now(TZ).isoformat(timespec="seconds")
    for item in settings.get("tracked_inverters") or []:
        try:
            wanted_serial = int(item.get("serial") or 0)
        except (TypeError, ValueError):
            wanted_serial = 0
        match = found_by_serial.get(wanted_serial) if wanted_serial else None
        if not match:
            match = found_by_mac.get(_format_mac(item.get("mac")))
        if not match:
            match = discover_logger(item.get("ip") or "", mac=item["mac"], timeout=1.0)
        if not match:
            # Nicht gefunden: alte IP behalten und nicht als frisch getrackt markieren.
            missing.append(str(item.get("mac") or ""))
            continue
        matched_mac = _format_mac(match.get("mac")) or _format_mac(item.get("mac"))
        if matched_mac:
            item["mac"] = matched_mac
        if match["ip"] and match["ip"] != item.get("ip"):
            if item.get("control"):
                previous_control_ip = str(item.get("ip") or "")
                changed_control = True
            item["ip"] = match["ip"]
        if int(match.get("serial") or 0):
            item["serial"] = int(match["serial"])
        item["tracked_at"] = now
        if item.get("control"):
            _sync_control_logger(
                settings,
                item.get("ip") or "",
                item["mac"],
                int(item.get("serial") or settings.get("logger_serial") or 0),
                now,
            )
    ha = {"ok": True, "message": "Kein neuer Home-Assistant-Eintrag."}
    if changed_control:
        control = next((item for item in settings["tracked_inverters"] if item.get("control")), None)
        if control:
            ha = sync_logger_to_ha(control["ip"], control["mac"], int(control.get("serial") or 0))
            if not ha.get("ok") and previous_control_ip:
                control["ip"] = previous_control_ip
                settings["logger_ip"] = previous_control_ip
                settings["modbus_host"] = previous_control_ip
                changed_control = False
    _persist_settings(settings)
    control_missing = any(
        item.get("control") and str(item.get("mac") or "") in missing
        for item in (settings.get("tracked_inverters") or [])
    )
    return {
        "ok": bool(ha.get("ok")) and not control_missing,
        "changed_control": changed_control,
        "missing": missing,
        "ha": ha,
        "count": len(settings.get("tracked_inverters") or []),
    }


_INVERTER_HINTS = (
    "solarman", "fronius", "deye", "growatt", "huawei", "goodwe", "solaredge",
    "sma", "sofar", "sungrow", "solax", "kostal", "enphase", "foxess", "solis",
    "ginlong", "hoymiles", "alphaess", "saj", "victron",
)


def _family(inverter_id: str) -> str:
    text = (inverter_id or "").lower()
    if text.startswith("deye"):
        return "deye"
    if text.startswith("fronius"):
        return "fronius"
    return text.split("_", 1)[0]


def _entry_blob(entry: Dict[str, Any]) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    for key in ("data", "options"):
        raw = entry.get(key)
        if isinstance(raw, dict):
            merged.update(raw)
    return merged


def _looks_like_inverter(entry: Dict[str, Any], blob: Dict[str, Any]) -> bool:
    domain = str(entry.get("domain") or "").lower()
    title = str(entry.get("title") or "").lower()
    lookup = str(blob.get("lookup_file") or "").lower()
    haystack = " ".join((domain, title, lookup))
    if any(hint in haystack for hint in _INVERTER_HINTS):
        return True
    return "inverter" in haystack or "wechselrichter" in haystack


def _entry_endpoint(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    blob = _entry_blob(entry)
    host = _host(blob.get("host") or blob.get("ip") or blob.get("inverter_host"))
    if not host or not _looks_like_inverter(entry, blob):
        return None
    port_raw = blob.get("port", blob.get("inverter_port"))
    port = _port(port_raw) if port_raw not in (None, "") else 502
    unit_raw = blob.get("mb_slave_id", blob.get("inverter_mb_slaveid", blob.get("slave", 1)))
    lookup = str(blob.get("lookup_file") or "")
    modified = str(entry.get("modified_at") or entry.get("created_at") or "")
    try:
        serial = int(blob.get("serial") or 0)
    except (TypeError, ValueError):
        serial = 0
    return {
        "entry_id": str(entry.get("entry_id") or host),
        "host": host,
        "port": port,
        "unit": _unit(unit_raw),
        "domain": str(entry.get("domain") or ""),
        "title": str(entry.get("title") or ""),
        "lookup": lookup,
        "modified": modified,
        "serial": serial,
    }


def _ha_endpoints() -> List[Dict[str, Any]]:
    path = _ha_config_entries_path()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    entries = raw.get("data", {}).get("entries") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return []
    found = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        endpoint = _entry_endpoint(entry)
        if endpoint:
            found.append(endpoint)
    return found


def _match_score(endpoint: Dict[str, Any], inverter_id: str) -> int:
    family = _family(inverter_id)
    domain = endpoint["domain"].lower()
    title = endpoint["title"].lower()
    lookup = endpoint["lookup"].lower()
    score = 0
    expected = f"{inverter_id}.yaml" if inverter_id.startswith("deye_") else ""
    if expected and expected in lookup:
        score += 100
    if family and family in domain:
        score += 80
    if family == "deye" and "solarman" in domain:
        score += 70
    if family and family in lookup:
        score += 50
    if family and family in title:
        score += 40
    return score


def resolve_ha_link(inverter_id: str, known_ids: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
    """Adresse aus der Home-Assistant-Konfiguration. Neue Einträge gewinnen."""
    endpoints = _ha_endpoints()
    if not endpoints:
        return None
    known = set(str(item) for item in (known_ids or []))
    fresh = [item for item in endpoints if item["entry_id"] not in known]
    pool = fresh or endpoints
    ranked = sorted(
        pool,
        key=lambda item: (_match_score(item, inverter_id), item["modified"]),
        reverse=True,
    )
    # Ein ganz neuer Wechselrichter ohne Typ-Treffer soll trotzdem übernommen werden.
    if fresh:
        chosen = max(fresh, key=lambda item: item["modified"])
    else:
        best = ranked[0]
        if _match_score(best, inverter_id) <= 0:
            chosen = max(endpoints, key=lambda item: item["modified"])
        else:
            chosen = best
    if not chosen.get("serial"):
        for item in endpoints:
            if item["host"] == chosen["host"] and item.get("serial"):
                chosen["serial"] = item["serial"]
                break
    device = _solarman_device(chosen["host"])
    if device:
        try:
            echoed = int(device.get("serial_number") or 0)
        except (TypeError, ValueError):
            echoed = 0
        if echoed:
            chosen["serial"] = echoed
    source = chosen["title"] or chosen["domain"] or "Home Assistant"
    return {
        "host": chosen["host"],
        "port": chosen["port"],
        "unit": chosen["unit"],
        "serial": int(chosen.get("serial") or 0),
        "domain": chosen["domain"],
        "lookup": chosen.get("lookup") or "",
        "model": str((device or {}).get("model") or ""),
        "device_id": str((device or {}).get("id") or ""),
        "source": source,
        "known_entry_ids": [item["entry_id"] for item in endpoints],
    }


def _solarman_device(host: str) -> Optional[Dict[str, Any]]:
    """Aktives Solarman-Gerät zum Host. Die Seriennummer stammt aus dem Geräteverzeichnis."""
    path = _ha_device_registry_path()
    if not host or not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    devices = raw.get("data", {}).get("devices") if isinstance(raw, dict) else None
    if not isinstance(devices, list):
        return None
    found: Optional[Dict[str, Any]] = None
    for device in devices:
        if not isinstance(device, dict) or device.get("disabled_by"):
            continue
        identifiers = device.get("identifiers") or []
        solarman = any(
            isinstance(item, list) and item and item[0] == "solarman" for item in identifiers
        )
        if not solarman:
            continue
        text = " ".join(
            str(device.get(key) or "")
            for key in ("name", "name_by_user", "configuration_url", "model")
        )
        if host not in text:
            continue
        if found is None or (device.get("serial_number") and not found.get("serial_number")):
            found = device
    return found


# Einmal erkannt, bleibt die Karte auch ohne Home-Assistant-Link auf derselben Adresse.
_known_phase: Optional[str] = None
_PHASE_THREE_TOKENS = ("sg04", "lp3", "sg0", "deye_p3")
# Direkte Solarman-Lesung. Die Phasenerkennung darf nicht nur am HA-Link hängen.
DIRECT_SHADOW_PATH = Path(
    os.environ.get("PIMINER_BMS_SHADOW", "/dev/shm/bms_direct_shadow.json")
)


def _phase_text(link: Optional[Dict[str, Any]]) -> str:
    if not link:
        return ""
    return " ".join(
        str(link.get(key) or "")
        for key in ("name", "name_by_user", "label", "device_name", "device", "lookup", "model")
    ).lower()


def _direct_shadow_sensors() -> List[Dict[str, Any]]:
    """Sensorzeilen aus der direkten Logger-Lesung. Fehlt die Datei, bleibt die Liste leer."""
    path = DIRECT_SHADOW_PATH
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, dict):
        return []
    direct = raw.get("direct") if isinstance(raw.get("direct"), dict) else raw
    sensors = direct.get("sensors") if isinstance(direct, dict) else None
    if not isinstance(sensors, list):
        return []
    return [row for row in sensors if isinstance(row, dict)]


def _phase_marks(names: List[str]) -> tuple:
    """L1/L2/L3 in Sensornamen. Rückgabe: (l1, l2, l3)."""
    seen_l1 = seen_l2 = seen_l3 = False
    for name in names:
        text = f" {str(name or '').lower()} "
        if " l1 " in text:
            seen_l1 = True
        if " l2 " in text:
            seen_l2 = True
        if " l3 " in text:
            seen_l3 = True
    return seen_l1, seen_l2, seen_l3


def _direct_three_phase() -> Optional[bool]:
    """Drehstrom aus der direkten API. None, wenn L1/L2/L3 dort nicht erkennbar sind."""
    names = [str(row.get("name") or "") for row in _direct_shadow_sensors()]
    if not any(name.strip() for name in names):
        return None
    seen_l1, seen_l2, seen_l3 = _phase_marks(names)
    if seen_l2 and seen_l3:
        return True
    if seen_l1 and not seen_l2 and not seen_l3:
        return False
    return None


def _three_phase(link: Optional[Dict[str, Any]]) -> bool:
    """Drehstrom aus HA-Modell, sonst aus der direkten API mit L2 und L3.

    Ein fehlender Solarman-Eintrag in Live-HA kippt die Karte nicht auf einphasig.
    Ein früherer Merker „single“ gilt nicht, sobald die direkte Lesung L2 und L3 zeigt.
    Drehstrom bleibt bei 0x0068, 0x006D und 0x00BF, eine einphasige Karte bei 0x00CE.
    """
    global _known_phase
    direct = _direct_three_phase()
    if direct is True:
        _known_phase = "three"
        return True
    text = _phase_text(link)
    if text.strip():
        three = any(token in text for token in _PHASE_THREE_TOKENS)
        _known_phase = "three" if three else "single"
        return three
    if direct is False:
        _known_phase = "single"
        return False
    if _known_phase == "three":
        return True
    if _known_phase == "single":
        return False
    return False


def _control_item(item: Dict[str, Any], link: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Sollregister für den Netzbezug. deye_hybrid ist Drehstrom: 0x0068, Peak und Import bleiben."""
    del link
    chosen = dict(item)
    if chosen.get("id") not in {"deye_hybrid", "deye_p3", "deye_sg04lp3"}:
        return chosen
    chosen["register"] = 0x0068
    chosen["grid_charge_register"] = 0x0082
    chosen["grid_charge_current_register"] = 0x0080
    chosen["grid_charge_start_register"] = 0x007F
    chosen["time_of_use_register"] = 0x0092
    chosen["work_mode_register"] = 0x008E
    chosen["energy_pattern_register"] = 0x008D
    chosen["solar_sell_register"] = REG_SOLAR_SELL
    chosen["grid_peak_enable_register"] = 0x00B2
    chosen["grid_peak_power_register"] = 0x00BF
    chosen["max_discharge_register"] = 0x006D
    chosen["max_export_register"] = 0x00E7
    chosen["max_import_register"] = 0x00E9
    chosen["sell_power_register"] = 0x008F
    chosen["microinverter_register"] = REG_MICROINVERTER
    chosen["register_name"] = "Zero Export power"
    chosen["writable"] = True
    chosen["encoding"] = "watts"
    chosen["signed"] = True
    chosen["minimum"] = -20
    chosen["maximum"] = 12000
    chosen["note"] = "Soll-Netzbezug in Watt. Plus ist Zukauf."
    return chosen



AUDIT_FLAGS = ("real_mode", "planning_hold", "manual_off", "release_pending")
AUDIT_MAX_BYTES = 2 * 1024 * 1024
AUDIT_SNAPSHOT_SEC = 60.0
_audit_last_snapshot = 0.0
_audit_flag_cache: Dict[str, bool] = {}


def _audit_path() -> Path:
    return Path("/home/piminer/minersteuerung/logs/bms_audit.jsonl")


def _audit_rotate(path: Path) -> None:
    try:
        if path.is_file() and path.stat().st_size >= AUDIT_MAX_BYTES:
            backup = path.with_name(path.name + ".1")
            if backup.exists():
                backup.unlink()
            path.replace(backup)
    except OSError:
        pass


def _audit_write(event: Dict[str, Any]) -> None:
    try:
        path = _audit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _audit_rotate(path)
        row = dict(event)
        row.setdefault("ts", datetime.now(TZ).isoformat(timespec="seconds"))
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _audit_flag_changes(before: Optional[Dict[str, Any]], after: Optional[Dict[str, Any]], trigger: str) -> None:
    global _audit_flag_cache
    previous = dict(_audit_flag_cache)
    if before:
        for key in AUDIT_FLAGS:
            previous[key] = bool(before.get(key))
    current = {key: bool((after or {}).get(key)) for key in AUDIT_FLAGS}
    changes = {}
    for key in AUDIT_FLAGS:
        if key in previous and previous[key] != current[key]:
            changes[key] = {"from": previous[key], "to": current[key]}
        elif key not in previous:
            continue
    _audit_flag_cache = current
    if changes:
        _audit_write({"kind": "flag", "trigger": trigger, "changes": changes})


def _read_audit_registers(settings: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Liest 109, 142, 146, 154-159, 172-177 und 178. Logger belegt: None."""
    data = settings or {}
    host = _host(data.get("modbus_host") or data.get("logger_ip"))
    if not host:
        return None
    try:
        hinted = int(data.get("logger_serial") or 0)
    except (TypeError, ValueError):
        hinted = 0
    if not _logger_io.acquire(blocking=False):
        return None
    link: Optional[_LoggerRead] = None
    try:
        serial = _serial_for_logger(host, hinted, data, refresh=False)
        if not serial:
            return None
        link = _LoggerRead.connect(data, serial)
        values: Dict[int, int] = {}
        for address, count in (
            (0x006D, 1),
            (0x008E, 1),
            (0x0092, 1),
            (REG_PROGRAM_POWER, PROGRAM_SLOTS),
            (REG_PROGRAM_CHARGE, PROGRAM_SLOTS),
            (0x00B2, 1),
        ):
            words = link.read_span(address, count, attempts=1, timeout=1.5)
            for offset, word in enumerate(words):
                values[address + offset] = int(word)
    except (OSError, KeyError, TypeError, ValueError):
        return None
    finally:
        if link is not None:
            link.close()
        _logger_io.release()
    return {
        "max_discharge_a": values.get(0x006D),
        "work_mode": values.get(0x008E),
        "time_of_use": values.get(0x0092),
        "program_powers": [values.get(REG_PROGRAM_POWER + index) for index in range(PROGRAM_SLOTS)],
        "program_chargings": [values.get(REG_PROGRAM_CHARGE + index) for index in range(PROGRAM_SLOTS)],
        "system_work_switch": values.get(0x00B2),
        "raw": {str(address): value for address, value in values.items()},
    }


def _audit_snapshot_if_due(settings: Optional[Dict[str, Any]] = None) -> None:
    global _audit_last_snapshot
    now = time.monotonic()
    if now - _audit_last_snapshot < AUDIT_SNAPSHOT_SEC:
        return
    _audit_last_snapshot = now
    data = settings or {}
    regs = None
    try:
        regs = _read_audit_registers(data)
    except Exception:
        regs = None
    live = None
    try:
        live = read_live()
    except Exception:
        live = None
    _audit_write(
        {
            "kind": "snapshot",
            "trigger": "minute",
            "bms": {
                "real_mode": bool(data.get("real_mode")),
                "planning_hold": bool(data.get("planning_hold")),
                "manual_off": bool(data.get("manual_off")),
                "release_pending": bool(data.get("release_pending")),
                "electrician_restore_done": bool(data.get("electrician_restore_done")),
                "soc_stop": bool(data.get("soc_stop")),
                "target_grid_kw": data.get("target_grid_kw"),
            },
            "live": {
                "soc_percent": None if not live else live.get("soc_percent"),
                "grid_kw": None if not live else live.get("grid_kw"),
            },
            "registers": None
            if not regs
            else {
                "109": regs.get("max_discharge_a"),
                "142": regs.get("work_mode"),
                "146": regs.get("time_of_use"),
                "154_159": regs.get("program_powers"),
                "172_177": regs.get("program_chargings"),
                "178": regs.get("system_work_switch"),
            },
        }
    )


def _persist_settings(data: Dict[str, Any]) -> None:
    stored = {
        "inverter": data["inverter"],
        "real_mode": bool(data["real_mode"]),
        "manual_off": bool(data.get("manual_off")),
        "target_grid_kw": data["target_grid_kw"],
        "peak_cap_kw": data["peak_cap_kw"],
        "idle_grid_w": data["idle_grid_w"],
        "idle_work_mode": data["idle_work_mode"],
        "idle_energy_pattern": data["idle_energy_pattern"],
        "idle_peak_w": data["idle_peak_w"],
        "idle_tou_soc": data["idle_tou_soc"],
        "idle_tou_charging": data["idle_tou_charging"],
        "idle_tou_power_w": data["idle_tou_power_w"],
        **{key: data[key] for key in INSTALL_DEFAULTS},
        "install_time_of_use": data["install_time_of_use"],
        "install_grid_charge": data["install_grid_charge"],
        "install_grid_charge_a": data["install_grid_charge_a"],
        "install_microinverter": data["install_microinverter"],
        "install_peak_shaving": data["install_peak_shaving"],
        "install_export_cutoff": data["install_export_cutoff"],
        "modbus_host": data["modbus_host"],
        "modbus_port": data["modbus_port"],
        "modbus_unit": data["modbus_unit"],
        "modbus_source": data.get("modbus_source") or "",
        "known_entry_ids": data.get("known_entry_ids") or [],
        "logger_ip": data.get("logger_ip") or "",
        "logger_last_known_ip": data.get("logger_last_known_ip") or "",
        "logger_mac": data.get("logger_mac") or "",
        "logger_serial": int(data.get("logger_serial") or 0),
        "logger_tracked_at": data.get("logger_tracked_at") or "",
        "tracked_inverters": data.get("tracked_inverters") or [],
        "control_tracking_removed": bool(data.get("control_tracking_removed")),
        "release_pending": bool(data.get("release_pending")),
        "planning_hold": bool(data.get("planning_hold")),
        "community_hold": bool(data.get("community_hold")),
        "exchange_hold": bool(data.get("exchange_hold")),
        "linear_zukauf": bool(data.get("linear_zukauf")),
        "linear_hold": bool(data.get("linear_hold")),
        "install_captured": bool(data.get("install_captured")),
        "install_captured_serial": int(data.get("install_captured_serial") or 0),
        "program_soc": list(data.get("program_soc") or []),
        "program_power": list(data.get("program_power") or []),
        "program_charging": list(data.get("program_charging") or []),
        "program_time": list(data.get("program_time") or []),
        "soc_stop": bool(data.get("soc_stop")),
        "surplus_charge_hold": bool(data.get("surplus_charge_hold")),
        "surplus_charge_kw": data.get("surplus_charge_kw") or 0.0,
        "electrician_restore_done": bool(data.get("electrician_restore_done")),
        "notstrom_active": bool(data.get("notstrom_active")),
    }
    _write_settings_file(stored)


def _settings_backup_path() -> Path:
    return SETTINGS_FILE.with_name(SETTINGS_FILE.name + ".bak")


def _write_settings_file(stored: Dict[str, Any]) -> None:
    """Atomar ersetzen. Die letzte gültige Datei bleibt als .bak, ein Abbruch löscht sie nicht."""
    payload = json.dumps(stored, indent=2) + "\n"
    folder = SETTINGS_FILE.parent
    folder.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_FILE.with_name(SETTINGS_FILE.name + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    with tmp.open("rb+") as handle:
        handle.flush()
        os.fsync(handle.fileno())
    if SETTINGS_FILE.is_file():
        backup = _settings_backup_path()
        backup.write_text(SETTINGS_FILE.read_text(encoding="utf-8"), encoding="utf-8")
        with backup.open("rb+") as handle:
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(tmp, SETTINGS_FILE)


def _load_settings_raw() -> Dict[str, Any]:
    """Hauptstand, bei beschädigtem JSON die letzte Sicherung."""
    for path in (SETTINGS_FILE, _settings_backup_path()):
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(raw, dict):
            return raw
    return {}


def _apply_ha_link(data: Dict[str, Any]) -> Dict[str, Any]:
    link = resolve_ha_link(str(data.get("inverter") or DEFAULT_INVERTER), data.get("known_entry_ids") or [])
    tracked_ip = _host(data.get("logger_ip"))
    if not link:
        data["modbus_source"] = data.get("modbus_source") or ""
        data["known_entry_ids"] = data.get("known_entry_ids") or []
        if tracked_ip:
            data["modbus_host"] = tracked_ip
        return data
    # MAC-Tracker hat Vorrang vor der HA-Host-Adresse (IP kann sich geändert haben)
    host = tracked_ip or link["host"]
    changed = (
        data.get("modbus_host") != host
        or data.get("modbus_port") != link["port"]
        or data.get("modbus_unit") != link["unit"]
        or data.get("modbus_source") != link["source"]
        or list(data.get("known_entry_ids") or []) != link["known_entry_ids"]
    )
    data["modbus_host"] = host
    data["modbus_port"] = link["port"]
    data["modbus_unit"] = link["unit"]
    data["modbus_source"] = link["source"]
    data["known_entry_ids"] = link["known_entry_ids"]
    if changed:
        _persist_settings(data)
    return data


def _auto_peak_kw(data: Dict[str, Any]) -> float:
    """Spitzenkappung stellt die Steuerung selbst: beim Zukauf auf den Soll, sonst Standwert."""
    if float(data.get("target_grid_kw") or 0) > 0:
        return round(float(data["target_grid_kw"]), 2)
    return round(_idle_peak_w(data) / 1000.0, 2)


def save_logger_serial(raw: Any) -> Dict[str, Any]:
    """Seriennummer für den Solarman-Rahmen speichern. Ein Logger-Passwort gibt es hier nicht."""
    try:
        serial = int(str(raw).strip() or 0)
    except (TypeError, ValueError):
        return {"ok": False, "message": "Seriennummer ist keine Zahl."}
    if serial < 0:
        return {"ok": False, "message": "Seriennummer ist keine Zahl."}
    data = load_settings()
    data["logger_serial"] = serial
    for item in data.get("tracked_inverters") or []:
        if item.get("control"):
            item["serial"] = serial
            break
    _persist_settings(data)
    return {"ok": True, "serial": serial, "message": "Seriennummer gespeichert."}


def load_settings() -> Dict[str, Any]:
    data = default_settings()
    data.update(_load_settings_raw())
    if data.get("inverter") not in INVERTERS:
        data["inverter"] = DEFAULT_INVERTER
    data["real_mode"] = bool(data.get("real_mode"))
    data["manual_off"] = bool(data.get("manual_off"))
    data["target_grid_kw"] = _kw(data.get("target_grid_kw"), 2.0, lowest=-100.0)
    data["peak_cap_kw"] = _kw(data.get("peak_cap_kw"), 2.0)
    data["idle_grid_w"] = _idle_grid_w({"idle_grid_w": data.get("idle_grid_w")})
    data["idle_work_mode"] = _idle_work_mode({"idle_work_mode": data.get("idle_work_mode")})
    data["idle_energy_pattern"] = _idle_energy_pattern({"idle_energy_pattern": data.get("idle_energy_pattern")})
    data["idle_peak_w"] = _idle_peak_w({"idle_peak_w": data.get("idle_peak_w")})
    data["idle_tou_soc"] = _idle_tou_soc({"idle_tou_soc": data.get("idle_tou_soc")})
    data["idle_tou_charging"] = _idle_tou_charging({"idle_tou_charging": data.get("idle_tou_charging")})
    data["idle_tou_power_w"] = _idle_tou_power_w({"idle_tou_power_w": data.get("idle_tou_power_w")})
    for key in INSTALL_DEFAULTS:
        data[key] = _install_value(data, key)
    data["install_time_of_use"] = _install_time_of_use(data)
    data["install_grid_charge"] = _install_grid_charge(data)
    data["install_grid_charge_a"] = _install_grid_charge_a(data)
    data["install_microinverter"] = _install_microinverter(data)
    data["install_peak_shaving"] = 1 if _flag_pref(data, "install_peak_shaving", True) else 0
    data["install_export_cutoff"] = 1 if _flag_pref(data, "install_export_cutoff", False) else 0
    data["peak_cap_kw"] = _auto_peak_kw(data)
    data["modbus_host"] = _host(data.get("modbus_host"))
    data["modbus_port"] = _port(data.get("modbus_port"))
    data["modbus_unit"] = _unit(data.get("modbus_unit"))
    if not isinstance(data.get("known_entry_ids"), list):
        data["known_entry_ids"] = []
    data["modbus_source"] = str(data.get("modbus_source") or "")
    data["logger_ip"] = _host(data.get("logger_ip"))
    data["logger_last_known_ip"] = _host(data.get("logger_last_known_ip"))
    if not data["modbus_host"] and data["logger_last_known_ip"]:
        data["modbus_host"] = data["logger_last_known_ip"]
    if not data["logger_ip"] and data["logger_last_known_ip"]:
        data["logger_ip"] = data["logger_last_known_ip"]
    data["logger_mac"] = _format_mac(data.get("logger_mac"))
    try:
        data["logger_serial"] = int(data.get("logger_serial") or 0)
    except (TypeError, ValueError):
        data["logger_serial"] = 0
    data["logger_tracked_at"] = str(data.get("logger_tracked_at") or "")
    data["control_tracking_removed"] = bool(data.get("control_tracking_removed"))
    data["tracked_inverters"] = _normalize_tracked_inverters(data.get("tracked_inverters"), data)
    data["release_pending"] = bool(data.get("release_pending"))
    data["planning_hold"] = bool(data.get("planning_hold"))
    data["community_hold"] = bool(data.get("community_hold"))
    data["exchange_hold"] = bool(data.get("exchange_hold"))
    data["linear_zukauf"] = _flag_on(data.get("linear_zukauf"))
    data["linear_hold"] = bool(data.get("linear_hold"))
    data["install_captured"] = bool(data.get("install_captured"))
    try:
        data["install_captured_serial"] = int(data.get("install_captured_serial") or 0)
    except (TypeError, ValueError):
        data["install_captured_serial"] = 0
    data["soc_stop"] = bool(data.get("soc_stop"))
    data["surplus_charge_hold"] = bool(data.get("surplus_charge_hold"))
    data["surplus_charge_kw"] = _kw(data.get("surplus_charge_kw"), 0.0)
    data["discharge_throttle_via_tou"] = _flag_on(data.get("discharge_throttle_via_tou"))
    data["notstrom_active"] = bool(data.get("notstrom_active"))
    for key, highest in (
        ("program_soc", 100),
        ("program_power", 65535),
        ("program_charging", 65535),
        ("program_time", 65535),
    ):
        coerced = _coerce_program_list(data.get(key), highest=highest)
        data[key] = coerced if coerced is not None else []
    return _apply_ha_link(data)


def _floor_release_holds(settings: Optional[Dict[str, Any]]) -> bool:
    """True, solange das bestätigte Sockmin-Rückschreiben nicht noch einmal schreiben soll.

    Fehlender Ladestand hält die Sperre. Erst ein bekannter Stand darüber gibt frei.
    """
    if not _soc_floor_released:
        return False
    soc = _live_soc(None)
    if soc is None:
        return True
    return _soc_limit_blocks(settings, {"soc_percent": soc})


def save_settings(updates: Dict[str, Any]) -> Dict[str, Any]:
    global _release_sent, _release_attempts, _release_cooldown_until, _manual_write_hold
    global _release_pause_until, _soc_floor_released, _needs_release
    data = load_settings()
    _audit_before = {key: bool(data.get(key)) for key in AUDIT_FLAGS}
    if "inverter" in updates and updates["inverter"] in INVERTERS:
        data["inverter"] = updates["inverter"]
    if "manual_off" in updates:
        data["manual_off"] = bool(updates["manual_off"])
    if "real_mode" in updates:
        wanted = bool(updates["real_mode"])
        if data["real_mode"] and not wanted:
            # Sockel-Stopp hat die Freigabe schon. Nochmal ausschalten startet sie nicht neu.
            if data.get("soc_stop") and not data.get("release_pending"):
                _needs_release = False
                data["release_pending"] = False
            else:
                # Ausschalten schreibt die Elektrikerwerte zurück, auch nach einem Sockmin.
                _soc_floor_released = False
                _needs_release = True
                data["release_pending"] = True
                _release_sent = False
                _release_attempts = 0
                _release_pause_until = 0.0
                _release_cooldown_until = 0.0
                _clear_release_block()
        if wanted and not data["real_mode"] and data.get("soc_stop"):
            # Nur über dem einheitlichen Sock% freigeben. Fehlende oder
            # widersprüchliche Sock%-Werte halten den Stopp und verhindern Schreiben.
            sock = sock_soc_status(data)
            soc = _live_soc(None)
            floor = sock.get("sock_soc") if sock.get("ok") else None
            if floor is not None and soc is not None and soc > float(floor):
                data["soc_stop"] = False
            elif not sock.get("ok"):
                wanted = False
        data["real_mode"] = wanted
        if wanted:
            # Nächstes Ausschalten darf wieder einmal prüfen. Dazwischen nicht.
            data["electrician_restore_done"] = False
        if wanted and not data.get("manual_off") and not _planning_enabled():
            _manual_write_hold = True
        else:
            _manual_write_hold = False
    if "soc_stop" in updates:
        data["soc_stop"] = bool(updates["soc_stop"])
    if "surplus_charge_hold" in updates:
        data["surplus_charge_hold"] = bool(updates["surplus_charge_hold"])
    if "surplus_charge_kw" in updates:
        data["surplus_charge_kw"] = _kw(updates.get("surplus_charge_kw"), data.get("surplus_charge_kw") or 0.0)
    if "electrician_restore_done" in updates:
        data["electrician_restore_done"] = bool(updates.get("electrician_restore_done"))
    if "notstrom_active" in updates:
        data["notstrom_active"] = bool(updates.get("notstrom_active"))
    if "install_captured" in updates:
        data["install_captured"] = bool(updates["install_captured"])
    if "install_captured_serial" in updates:
        try:
            data["install_captured_serial"] = int(updates["install_captured_serial"] or 0)
        except (TypeError, ValueError):
            data["install_captured_serial"] = 0
    for key, highest in (
        ("program_soc", 100),
        ("program_power", 65535),
        ("program_charging", 65535),
        ("program_time", 65535),
    ):
        if key in updates:
            coerced = _coerce_program_list(updates.get(key), highest=highest)
            if coerced is not None:
                data[key] = coerced
    if "target_grid_kw" in updates:
        data["target_grid_kw"] = _kw(updates["target_grid_kw"], data["target_grid_kw"], lowest=-100.0)
    if "planning_hold" in updates:
        data["planning_hold"] = bool(updates["planning_hold"])
    if _manual_write_hold and data.get("real_mode") and not _planning_enabled():
        # Manuell eingeschaltet, Planung aus: der Planungs-Halt darf den Schalter nicht löschen.
        data["planning_hold"] = False
    if "community_hold" in updates:
        data["community_hold"] = bool(updates["community_hold"])
    if "exchange_hold" in updates:
        data["exchange_hold"] = bool(updates["exchange_hold"])
    if "linear_zukauf" in updates:
        data["linear_zukauf"] = _flag_on(updates.get("linear_zukauf"))
    if "linear_hold" in updates:
        data["linear_hold"] = bool(updates["linear_hold"])
    if "discharge_throttle_via_tou" in updates:
        data["discharge_throttle_via_tou"] = _flag_on(updates.get("discharge_throttle_via_tou"))
    if data.get("manual_off"):
        # Manuell aus: die Planung darf den Schreibmodus nicht wieder einschalten.
        data["real_mode"] = False
        data["planning_hold"] = False
        data["community_hold"] = False
        data["exchange_hold"] = False
        data["linear_hold"] = False
        data["surplus_charge_hold"] = False
    if "idle_grid_w" in updates:
        data["idle_grid_w"] = _idle_grid_w({"idle_grid_w": updates["idle_grid_w"]})
    if "idle_work_mode" in updates:
        data["idle_work_mode"] = _idle_work_mode({"idle_work_mode": updates["idle_work_mode"]})
    if "idle_energy_pattern" in updates:
        data["idle_energy_pattern"] = _idle_energy_pattern({"idle_energy_pattern": updates["idle_energy_pattern"]})
    if "idle_peak_w" in updates:
        data["idle_peak_w"] = _idle_peak_w({"idle_peak_w": updates["idle_peak_w"]})
    if "idle_tou_soc" in updates:
        data["idle_tou_soc"] = _idle_tou_soc({"idle_tou_soc": updates["idle_tou_soc"]})
    if "idle_tou_charging" in updates:
        data["idle_tou_charging"] = _idle_tou_charging({"idle_tou_charging": updates["idle_tou_charging"]})
    if "idle_tou_power_w" in updates:
        data["idle_tou_power_w"] = _idle_tou_power_w({"idle_tou_power_w": updates["idle_tou_power_w"]})
    for key in INSTALL_DEFAULTS:
        if key in updates:
            data[key] = _install_value(updates, key)
    if "install_time_of_use" in updates:
        data["install_time_of_use"] = _install_time_of_use(updates)
    if "install_grid_charge" in updates:
        data["install_grid_charge"] = _install_grid_charge(updates)
    if "install_grid_charge_a" in updates:
        data["install_grid_charge_a"] = _install_grid_charge_a(updates)
    if "install_microinverter" in updates:
        data["install_microinverter"] = _install_microinverter(updates)
    if "install_peak_shaving" in updates:
        data["install_peak_shaving"] = 1 if _flag_pref(updates, "install_peak_shaving", True) else 0
    if "install_export_cutoff" in updates:
        data["install_export_cutoff"] = 1 if _flag_pref(updates, "install_export_cutoff", False) else 0
    data["peak_cap_kw"] = _auto_peak_kw(data)
    host_rejected = False
    host_adopted = False
    if "modbus_host" in updates:
        host = _host(updates["modbus_host"])
        current = _host(data.get("modbus_host"))
        if host and host != current:
            confirmed = _confirm_logger_at_ip(host)
            ha = (
                sync_logger_to_ha(
                    confirmed["ip"],
                    confirmed["mac"],
                    int(confirmed.get("serial") or data.get("logger_serial") or 0),
                )
                if confirmed
                else {"ok": False}
            )
            if not confirmed or not ha.get("ok"):
                host_rejected = True
            else:
                host_adopted = True
                data["modbus_host"] = confirmed["ip"]
                data["logger_ip"] = confirmed["ip"]
                data["logger_mac"] = confirmed["mac"]
                if int(confirmed.get("serial") or 0):
                    data["logger_serial"] = int(confirmed["serial"])
                for item in data.get("tracked_inverters") or []:
                    if item.get("control"):
                        item["ip"] = confirmed["ip"]
                        item["mac"] = confirmed["mac"]
                        if int(confirmed.get("serial") or 0):
                            item["serial"] = int(confirmed["serial"])
                        break
    if "modbus_port" in updates and not data.get("modbus_port"):
        data["modbus_port"] = _port(updates["modbus_port"])
    if "modbus_unit" in updates and not data.get("modbus_unit"):
        data["modbus_unit"] = _unit(updates["modbus_unit"])
    data = _apply_ha_link(data)
    _persist_settings(data)
    _audit_flag_changes(_audit_before, data, "save_settings")
    # Eine gerade bestätigte IP ist schon nach Home Assistant geschrieben.
    # Ein abgelehnter Wechsel darf nicht über die alte MAC doch noch als Erfolg landen.
    if (
        not host_rejected
        and not host_adopted
        and data.get("modbus_host")
        and ("inverter" in updates or "modbus_host" in updates or not data.get("logger_mac"))
    ):
        try:
            tracked = track_logger(str(data.get("modbus_host") or ""), persist=True)
            if tracked.get("ok"):
                data = load_settings()
        except Exception:
            pass
    return data


def _parse_soc(raw: Any) -> Optional[float]:
    if raw in (None, "", "n/a"):
        return None
    try:
        return float(str(raw).replace("%", "").replace(",", ".").strip())
    except (TypeError, ValueError):
        return None


_sample_lock = threading.Lock()
_control_sample: Dict[str, Any] = {}
_sampler_started = False


def _read_live_now() -> Dict[str, Any]:
    """Leistungswerte nur aus der Rollenübersicht. SOC bleibt die Direktlesung."""
    from miner_flow_data import load_role_snapshot

    snap = load_role_snapshot(str(BACKEND_DIR))
    soc = snap.get("soc_percent")
    return {
        "soc_percent": soc,
        "battery_kw": snap.get("speicher_kw") if snap.get("ok") else None,
        "grid_kw": snap.get("netz_kw") if snap.get("ok") else None,
        "pv_kw": snap.get("erzeugung_kw") if snap.get("ok") else None,
        "load_kw": snap.get("verbraucher_kw") if snap.get("ok") else None,
        "source": "role_sums",
        "library_ok": bool(snap.get("library_ok")),
        "library_error": snap.get("error") or "",
    }


# Wie lange ein fehlender Messwert aus der letzten guten Probe kommt.
# Eine leere Zwischenlesung löscht den Zukauf nicht.
MEASUREMENT_HOLD_SEC = 60.0
_last_good_live: Dict[str, Any] = {}


def _hold_missing_measurements(
    sample: Dict[str, Any],
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Leere Felder aus der letzten guten Probe füllen.

    Eine frische Lesung ohne Ladestand oder Netz ist kein neuer Messwert.
    Sie darf den gehaltenen Zukauf nicht auf „unbekannt“ setzen. Nach der
    Haltezeit gilt die Lücke wieder.
    """
    global _last_good_live
    clock = time.time() if now is None else float(now)
    merged = dict(sample)
    previous = _last_good_live
    try:
        age = clock - float(previous.get("sampled_at") or 0)
    except (TypeError, ValueError):
        age = MEASUREMENT_HOLD_SEC + 1
    if previous and age <= MEASUREMENT_HOLD_SEC:
        for key in ("soc_percent", "grid_kw", "battery_kw", "pv_kw", "load_kw"):
            if merged.get(key) is None and previous.get(key) is not None:
                merged[key] = previous[key]
                merged["measurement_held"] = True
    if any(sample.get(key) is not None for key in ("soc_percent", "grid_kw", "battery_kw", "pv_kw", "load_kw")):
        stored = dict(previous)
        for key in ("soc_percent", "grid_kw", "battery_kw", "pv_kw", "load_kw"):
            if sample.get(key) is not None:
                stored[key] = sample[key]
        stored["sampled_at"] = clock
        _last_good_live = stored
    return merged


def _store_control_sample(sample: Dict[str, Any]) -> None:
    """Ein Rechenwert. Der vorige wird verworfen, nichts wird auf die SD-Karte geschrieben."""
    stored = _hold_missing_measurements(dict(sample))
    stored["sampled_at"] = time.time()
    with _sample_lock:
        _control_sample.clear()
        _control_sample.update(stored)


def _sampler_loop() -> None:
    while True:
        try:
            _store_control_sample(_read_live_now())
        except Exception:
            pass
        time.sleep(CONTROL_SAMPLE_SEC)


def _ensure_sampler() -> None:
    global _sampler_started
    if _sampler_started:
        return
    _sampler_started = True
    threading.Thread(target=_sampler_loop, name="bms-sample", daemon=True).start()


def read_live() -> Dict[str, Any]:
    """Ladezustand, Batterie und Netz. Eine Probe älter als ein Schreibtakt wird neu geholt."""
    _ensure_sampler()
    with _sample_lock:
        sample = dict(_control_sample) if _control_sample else None
    if sample and not _sample_is_stale(sample):
        return sample
    sample = _read_live_now()
    _store_control_sample(sample)
    return dict(sample)


def assess(soc: Optional[float], target_kw: float, peak_cap_kw: float) -> Dict[str, Any]:
    """Ob Zukauf und Spitzenkappung bei diesem Ladezustand gehen."""
    warnings: List[str] = []
    can_buy = True
    can_shave = True
    if soc is None:
        can_buy = False
        can_shave = False
        warnings.append("Ladezustand nicht lesbar. Zukauf und Spitzenkappung sind nicht beurteilbar.")
    else:
        if soc <= SOC_EMPTY:
            can_shave = False
            warnings.append(
                f"Batterie fast leer ({soc:.0f} %). Spitzenkappung ist nicht möglich, der Mehrbedarf käme aus dem Netz."
            )
        if soc >= SOC_FULL and target_kw > 0:
            can_buy = False
            warnings.append(
                f"Batterie voll ({soc:.0f} %). Ein Zukauf von {target_kw:.1f} kW kann nicht mehr eingelagert werden."
            )
    if not warnings and soc is not None:
        direction = f"Einspeisung von {abs(target_kw):.1f} kW" if target_kw < 0 else f"Zukauf von {target_kw:.1f} kW"
        warnings.append(
            f"{direction} und Spitzenkappung ab {peak_cap_kw:.1f} kW sind vom Ladezustand her möglich."
        )
    return {
        "can_buy": can_buy,
        "can_shave": can_shave,
        "warnings": warnings,
    }


def simulate(
    grid_kw: Optional[float],
    battery_kw: Optional[float],
    target_grid_kw: float,
    peak_cap_kw: float,
) -> Dict[str, Any]:
    # Beim festen Zukauf ist die Spitzenkappung der Soll selbst. Ein kleinerer Kappungswert
    # würde den Soll sonst still auf sich herunterziehen (6 kW Soll, 2 kW Kappung = 2 kW).
    soll = round(target_grid_kw, 2)
    cap = target_grid_kw if target_grid_kw > 0 else peak_cap_kw
    shaved = None if grid_kw is None else round(max(0.0, grid_kw - cap), 2)
    setpoint = None
    limited = False
    if grid_kw is not None and battery_kw is not None:
        setpoint = battery_kw - (grid_kw - soll)
        if setpoint > BATTERY_LIMIT_KW:
            setpoint = BATTERY_LIMIT_KW
            limited = True
        elif setpoint < -BATTERY_LIMIT_KW:
            setpoint = -BATTERY_LIMIT_KW
            limited = True
        setpoint = round(setpoint, 2)
    if setpoint is None:
        action = "nicht rechenbar"
    elif setpoint > 0.05:
        action = "laden"
    elif setpoint < -0.05:
        action = "entladen"
    else:
        action = "halten"
    # Netz über dem Soll ist kein Halt, auch wenn die Batterie den Mehrbezug gerade selbst lädt.
    if (
        grid_kw is not None
        and action == "halten"
        and float(grid_kw) > float(soll) + (_hold_deadband_w(soll) / 1000.0)
    ):
        action = "entladen"
    return {
        "target_grid_kw": soll,
        "peak_shave_kw": shaved,
        "battery_setpoint_kw": setpoint,
        "action": action,
        "limited": limited,
    }


def _raw_value(item: Dict[str, Any], setpoint_kw: Optional[float], target_kw: Optional[float] = None) -> Optional[int]:
    if not item.get("writable"):
        return None
    encoding = item["encoding"]
    if encoding == "watts":
        source = target_kw if target_kw is not None else setpoint_kw
        if source is None:
            return None
        raw = int(round(float(source) * 1000))
        raw = max(int(item["minimum"]), min(int(item["maximum"]), raw))
        if raw < 0:
            raw &= 0xFFFF
        return raw
    if setpoint_kw is None:
        return None
    ratio = max(-1.0, min(1.0, float(setpoint_kw) / BATTERY_LIMIT_KW))
    if encoding == "pct100":
        raw = int(round(ratio * 10000))
        if not item["signed"]:
            raw = abs(raw)
    elif encoding == "pct10":
        raw = int(round(abs(ratio) * 1000))
    else:
        return None
    return max(int(item["minimum"]), min(int(item["maximum"]), raw))


def _u16(value: int) -> int:
    return int(value) & 0xFFFF


def _modbus_crc(payload: bytes) -> bytes:
    crc = 0xFFFF
    for byte in payload:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack("<H", crc)


def _solarman_checksum(frame: bytes) -> int:
    return sum(frame[1:]) & 0xFF


# Seriennummer, die der Logger an einer IP selbst genannt hat. Pro Host, nicht fest.
_logger_serial_cache: Dict[str, int] = {}
# Fehlgeschlagene Ankündigung: 20 s nicht erneut fragen, auch nicht je Register.
ANNOUNCE_RETRY_SEC = 20.0
_announce_block_until: Dict[str, float] = {}


def _cached_logger_serial(target: str) -> int:
    try:
        return int(_logger_serial_cache.get(target) or 0)
    except (TypeError, ValueError):
        return 0


def _announced_logger_serial(host: str, refresh: bool = False) -> int:
    """Seriennummer aus der Solarman-Ankündigung genau dieser IP."""
    target = _host(host)
    if not target:
        return 0
    now = time.monotonic()
    if now < _announce_block_until.get(target, 0.0):
        return _cached_logger_serial(target)
    if not refresh and target in _logger_serial_cache:
        return _cached_logger_serial(target)
    found = _unicast_discover(target, timeout=1.0)
    serial = 0
    if found and _host(found.get("ip")) == target:
        try:
            serial = int(found.get("serial") or 0)
        except (TypeError, ValueError):
            serial = 0
    if serial:
        _logger_serial_cache[target] = serial
        _announce_block_until.pop(target, None)
        return serial
    _announce_block_until[target] = now + ANNOUNCE_RETRY_SEC
    return _cached_logger_serial(target)


def _configured_serial_for_host(host: str, settings: Optional[Dict[str, Any]]) -> int:
    """Hinterlegte Seriennummer, aber nur wenn sie zu dieser IP gehört."""
    target = _host(host)
    if not target or not settings:
        return 0
    candidates = []
    if _host(settings.get("modbus_host")) == target or _host(settings.get("logger_ip")) == target:
        candidates.append(settings.get("logger_serial"))
    for item in settings.get("tracked_inverters") or []:
        if isinstance(item, dict) and _host(item.get("ip")) == target:
            candidates.append(item.get("serial"))
    for raw in candidates:
        try:
            serial = int(raw or 0)
        except (TypeError, ValueError):
            continue
        if serial:
            return serial
    return 0


def _serial_for_logger(
    host: str,
    hinted: int = 0,
    settings: Optional[Dict[str, Any]] = None,
    refresh: bool = False,
) -> int:
    """Rahmen-Seriennummer für den Logger an dieser IP.

    Zuerst die Nummer, die das Gerät selbst nennt. Danach die für diese IP
    gespeicherte Nummer. Eine fremde Home-Assistant-Nummer oder eine feste
    Konstante wird nicht eingesetzt.
    """
    announced = _announced_logger_serial(host, refresh=refresh)
    if announced:
        return announced
    configured = _configured_serial_for_host(host, settings)
    if configured:
        return configured
    try:
        return int(hinted or 0)
    except (TypeError, ValueError):
        return 0


def _solarman_exchange(
    host: str,
    port: int,
    serial: int,
    modbus: bytes,
    accept,
    sock: Optional[socket.socket] = None,
    timeout: float = 4.0,
) -> bytes:
    """Ein Modbus-Rahmen über den Solarman-Logger (Port 8899).

    Der Logger schickt die Antworten an alle offenen Verbindungen, also auch die
    Antworten auf die Abfragen von Home Assistant. Gezählt wird nur ein Rahmen mit
    unserer Folgenummer, für den accept() zustimmt. Sonst ginge ein verlorener
    Schreibbefehl als bestätigt durch.

    Ohne schon geöffnete Verbindung gilt die Seriennummer des Loggers an dieser IP.
    Eine mitgegebene Verbindung behält die Seriennummer, mit der sie geöffnet wurde.
    """
    if sock is None:
        serial = _serial_for_logger(host, serial)
    if not serial:
        raise OSError("Solarman-Seriennummer fehlt")
    sequence = random.randint(1, 255)
    wait_s = max(0.5, float(timeout))
    header = (
        b"\xA5"
        + struct.pack("<H", 15 + len(modbus))
        + b"\x10"
        + struct.pack("<B", 0x45)
        + struct.pack("<H", sequence)
        + struct.pack("<I", int(serial) & 0xFFFFFFFF)
        + b"\x02\x00\x00"
        + (b"\x00" * 12)
        + modbus
    )
    frame = header + struct.pack("<B", _solarman_checksum(header)) + b"\x15"

    def _wait(active: socket.socket) -> bytes:
        deadline = time.monotonic() + wait_s
        active.sendall(frame)
        data = b""
        resent = 0
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            active.settimeout(remaining)
            try:
                chunk = active.recv(512)
            except (TimeoutError, socket.timeout):
                break
            if not chunk:
                break
            data += chunk
            while True:
                begin = data.find(b"\xA5")
                if begin < 0:
                    data = b""
                    break
                if begin:
                    data = data[begin:]
                if len(data) < 3:
                    break
                total = 13 + struct.unpack("<H", data[1:3])[0]
                # Mitten in einem fremden Rahmen steht auch 0xA5. Eine unmögliche
                # Länge würde die eigene Antwort verschlucken, bis die Wartezeit um ist.
                if total < 16 or total > 600:
                    data = data[1:]
                    continue
                if len(data) < total:
                    break
                reply = data[:total]
                if reply[-1:] != b"\x15" or reply[-2] != _solarman_checksum(reply[:-2]):
                    data = data[1:]
                    # Vollständiger, aber verworfener Rahmen: denselben Befehl noch einmal senden.
                    if resent < 2 and time.monotonic() < deadline:
                        resent += 1
                        active.sendall(frame)
                    continue
                data = data[total:]
                if reply[4] != 0x15 or reply[5] != sequence:
                    continue
                answer = reply[25:-2]
                if len(answer) >= 3 and answer[0] == modbus[0] and answer[1] == (modbus[1] | 0x80):
                    raise OSError(f"Modbus-Fehler {answer[2]}")
                if accept(answer):
                    return answer
        raise OSError("keine passende Logger-Antwort")

    with _logger_io:
        if sock is not None:
            return _wait(sock)
        with socket.create_connection((host, int(port)), timeout=4.0) as owned:
            return _wait(owned)


def _refuse_overlapping_write() -> None:
    """Kein Register-Schreiben, solange nicht genau der eine freigegebene Weg gilt."""
    from bms_handoff import register_writes_allowed

    if not register_writes_allowed():
        raise OSError("Register-Schreiben gesperrt. Es schreibt niemand parallel.")


def write_solarman_register(host: str, port: int, unit: int, serial: int, address: int, value: int) -> None:
    """Funktionscode 6 über den Solarman-Logger."""
    _refuse_overlapping_write()
    modbus = struct.pack(">BBHH", int(unit) & 0xFF, 6, int(address) & 0xFFFF, _u16(value))
    modbus += _modbus_crc(modbus)
    _solarman_exchange(host, port, serial, modbus, lambda answer: answer[:6] == modbus[:6])


def write_solarman_multiple(
    host: str,
    port: int,
    unit: int,
    serial: int,
    address: int,
    value: int,
    sock: Optional[socket.socket] = None,
) -> None:
    """Funktionscode 16. Einzelne Schreibbefehle bleiben am SG04LP3 nicht stehen."""
    _refuse_overlapping_write()
    payload = struct.pack(">H", _u16(value))
    modbus = struct.pack(">BBHHB", int(unit) & 0xFF, 16, int(address) & 0xFFFF, 1, len(payload)) + payload
    modbus += _modbus_crc(modbus)
    _solarman_exchange(host, port, serial, modbus, lambda answer: answer[:6] == modbus[:6], sock=sock)


def readback_diff(address: int, name: str, wanted: int, actual: int) -> Optional[str]:
    """Soll gegen Rücklesen. None, wenn der Wechselrichter den Wert übernommen hat."""
    if _u16(actual) == _u16(wanted):
        return None
    return _phrase(address, name, wanted) + f", gelesen {_u16(actual)}"


def _modbus_read_request(unit: int, address: int, count: int) -> bytes:
    modbus = struct.pack(">BBHH", int(unit) & 0xFF, 3, int(address) & 0xFFFF, int(count))
    return modbus + _modbus_crc(modbus)


def _accept_read(unit: int, count: int):
    need = 3 + int(count) * 2

    def accept(reply: bytes) -> bool:
        return (
            len(reply) >= need
            and reply[0] == (int(unit) & 0xFF)
            and reply[1] == 3
            and reply[2] == int(count) * 2
        )

    return accept


def _words_from_read(answer: bytes, count: int) -> List[int]:
    data = answer[3 : 3 + int(count) * 2]
    return [(data[index] << 8) | data[index + 1] for index in range(0, int(count) * 2, 2)]


def read_solarman_span(
    host: str,
    port: int,
    unit: int,
    serial: int,
    address: int,
    count: int,
    sock: Optional[socket.socket] = None,
    timeout: float = 4.0,
) -> List[int]:
    """Benachbarte Holding-Register in einem Modbus-Abruf lesen."""
    modbus = _modbus_read_request(unit, address, count)
    answer = _solarman_exchange(
        host, port, serial, modbus, _accept_read(unit, count), sock=sock, timeout=timeout
    )
    return _words_from_read(answer, count)


def read_solarman_holding(host: str, port: int, unit: int, serial: int, address: int) -> int:
    """Ein Holding-Register über den Solarman-Logger lesen (Funktionscode 3)."""
    return read_solarman_span(host, port, unit, serial, address, 1)[0]


def read_holding(host: str, port: int, unit: int, serial: int, address: int) -> int:
    """Holding-Register zurücklesen. Port 8899 über Solarman, sonst Modbus-TCP Funktionscode 3."""
    if int(port) == 8899 or serial:
        if not serial:
            raise OSError("Solarman-Seriennummer fehlt")
        return read_solarman_holding(host, port, unit, serial, address)
    pdu = struct.pack(">BHH", 3, int(address) & 0xFFFF, 1)
    message = struct.pack(">HHHB", 1, 0, len(pdu) + 1, int(unit) & 0xFF) + pdu
    with socket.create_connection((host, int(port)), timeout=3.0) as sock:
        sock.settimeout(3.0)
        sock.sendall(message)
        data = sock.recv(32)
    if len(data) < 11 or data[7] != 3 or data[8] != 2:
        raise OSError("Rücklesen ohne Nutzdaten")
    return (data[9] << 8) | data[10]


def reapply_dauerzukauf_test() -> None:
    """Testgrenze über 92 % und 1,2 kW Netzbezug halten, bis der Test abgebrochen wird."""
    from bms_handoff import register_writes_allowed

    if not register_writes_allowed():
        return
    if not DAUERZUKAUF_TEST_FILE.is_file():
        return
    try:
        stored = json.loads(DAUERZUKAUF_TEST_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(stored, dict) or not stored.get("active"):
        return
    applied = stored.get("applied")
    if not isinstance(applied, dict):
        return
    settings = load_settings()
    host = settings.get("modbus_host") or ""
    if not host:
        return
    link = resolve_ha_link(str(settings.get("inverter") or ""), settings.get("known_entry_ids") or [])
    serial = int(link.get("serial") or 0) if link else 0
    if not serial:
        return
    for key, value in applied.items():
        write_solarman_multiple(host, settings["modbus_port"], settings["modbus_unit"], serial, int(key), int(value))


def write_register(host: str, port: int, unit: int, address: int, value: int, serial: int = 0) -> None:
    """Holding-Register schreiben. Port 8899 läuft über das Solarman-Protokoll."""
    _refuse_overlapping_write()
    if int(port) == 8899 or serial:
        if not serial:
            raise OSError("Solarman-Seriennummer fehlt")
        write_solarman_register(host, port, unit, serial, address, value)
        return
    pdu = struct.pack(">BHH", 6, int(address) & 0xFFFF, _u16(value))
    message = struct.pack(">HHHB", 1, 0, len(pdu) + 1, int(unit) & 0xFF) + pdu
    with socket.create_connection((host, int(port)), timeout=3.0) as sock:
        sock.settimeout(3.0)
        sock.sendall(message)
        data = sock.recv(32)
    if len(data) < 9:
        raise OSError("keine vollständige Antwort")
    function = data[7]
    if function & 0x80:
        code = data[8] if len(data) > 8 else 0
        raise OSError(f"Modbus-Fehler {code}")
    if function != 6:
        raise OSError("unerwartete Antwort")


def _write_result(sent: bool, text: str, raw: Optional[int] = None) -> Dict[str, Any]:
    return {"command_sent": sent, "write_text": text, "raw": raw}


def _grid_charge_amps(watts: int, cap: Optional[int] = None) -> int:
    """Ampere für Register 0x0080. Decke ist der Elektriker-Ladestrom, nicht ein fester Wert."""
    if watts <= 0:
        return 0
    limit = GRID_CHARGE_CURRENT_MAX if cap is None else max(0, int(cap))
    if limit <= 0:
        return 0
    amps = (int(watts) + GRID_CHARGE_SIZING_VOLT - 1) // GRID_CHARGE_SIZING_VOLT
    return max(1, min(limit, amps))


# Gemessene Packspannung. Die Ströme sind nur Stellgrößen, gehalten wird am Netzzähler.
PACK_VOLT = 53
# Fallback-Alias (Elektriker-Default). Der Regelkreis nutzt _max_charge_a(settings).
CHARGE_CURRENT_CAP = INSTALL_DEFAULTS["install_max_charge_a"]
# Am SG04LP3 deckelt die Spitzenkappung den ganzen Netzbezug, auch die Netzladung
# (gemessen: Kappung 1000/2000 W bei 60 A Netzladung ergibt 945/1937 W). Der Ladestrom
# bekommt Reserve über den Bedarf, den Soll hält die Kappung im Wechselrichter selbst.
# Bei aktiver Netzladung deckelt 0x0080 die ganze Batterieladung, auch PV und Mikrowechselrichter.
# PV springt zwischen zwei Takten um bis zu 3,2 kW (gemessen 14.12.). 800 W Reserve ließen
# den Sprung ins Netz laufen. Die 4000 W bleiben die Obergrenze dieser Reserve.
# Nachts ist PV 0: dann darf die Reserve den Netz-Soll nicht um Kilowatt überschreiten.
CHARGE_HEADROOM_W = 4000
# Kleine Reserve unter dem Soll. Sie bringt den Zähler an den Soll, ohne mehrere kW darüber.
CHARGE_RESERVE_W = 250
AMP_STEP_DOWN = 10
AMP_STEP_UP = 10
# Die Kappung landet rund 60 W unter dem Registerwert. Der Rest wird langsam nachgeführt.
PEAK_TRIM_MIN_W = -300
PEAK_TRIM_MAX_W = 400
PEAK_TRIM_GAIN = 0.5
# Home Assistant liefert den Netzzähler nur alle 5–30 s. Öfter nachgeführt, zählt die
# Nachführung denselben alten Wert mehrfach und schwingt über.
PEAK_TRIM_EVERY_SEC = 30
MODE_SWITCH_W = 150
GRID_DEADBAND_W = 250
# Zusammengebrochener Zukauf: der Zähler bleibt weit unter dem Soll.
# Das gilt für Netz nahe null und für eine Lücke wie 1,7 kW bei 3,2 kW Soll.
# Die alte Obergrenze von 1 kW hat diesen Fall ausgelassen.
HOLD_COLLAPSE_GAP_W = 1000
# Elektriker-Netzladestart. Nur bei der echten Freigabe, und nur auf oder unter dem Sockel.
ELECTRICIAN_GRID_CHARGE_START = 30
# Fallback-Alias. Der Regelkreis nutzt _max_sell_w(settings).
SELL_POWER_MAX_W = TOU_HOLD_POWER_W
# Programm-Modus 0x00AC–0x00B1: Bit 0–1 Laden (Netz/Generator), Bit 5 Verkaufen.
# Ohne Bit 5 entlädt Export First die Batterie nur ins Haus, nie ins Netz.
TOU_SELL_BIT = 1 << 5
_commanded_amps = 0
# Nach einem Netzsprung über den Soll bleibt die Laderampe begrenzt, bis der Zähler wieder am Soll liegt.
_charge_overshoot_hold = False
_discharge_amps = 0
# Entladegrenze der Zeitprogramme 0x009A–0x009F in W für diesen Takt. None: TOU_HOLD_POWER_W.
# Der Deye wendet sie nur mit Netz an. Ohne Netz gilt allein 0x006D, das darum offen bleibt.
_tou_throttle_w: Optional[int] = None
TOU_THROTTLE_STEP_W = 50
# "charge": Netz deckt Haus plus Netzladung, Kappung hält den Soll.
# "discharge": Haus über dem Soll, Entladestrom begrenzt, damit trotzdem der Soll vom Netz kommt.
# "feed": Einspeisung aus Batterie und PV.
_hold_mode: Optional[str] = None
_hold_target_w: Optional[int] = None
# Gescheiterter Zukauf: nicht in den Entlademodus zurückfallen.
_force_purchase_charge = False
# Geplanter Zukauf: die Kappung bleibt der Soll, keine Nachführung am springenden Zähler.
_purchase_locked = False
_peak_trim_w = 0
_peak_trim_at = 0.0


def _hold_deadband_w(soll_kw: float) -> int:
    """Totzone folgt dem Soll. 250 W machen 200 W-Halt unmöglich."""
    target_w = abs(int(round(float(soll_kw) * 1000)))
    return max(60, min(GRID_DEADBAND_W, int(round(target_w * 0.25)) or 60))


def _tou_throttle_on(settings: Optional[Dict[str, Any]]) -> bool:
    """Drosselung über die Programmleistung statt über 0x006D. Aus: alter Weg über 0x006D."""
    if not settings or "discharge_throttle_via_tou" not in settings:
        return True
    return _flag_on(settings.get("discharge_throttle_via_tou"))


def _reset_hold(target_w: Optional[int], settings: Optional[Dict[str, Any]] = None) -> None:
    global _commanded_amps, _discharge_amps, _hold_mode, _hold_target_w, _peak_trim_w, _peak_trim_at, _tou_hold_applied, _tou_soc_applied
    global _tou_throttle_w, _charge_overshoot_hold
    _commanded_amps = 0
    _charge_overshoot_hold = False
    _discharge_amps = 0
    _tou_throttle_w = None
    _hold_mode = None
    _hold_target_w = target_w
    _peak_trim_w = 0
    _peak_trim_at = time.monotonic()
    _tou_hold_applied = False
    _tou_soc_applied = None


def _grid_w(live: Optional[Dict[str, Any]]) -> Optional[int]:
    grid = None if not live else live.get("grid_kw")
    return None if grid is None else int(round(float(grid) * 1000))


def _battery_need_w(target_w: int, live: Optional[Dict[str, Any]]) -> Optional[int]:
    """Batterieleistung (Laden plus), bei der das Netz genau auf dem Soll stünde.

    Rechnet aus Netz und Batterie, nicht aus der Hauslast. PV und Mikrowechselrichter
    stecken so automatisch drin.
    """
    grid = _grid_w(live)
    battery = None if not live else live.get("battery_kw")
    if grid is None or battery is None:
        return None
    return int(round(float(battery) * 1000)) + target_w - grid


def _amps_for(watts: float, cap: int) -> int:
    if watts <= 0:
        return 0
    return max(1, min(cap, int((watts + PACK_VOLT - 1) // PACK_VOLT)))


def _grid_over_target(target_w: int, live: Optional[Dict[str, Any]]) -> bool:
    """Netzbezug liegt klar über dem Soll. Die Totzone folgt dem Soll."""
    grid = _grid_w(live)
    if grid is None:
        return False
    return int(grid) > int(target_w) + _hold_deadband_w(int(target_w) / 1000.0)


def _allowed_charge_w(target_w: int, live: Optional[Dict[str, Any]]) -> Optional[int]:
    """Ladeleistung, die den Netz-Soll nicht übersteuert.

    Unter dem Soll gilt nur der Bedarf bis zum Soll plus CHARGE_RESERVE_W.
    Die alte 4000-W-Reserve würde den Zähler um mehrere Kilowatt über den Soll heben.
    Liegt das Netz schon über dem Soll, gilt nur der Rest bis zum Soll.
    Nach einem Überschwingen bleibt die Reserve aus, bis der Zähler wieder am Soll ist.
    """
    global _charge_overshoot_hold
    need = _battery_need_w(target_w, live)
    if need is None:
        return None
    grid = _grid_w(live)
    deadband = _hold_deadband_w(int(target_w) / 1000.0)
    if _grid_over_target(target_w, live):
        _charge_overshoot_hold = True
        return max(0, int(need))
    if _charge_overshoot_hold:
        if grid is not None and abs(int(grid) - int(target_w)) <= deadband:
            _charge_overshoot_hold = False
        else:
            return max(0, int(need))
    return max(0, int(need)) + CHARGE_RESERVE_W


def _needed_charge_amps(
    target_w: int,
    live: Optional[Dict[str, Any]],
    settings: Optional[Dict[str, Any]] = None,
) -> int:
    """Netzladestrom mit begrenzter Reserve. Steigt langsam, fällt über dem Soll sofort.

    Über dem Soll fällt der Strom sofort auf den Rest bis zum Soll.
    Unter dem Soll hebt die Rampe den Strom nur um AMP_STEP_UP, damit ein
    Unterschreiten nicht wieder den vollen Ladestrom setzt.
    """
    global _commanded_amps
    charge_cap = _max_charge_a(settings)
    soc = None if not live else live.get("soc_percent")
    if soc is not None and float(soc) >= SOC_FULL:
        _commanded_amps = 0
        return 0
    allowed = _allowed_charge_w(target_w, live)
    if allowed is None:
        goal = _grid_charge_amps(target_w, charge_cap)
    else:
        goal = _amps_for(allowed, charge_cap)
    if _grid_over_target(target_w, live):
        _commanded_amps = goal
    elif goal > _commanded_amps and _charge_overshoot_hold:
        # Nach dem Überschwingen nicht sofort wieder hochziehen.
        _commanded_amps = min(goal, _commanded_amps + AMP_STEP_UP)
    elif goal >= _commanded_amps:
        _commanded_amps = goal
    else:
        _commanded_amps = max(goal, _commanded_amps - AMP_STEP_DOWN)
    return min(_commanded_amps, charge_cap)


def _trim_due() -> bool:
    global _peak_trim_at
    now = time.monotonic()
    if now - _peak_trim_at < PEAK_TRIM_EVERY_SEC:
        return False
    _peak_trim_at = now
    return True


def _track_peak_trim(target_w: int, live: Optional[Dict[str, Any]]) -> None:
    global _peak_trim_w
    if _purchase_locked:
        _peak_trim_w = 0
        return
    grid = _grid_w(live)
    if grid is None:
        return
    error = target_w - grid
    if abs(error) > 400 or abs(error) <= 25 or not _trim_due():
        return
    _peak_trim_w = max(PEAK_TRIM_MIN_W, min(PEAK_TRIM_MAX_W, _peak_trim_w + int(round(error * PEAK_TRIM_GAIN))))


def _discharge_limit_amps(
    target_w: int,
    live: Optional[Dict[str, Any]],
    settings: Optional[Dict[str, Any]] = None,
) -> int:
    """Entladewatt in einem Schritt. Positives Netz ist Bezug, negative Batterie ist Entladen.

    Entladewatt = max(0, Netz − Zukauf − Batterie). Ampere = dieser Wert / PACK_VOLT,
    gerundet, mindestens 0, höchstens die Elektriker-Decke. Fehlt Netz oder Batterie,
    bleibt der letzte Wert stehen.
    """
    global _discharge_amps
    discharge_cap = _max_discharge_a(settings)
    grid = _grid_w(live)
    battery = None if not live else live.get("battery_kw")
    if grid is None or battery is None:
        return max(0, min(discharge_cap, int(_discharge_amps)))
    battery_w = int(round(float(battery) * 1000))
    watts = max(0, int(grid) - int(target_w) - battery_w)
    amps = int(round(watts / PACK_VOLT))
    _discharge_amps = max(0, min(discharge_cap, amps))
    return _discharge_amps


def _discharge_limit_watts(
    target_w: int,
    live: Optional[Dict[str, Any]],
    settings: Optional[Dict[str, Any]] = None,
) -> int:
    """Wie _discharge_limit_amps, aber in Watt für die Programmleistung, ohne 53-W-Raster.

    Höchstens Elektriker-Decke × PACK_VOLT. Fehlt Netz oder Batterie, bleibt der letzte Wert stehen.
    """
    global _tou_throttle_w
    ceiling = _max_discharge_a(settings) * PACK_VOLT
    grid = _grid_w(live)
    battery = None if not live else live.get("battery_kw")
    if grid is None or battery is None:
        last = TOU_HOLD_POWER_W if _tou_throttle_w is None else int(_tou_throttle_w)
        return max(0, min(ceiling, last))
    battery_w = int(round(float(battery) * 1000))
    watts = max(0, min(ceiling, int(grid) - int(target_w) - battery_w))
    # Jede Änderung sind sechs Schreibbefehle. Kleine Schwankungen schreiben nicht neu,
    # sonst verwirft der SG04LP3 Teile der Folge und die Messlesung findet den Logger belegt.
    if _tou_throttle_w is None or watts == 0 or abs(watts - int(_tou_throttle_w)) >= TOU_THROTTLE_STEP_W:
        _tou_throttle_w = watts
    return _tou_throttle_w


def _choose_import_mode(
    target_w: int,
    live: Optional[Dict[str, Any]],
    settings: Optional[Dict[str, Any]] = None,
) -> str:
    global _hold_mode, _discharge_amps
    if _force_purchase_charge:
        _hold_mode = "charge"
        return "charge"
    discharge_cap = _max_discharge_a(settings)
    need = _battery_need_w(target_w, live)
    soc = None if not live else live.get("soc_percent")
    can_discharge = soc is None or float(soc) > SOC_EMPTY
    if _hold_mode not in ("charge", "discharge"):
        _hold_mode = "charge"
    if need is None:
        return _hold_mode
    grid_over = _grid_over_target(target_w, live)
    battery = None if not live else live.get("battery_kw")
    charging = battery is not None and float(battery) > 0.05
    # Über dem Soll nicht im Lademodus bleiben, nur weil die eigene Ladung need wieder nahe 0 zieht.
    # Lädt die Batterie, bleibt der Modus Laden und der Strom wird begrenzt.
    # Ohne Ladung und mit Netz über dem Soll muss entladen werden.
    if grid_over and can_discharge and not charging and need <= MODE_SWITCH_W:
        _hold_mode = "discharge"
        _discharge_amps = _amps_for(max(0, -need), discharge_cap)
        return _hold_mode
    if _hold_mode == "charge" and need < -MODE_SWITCH_W and can_discharge:
        _hold_mode = "discharge"
        _discharge_amps = _amps_for(-need, discharge_cap)
    elif _hold_mode == "discharge" and (need > MODE_SWITCH_W or not can_discharge):
        _hold_mode = "charge"
    return _hold_mode


def _configured_flow() -> Optional[Dict[str, Any]]:
    """Stromfluss mit allen Feldern je Rolle, nach der direkten Lesung."""
    try:
        from miner_flow_data import apply_direct_role_alignment, build_flow_response

        flow = build_flow_response(str(BACKEND_DIR))
        apply_direct_role_alignment(flow)
        return flow
    except Exception:
        return None


def _configured_role_kw(role: str) -> Optional[float]:
    """Summe aller Stromfluss-Felder einer Rolle."""
    try:
        from miner_flow_data import role_sum_if_present

        return role_sum_if_present(_configured_flow(), role)
    except Exception:
        return None


def _configured_house_kw() -> Optional[float]:
    """Hauslast: nur die Rollensumme Verbraucher."""
    return _configured_role_kw("verbraucher")


def _house_load_kw(live: Optional[Dict[str, Any]]) -> Optional[float]:
    """Hauslast ist der Gesamtwert „Verbrauch gesamt“."""
    if not live or live.get("load_kw") is None:
        return None
    return round(float(live["load_kw"]), 3)


def _peak_base_word(item: Dict[str, Any], peak_flags: Optional[int]) -> Optional[int]:
    """Frische Lesung, sonst die letzte Maske oder der bestätigte Merker.

    Eine fehlende Lesung darf die Kappung nicht stumm auslassen.
    """
    if peak_flags is not None:
        return int(peak_flags) & 0xFFFF
    if _last_peak_flags is not None:
        return int(_last_peak_flags) & 0xFFFF
    register = item.get("grid_peak_enable_register")
    if register is None:
        return None
    cached = _confirmed.get(int(register))
    if cached is None:
        return None
    return int(cached) & 0xFFFF


def _peak_enable_row(item: Dict[str, Any], peak_flags: Optional[int], enabled: bool = True) -> List[tuple]:
    """0x00B2 ist ein 16-Bit-Feld mit weiteren Schaltern. Nur Bit 4 ändern, nie überschreiben.

    Bei der Einspeisung muss die Spitzenkappung aus: mit gesetztem Bit 4 verkauft der
    SG04LP3 in Export First keine Batterieleistung (Firmware-Fehler, am Gerät bestätigt:
    Bit 4 gelöscht, sofort 1 kW Einspeisung ohne PV).
    Ohne vollständige Maske wird nichts geschrieben. Ein einzelnes Bit 4 würde die
    übrigen Schalter löschen.
    """
    register = item.get("grid_peak_enable_register")
    if register is None:
        return []
    base = _peak_base_word(item, peak_flags)
    mask = 1 << GRID_PEAK_ENABLE_BIT
    if base is None:
        return []
    current = bool(int(base) & mask)
    if current == enabled:
        return []
    value = int(base) | mask if enabled else int(base) & ~mask
    return [(int(register), "Grid Peak shaving enable", value & 0xFFFF)]


def _force_peak_on_row(item: Dict[str, Any], peak_flags: Optional[int]) -> List[tuple]:
    """Bit 4 auf der vollständigen bekannten Maske an schreiben.

    Unabhängig von install_peak_shaving. Ohne Maske wird das Register nicht angefasst.
    """
    register = item.get("grid_peak_enable_register")
    if register is None:
        return []
    base = _peak_base_word(item, peak_flags)
    if base is None:
        return []
    mask = 1 << GRID_PEAK_ENABLE_BIT
    return [(int(register), "Grid Peak shaving enable", (int(base) | mask) & 0xFFFF)]


def _release_flag_row(
    item: Dict[str, Any],
    peak_flags: Optional[int],
    settings: Optional[Dict[str, Any]] = None,
) -> List[tuple]:
    """Lösen: gespeicherte Bits für Spitzenkappung (Bit 4) und Export-Abschaltung (Bit 0).

    Ohne gespeicherten Stand bleibt Kappung an und die Abschaltung aus.
    Nur das gelesene Wort wird verändert. Ohne Rücklesen wird nichts geschrieben.
    """
    register = item.get("grid_peak_enable_register")
    if register is None or peak_flags is None:
        return []
    peak_on = _flag_pref(settings, "install_peak_shaving", True)
    cutoff_on = _flag_pref(settings, "install_export_cutoff", False)
    value = int(peak_flags) & 0xFFFF
    peak_mask = 1 << GRID_PEAK_ENABLE_BIT
    cutoff_mask = 1 << MICRO_EXPORT_CUTOFF_BIT
    value = (value | peak_mask) if peak_on else (value & ~peak_mask)
    value = (value | cutoff_mask) if cutoff_on else (value & ~cutoff_mask)
    value &= 0xFFFF
    if value == (int(peak_flags) & 0xFFFF):
        return []
    return [(int(register), "System work switch", value)]


def _purchase_hold_above_sockel(
    settings: Optional[Dict[str, Any]],
    live: Optional[Dict[str, Any]],
) -> bool:
    """Zukauf-Halt, der Elektrikerwerte nicht freigeben darf.

    Planung nur über dem Sockel. Linearzukauf im Fenster und auf/unter dem Sockel,
    solange der Schalter an ist und die Rampe einen Soll liefert.
    """
    if not settings or settings.get("manual_off"):
        return False
    linear = _flag_on(settings.get("linear_zukauf"))
    planning = bool(settings.get("planning_hold"))
    if not linear and not planning:
        return False
    floor = _electrician_soc_limit(settings)
    soc = _live_soc(live)
    if floor is None or soc is None:
        return False
    if planning and float(soc) > float(floor):
        return True
    if not linear:
        return False
    kw = netzbezug_soc_rampe_kw(soc, floor, _gespeicherter_max_import_w(settings))
    return kw is not None


def _sample_is_stale(live: Optional[Dict[str, Any]]) -> bool:
    """Probe älter als ein Schreibtakt. Ohne Zeitstempel gilt der übergebene Stand."""
    if not live or "sampled_at" not in live:
        return False
    try:
        age = time.time() - float(live.get("sampled_at") or 0)
    except (TypeError, ValueError):
        return True
    return age > SAMPLE_GAP_SEC


def _purchase_charge_start(soc: float) -> int:
    """Netzladestart mindestens ein Prozent über dem aktuellen Ladestand, höchstens 100."""
    return max(0, min(100, int(soc) + 1))


def _grid_collapsed_under_target(target_w: int, live: Optional[Dict[str, Any]]) -> bool:
    """Zukauf-Soll, der Zähler bleibt weit darunter.

    Netz nahe null bei 2,45 kW und 1,7 kW bei 3,2 kW Soll sind derselbe Fehlschlag.
    Ein Soll unter etwa 0,2 kW ist kein Zukauf. Ein Soll von 0,46 kW bei Netz 0
    ist ebenfalls ein Fehlschlag: die Lücke ist dann der ganze Soll, auch wenn
    sie kleiner als 1 kW ist. Sonst würde Netzladen nie eingeschaltet.
    """
    grid = _grid_w(live)
    if grid is None:
        return False
    try:
        target = int(target_w)
    except (TypeError, ValueError):
        return False
    if target < 200:
        return False
    gap = min(HOLD_COLLAPSE_GAP_W, target)
    return target - grid >= gap


def _drop_hold_confirmed(item: Dict[str, Any]) -> None:
    """Merker der Halt-Register löschen, damit ein verworfener Soll neu geschrieben wird."""
    for key in (
        "grid_charge_register",
        "grid_charge_current_register",
        "grid_charge_start_register",
        "grid_peak_power_register",
        "grid_peak_enable_register",
    ):
        raw = item.get(key)
        if raw is not None:
            _confirmed.pop(int(raw), None)
    for index in range(PROGRAM_SLOTS):
        _confirmed.pop(REG_PROGRAM_SOC + index, None)
        _confirmed.pop(REG_PROGRAM_CHARGE + index, None)


def _last_written(writes: List[tuple], address: int) -> Optional[int]:
    found: Optional[int] = None
    for addr, _name, value in writes:
        if int(addr) == int(address):
            found = int(value)
    return found


def _append_purchase_hold(
    writes: List[tuple],
    item: Dict[str, Any],
    target_w: int,
    peak_flags: Optional[int],
    settings: Optional[Dict[str, Any]],
    replace: bool,
    min_amps: int = 0,
) -> None:
    """Netzladen ein, Ladestrom, Kappungs-Watt und Bit 4. Nicht aus install_peak_shaving.

    min_amps: der Ladestrom aus dem Bedarf dieses Takts. Ein nur auf den Soll bemessener
    Strom (0,33 kW sind 9 A) nimmt den Überschuss des Mikrowechselrichters nicht auf,
    der Rest ginge ins Netz. Den Soll hält die Kappung.
    """
    enable = item.get("grid_charge_register")
    current = item.get("grid_charge_current_register")
    peak = item.get("grid_peak_power_register")
    if enable is not None and (replace or _last_written(writes, int(enable)) != 1):
        writes.append((int(enable), "Battery Grid Charging", 1))
    if current is not None and int(target_w) > 0 and (
        replace or not (_last_written(writes, int(current)) or 0) > 0
    ):
        cap = _max_charge_a(settings)
        # collapsed darf den begrenzten Ladestrom dieses Takts nicht wieder anheben.
        # Ein fehlendes 0x00B2 wird nicht mit dem vollen Soll-Strom beantwortet.
        limited = min(cap, max(0, int(min_amps)))
        amps = limited if limited > 0 else _grid_charge_amps(int(target_w), cap)
        writes.append((int(current), "Battery Grid Charging Current", max(1, amps)))
    if peak is not None and int(target_w) > 0 and (replace or _last_written(writes, int(peak)) is None):
        import_w = _install_value(settings, "install_max_import_w")
        writes.append((int(peak), "Grid Peak shaving", min(import_w, max(0, int(target_w)))))
    if item.get("max_import_register") is not None:
        writes.append(
            (
                int(item["max_import_register"]),
                "Grid Max Import power",
                max(0, _install_value(settings, "install_max_import_w") // 10),
            )
        )
    writes.extend(_force_peak_on_row(item, peak_flags))


def _import_writes(
    item: Dict[str, Any],
    target_w: int,
    live: Optional[Dict[str, Any]],
    peak_flags: Optional[int],
    immediate: bool = False,
    settings: Optional[Dict[str, Any]] = None,
) -> tuple:
    """Fester Netzbezug. Liefert (Registerzeilen, TOU-SOC, TOU-Laden).

    immediate: Börsentarif. Der eingegebene Buy-Betrag geht sofort als Netzladung
    in die Batterie, ohne Nachführung. Die Spitzenkappung lässt dafür Haus plus
    diesen Betrag zu und wird später auf das Max. Netzbezug begrenzt.
    """
    global _commanded_amps, _hold_mode, _peak_trim_w, _tou_throttle_w
    enable = item.get("grid_charge_register")
    current = item.get("grid_charge_current_register")
    if enable is None or current is None:
        return [], _bms_hold_tou_soc(settings), 1
    discharge_cap = _max_discharge_a(settings)
    charge_cap = _max_charge_a(settings)
    if immediate:
        house = _house_load_kw(live)
        house_w = 0 if house is None else max(0, int(round(house * 1000)))
        charge_w = max(0, int(target_w))
        peak_w = charge_w + house_w
        amps = _grid_charge_amps(charge_w, charge_cap)
        _commanded_amps = amps
        _hold_mode = "charge"
        _peak_trim_w = 0
    else:
        mode = _choose_import_mode(target_w, live, settings)
        if mode == "charge":
            _track_peak_trim(target_w, live)
        peak_w = max(0, int(target_w))
        amps = None
    import_w = _install_value(settings, "install_max_import_w")
    peak_w = min(import_w, max(0, int(peak_w)))
    rows: List[tuple] = []
    if item.get("work_mode_register") is not None:
        rows.append((int(item["work_mode_register"]), "Work Mode", WORK_MODE_ZERO_EXPORT_CT))
    if item.get("energy_pattern_register") is not None:
        rows.append((int(item["energy_pattern_register"]), "Energy Pattern", ENERGY_PATTERN_LOAD_FIRST))
    if item.get("solar_sell_register") is not None:
        rows.append(
            (int(item["solar_sell_register"]), "Solar Sell", _install_solar_sell(settings))
        )
    if item.get("max_import_register") is not None:
        # 0x00E9 ist die harte Max-Import-Grenze in 10-W-Schritten, nicht der Soll.
        rows.append(
            (
                int(item["max_import_register"]),
                "Grid Max Import power",
                max(0, import_w // 10),
            )
        )
    # Ein Lade-Soll lässt 0x006C auf wenigen Ampere stehen. Der Zukauf braucht die Elektriker-Decke.
    rows.append((REG_MAX_CHARGE, "Battery Max Charging Current", charge_cap))
    if item.get("time_of_use_register") is not None:
        rows.append((int(item["time_of_use_register"]), "Time of Use", TOU_WEEK_ENABLED))
    if item.get("grid_peak_power_register") is not None:
        rows.append((int(item["grid_peak_power_register"]), "Grid Peak shaving", peak_w))
    rows.extend(_force_peak_on_row(item, peak_flags))
    if immediate or mode == "charge":
        _tou_throttle_w = None
        if not immediate:
            amps = _needed_charge_amps(target_w, live, settings)
        if item.get("max_discharge_register") is not None:
            rows.append(
                (int(item["max_discharge_register"]), "Battery Max Discharging Current", discharge_cap)
            )
        rows.append((int(current), "Battery Grid Charging Current", amps))
        rows.append((int(enable), "Battery Grid Charging", 1 if amps > 0 else 0))
        return rows, 100, 1
    if _tou_throttle_on(settings):
        # Drosselung über die Programmleistung (nur mit Netz wirksam), 0x006D bleibt offen.
        _discharge_limit_watts(target_w, live, settings)
        amps = discharge_cap
    else:
        _tou_throttle_w = None
        amps = _discharge_limit_amps(target_w, live, settings)
    if item.get("max_discharge_register") is not None:
        rows.append((int(item["max_discharge_register"]), "Battery Max Discharging Current", amps))
    rows.append((int(current), "Battery Grid Charging Current", 0))
    rows.append((int(enable), "Battery Grid Charging", 0))
    # Bit 0 wäre Netzladen und sperrt die Entladung ins Haus. Entlade-Halt lässt das aus.
    return rows, _bms_hold_tou_soc(settings), 0


def _needed_discharge_amps(
    export_w: int,
    live: Optional[Dict[str, Any]],
    settings: Optional[Dict[str, Any]] = None,
) -> int:
    """Entladestrom für die Einspeisung: voll offen, die Exportgrenze 0x008F regelt.

    Ein knapper Entladestrom bindet, sobald im Haus ein Verbraucher anläuft, und die
    Einspeisung bricht ein, bis der 6-s-Takt mit den trägen HA-Werten nachgezogen hat.
    """
    global _discharge_amps
    discharge_cap = _max_discharge_a(settings)
    soc = None if not live else live.get("soc_percent")
    if soc is not None and float(soc) <= SOC_EMPTY:
        _discharge_amps = 0
        return 0
    _discharge_amps = discharge_cap
    return _discharge_amps


def _feed_writes(
    item: Dict[str, Any],
    export_w: int,
    live: Optional[Dict[str, Any]],
    settings: Dict[str, Any],
    peak_flags: Optional[int] = None,
) -> tuple:
    """Feste Einspeisung: Export First, Batterie entlädt über die Zeitschaltuhr,
    Export Surplus Power deckelt auf den Soll. Liefert (Registerzeilen, TOU-SOC, TOU-Laden)."""
    global _hold_mode, _tou_throttle_w
    _hold_mode = "feed"
    _tou_throttle_w = None
    rows: List[tuple] = []
    current = item.get("grid_charge_current_register")
    enable = item.get("grid_charge_register")
    if item.get("sell_power_register") is None or item.get("work_mode_register") is None:
        return rows, _bms_hold_tou_soc(settings), 0
    # Export Surplus Power hält am SG04LP3 auf ±30 W genau. Jede Absenkung des Registers
    # lässt den Export für 20 s bis an den Entladestrom hochlaufen (gemessen: 3045 -> 3030 W
    # ergab 5,5 kW Einspeisung). Darum fest auf den Soll, keine Nachführung.
    sell_w = max(0, min(_max_sell_w(settings), export_w))
    if current is not None:
        rows.append((int(current), "Battery Grid Charging Current", 0))
    if enable is not None:
        rows.append((int(enable), "Battery Grid Charging", 0))
    rows.append((int(item["work_mode_register"]), "Work Mode", WORK_MODE_EXPORT_FIRST))
    if item.get("energy_pattern_register") is not None:
        rows.append((int(item["energy_pattern_register"]), "Energy Pattern", ENERGY_PATTERN_LOAD_FIRST))
    if item.get("solar_sell_register") is not None:
        # Einspeise-Halt braucht Solar Sell an; Elektriker-Soll sonst beibehalten.
        sell = max(SOLAR_SELL_ON, _install_solar_sell(settings))
        rows.append((int(item["solar_sell_register"]), "Solar Sell", sell))
    rows.append((int(item["sell_power_register"]), "Export Surplus Power", sell_w))
    if item.get("time_of_use_register") is not None:
        rows.append((int(item["time_of_use_register"]), "Time of Use", TOU_WEEK_ENABLED))
    if item.get("grid_peak_power_register") is not None:
        rows.append((int(item["grid_peak_power_register"]), "Grid Peak shaving", _idle_peak_w(settings)))
    rows.extend(_peak_enable_row(item, peak_flags, enabled=False))
    if item.get("max_import_register") is not None:
        rows.append((int(item["max_import_register"]), "Grid Max Import power", (_idle_peak_w(settings) + 9) // 10))
    if item.get("max_discharge_register") is not None:
        amps = _needed_discharge_amps(export_w, live, settings)
        if _tou_throttle_on(settings) and amps == 0:
            # Leerer Akku: Halt über die Programmleistung, 0x006D bleibt für den Notstrom offen.
            _tou_throttle_w = 0
            amps = _max_discharge_a(settings)
        rows.append((int(item["max_discharge_register"]), "Battery Max Discharging Current", amps))
    # Ein Lade-Soll lässt 0x006C auf wenigen Ampere stehen. Die Einspeisung stellt die Decke zurück.
    rows.append((REG_MAX_CHARGE, "Battery Max Charging Current", _max_charge_a(settings)))
    return rows, _bms_hold_tou_soc(settings), TOU_SELL_BIT


def _tou_program_writes(
    item: Dict[str, Any],
    tou_soc: int,
    charging: int,
    with_power: bool,
    settings: Optional[Dict[str, Any]] = None,
    power_w: Optional[int] = None,
) -> List[tuple]:
    if item.get("time_of_use_register") is None:
        return []
    # Kein fester 20-%-Boden mehr: der Elektriker-Sock% darf darunter liegen.
    value = max(0, min(100, int(tou_soc)))
    # Halt schreibt 12000 W, gedrosselt power_w. Die Elektriker-Programmleistung ist nur die Decke darüber.
    power = TOU_HOLD_POWER_W if power_w is None else max(0, int(power_w))
    rows: List[tuple] = []
    for index in range(6):
        if with_power:
            rows.append((0x009A + index, f"Program {index + 1} Power", power))
        rows.append((0x00A6 + index, f"Program {index + 1} SOC", value))
        rows.append((0x00AC + index, f"Program {index + 1} Mode", int(charging)))
    return rows


def _phrase(address: int, name: str, value: int) -> str:
    return f"Register {int(address)} (0x{int(address):04X}, {name}), Wert {int(value)}"


def _send_holding(host: str, port: int, unit: int, serial: int, address: int, value: int) -> None:
    """Ein Holding-Register. Am Solarman-Logger Funktionscode 16, sonst Funktionscode 6.

    Der Logger beantwortet parallel die Abfragen von Home Assistant und verwirft dabei
    gelegentlich einen Rahmen. Darum bis zu drei Versuche.
    """
    for attempt in range(3):
        try:
            if int(port) == 8899 or serial:
                if not serial:
                    raise OSError("Solarman-Seriennummer fehlt")
                write_solarman_multiple(host, port, unit, serial, address, value)
            else:
                write_register(host, port, unit, address, value)
            return
        except OSError:
            if attempt == 2:
                raise
            time.sleep(0.5)


def _persist_release_flag(pending: bool) -> None:
    """Nur das Freigabe-Flag schreiben. Ein alter Tick darf real_mode nicht zurücksetzen."""
    fresh = load_settings()
    before = dict(fresh)
    if bool(fresh.get("release_pending")) == bool(pending):
        return
    fresh["release_pending"] = bool(pending)
    _persist_settings(fresh)
    _audit_flag_changes(before, fresh, "persist_release_flag")


def _mark_release_pending(settings: Dict[str, Any]) -> None:
    if settings.get("release_pending"):
        return
    settings["release_pending"] = True
    _persist_release_flag(True)


def _clear_release_pending(settings: Dict[str, Any]) -> None:
    if not settings.get("release_pending"):
        return
    settings["release_pending"] = False
    _persist_release_flag(False)


def _release_on_cooldown() -> bool:
    return time.monotonic() < _release_cooldown_until


def _start_release_cooldown() -> None:
    global _release_cooldown_until, _release_attempts, _release_sent, _needs_release
    _release_cooldown_until = time.monotonic() + RELEASE_COOLDOWN_SEC
    _release_attempts = 0
    _needs_release = False
    _release_sent = True


# Soll und gelesener Abstand beim Abbruch. Gleicher Stand startet keine neue Freigabe.
# Ein Prozessneustart löscht beides, dann darf die Drift-Prüfung einmal nachziehen.
_release_block_key: Optional[tuple] = None
_release_block_gap: Optional[tuple] = None


def _release_due(settings: Dict[str, Any]) -> bool:
    return bool(_needs_release or settings.get("release_pending"))


_last_drift_release = 0.0
_last_drift_check = 0.0
DRIFT_RELEASE_GAP_SEC = 60.0


def _register_text_missing(raw: Any) -> bool:
    return str(raw or "").strip().lower() in ("", "none", "unavailable", "unknown", "n/a")


def _registers_readable(regs: Optional[Dict[str, Any]]) -> bool:
    """Unlesbare Sollwerte dürfen keine Freigabe-Schreibungen auslösen.

    Geprüft werden die drei Register der direkten Solarman-Lesung:
    Exportgrenze, Entladestrom, Solar Sell.
    """
    if not regs:
        return False
    for key in ("solar_sell", "max_export_w", "max_discharge_a"):
        if _register_text_missing(regs.get(key)):
            return False
    return True


def _release_settings_key(settings: Optional[Dict[str, Any]]) -> tuple:
    """BMS, Spitze, Solar Sell und Modus. Das ist der Zustand, der eine neue Freigabe rechtfertigt."""
    data = settings or {}
    return (
        bool(data.get("real_mode")),
        int(_idle_peak_w(data)),
        int(_install_solar_sell(data)),
        int(_idle_work_mode(data)),
        int(_idle_energy_pattern(data)),
    )


def _observed_gap(regs: Optional[Dict[str, Any]]) -> tuple:
    if not _registers_readable(regs):
        return ("unreadable",)
    sell = str((regs or {}).get("solar_sell") or "").strip().lower()
    export_w = str((regs or {}).get("max_export_w") or "").strip()
    discharge_a = str((regs or {}).get("max_discharge_a") or "").strip()
    powers = (regs or {}).get("program_powers")
    if isinstance(powers, (list, tuple)):
        power_key = tuple(str(item) for item in powers)
    else:
        power_key = (str((regs or {}).get("program_power") or "").strip(),)
    tou = str((regs or {}).get("time_of_use") or "").strip()
    return (sell, export_w, discharge_a, power_key, tou)


def _clear_release_block() -> None:
    global _release_block_key, _release_block_gap
    _release_block_key = None
    _release_block_gap = None


def _remember_release_block(settings: Dict[str, Any]) -> None:
    global _release_block_key, _release_block_gap
    _release_block_key = _release_settings_key(settings)
    try:
        regs = read_register_state()
    except Exception:
        regs = None
    _release_block_gap = _observed_gap(regs)


def _release_loop_locked(settings: Dict[str, Any], regs: Optional[Dict[str, Any]] = None) -> bool:
    """True, solange seit dem Abbruch weder Soll noch Abstand neu sind.

    Ohne Register zählt schon derselbe Soll: die Schleife gibt nicht mehr dauernd frei.
    Mit Register nur, wenn auch der gelesene Abstand gleich geblieben ist.
    """
    if _release_block_key is None:
        return False
    if _release_settings_key(settings) != _release_block_key:
        return False
    if regs is None:
        return True
    return _observed_gap(regs) == _release_block_gap


def _sell_is_on(raw: Any) -> Optional[bool]:
    text = str(raw or "").strip().lower()
    if text in ("on", "1", "true"):
        return True
    if text in ("off", "0", "false"):
        return False
    return None


def _register_number(raw: Any) -> Optional[float]:
    try:
        return float(str(raw).replace(",", ".").strip())
    except (TypeError, ValueError):
        return None


def _expected_register_targets(settings: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Soll für Exportgrenze, Entladestrom und Solar Sell.

    Während eines Lade-Solls sind das 0 W, der Lade-Soll-Entladestrom und Solar Sell aus.
    Sonst der gespeicherte Elektrikerstand.
    """
    if (settings or {}).get("surplus_charge_hold"):
        return {"max_export_w": 0, "max_discharge_a": _surplus_discharge_a(settings), "solar_sell_on": False}
    powers = _coerce_program_list((settings or {}).get("program_power"))
    if not powers:
        powers = [_idle_tou_power_w(settings)] * PROGRAM_SLOTS
    return {
        "max_export_w": _max_sell_w(settings),
        "max_discharge_a": _max_discharge_a(settings),
        "solar_sell_on": bool(_install_solar_sell(settings)),
        "program_power": list(powers),
        "time_of_use": _install_time_of_use(settings),
    }


def _registers_match_targets(regs: Dict[str, Any], expected: Dict[str, Any]) -> bool:
    export_w = _register_number(regs.get("max_export_w"))
    discharge_a = _register_number(regs.get("max_discharge_a"))
    sell_on = _sell_is_on(regs.get("solar_sell"))
    if export_w is None or discharge_a is None or sell_on is None:
        return False
    matched = (
        abs(export_w - float(expected["max_export_w"])) <= 1.0
        and abs(discharge_a - float(expected["max_discharge_a"])) <= 0.0
        and sell_on is bool(expected["solar_sell_on"])
    )
    if not matched:
        return False
    powers = regs.get("program_powers")
    expected_powers = expected.get("program_power") or []
    if isinstance(powers, (list, tuple)) and expected_powers:
        if len(powers) != len(expected_powers):
            return False
        for actual, wanted in zip(powers, expected_powers):
            number = _register_number(actual)
            if number is None or abs(number - float(wanted)) > 1.0:
                return False
    elif not _register_text_missing(regs.get("program_power")) and expected_powers:
        number = _register_number(regs.get("program_power"))
        wanted = float(expected_powers[4] if len(expected_powers) > 4 else expected_powers[-1])
        if number is None or abs(number - wanted) > 1.0 or number <= 1.0:
            return False
    if regs.get("time_of_use") not in (None, "") and expected.get("time_of_use") is not None:
        tou = _register_number(regs.get("time_of_use"))
        if tou is None or int(tou) != int(expected["time_of_use"]):
            return False
    return True


def _normalbetrieb_drift(
    settings: Optional[Dict[str, Any]] = None,
    regs: Optional[Dict[str, Any]] = None,
) -> bool:
    """True, wenn Exportgrenze, Entladestrom, Solar Sell, Programmleistung oder TOU nicht zum Soll passen.

    Der Soll ist das Lade-Soll, solange es gehalten wird, sonst der Elektrikerstand.
    Die Werte kommen aus der direkten Solarman-Lesung.
    """
    if regs is None:
        regs = read_register_state()
    if not _registers_readable(regs):
        return False
    return not _registers_match_targets(regs, _expected_register_targets(settings))


def _queue_release_if_drift(settings: Dict[str, Any]) -> bool:
    """Freigabe anstoßen, wenn Export, Entladen, Solar Sell, Programmleistung oder TOU abweichen.

    Läuft auch nach electrician_restore_done weiter, damit 0-W-Programmleistung oder abgeschaltetes TOU erkannt und korrigiert wird.
    """
    global _last_drift_release, _last_drift_check, _release_sent
    if settings.get("surplus_charge_hold"):
        return False
    if settings.get("real_mode") or settings.get("release_pending"):
        return False
    now = time.monotonic()
    if now - _last_drift_check < DRIFT_RELEASE_GAP_SEC:
        return False
    _last_drift_check = now
    try:
        regs = read_register_state()
    except Exception:
        regs = None
    extra = None
    try:
        extra = _read_audit_registers(settings)
    except Exception:
        extra = None
    if extra:
        regs = dict(regs or {})
        regs["program_powers"] = extra.get("program_powers")
        regs["time_of_use"] = extra.get("time_of_use")
        if extra.get("max_discharge_a") is not None and _register_text_missing(regs.get("max_discharge_a")):
            regs["max_discharge_a"] = extra.get("max_discharge_a")
    # Unveränderter Abstand nach dem Abbruch bleibt liegen. Neustart ohne Merker,
    # neuer Soll oder ein anderer gelesener Abstand dürfen weiter anstoßen.
    if _release_loop_locked(settings, regs):
        return False
    if not _normalbetrieb_drift(settings, regs):
        return False
    _clear_release_block()
    _last_drift_release = now
    _release_sent = False
    settings["electrician_restore_done"] = False
    try:
        save_settings({"electrician_restore_done": False})
    except Exception:
        pass
    _mark_release_pending(settings)
    _audit_write({"kind": "drift", "trigger": "normalbetrieb_drift", "release_pending": True})
    return True


def _live_soc(live: Optional[Dict[str, Any]]) -> Optional[float]:
    """Ladestand aus dem übergebenen Live-Wert, sonst aus Home Assistant."""
    if live is None:
        live = read_live()
    if not live:
        return None
    return _parse_soc(live.get("soc_percent"))


SOCK_SOC_MISSING = (
    "Sock%-Werte fehlen. Bitte Programm 1–6 Sock% unter den Elektrikerwerten lesen oder speichern."
)
SOCK_SOC_CONFLICT = (
    "Bitte legen Sie für alle SOC-Programme denselben Sock%-Wert fest."
)


def _program_sock_values(settings: Optional[Dict[str, Any]]) -> Optional[List[int]]:
    """Die sechs gespeicherten Programm-Sock%-Werte, oder None wenn unvollständig."""
    return _coerce_program_list((settings or {}).get("program_soc"), highest=100)


def _program_soc_floor(settings: Optional[Dict[str, Any]]) -> Optional[int]:
    """Niedrigster Sock%-Wert. Nur Hilfsanzeige; die BMS-Schwelle braucht einheitliche Werte."""
    socs = _program_sock_values(settings)
    if not socs:
        return None
    return min(socs)


def sock_soc_status(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Einheitlicher Sock% für BMS-Stopp/Wiederanlauf aus Programm 1–6.

    Unterschiedliche Werte sind ungültig: dann keine Schaltschwelle und eine Fehlermeldung.
    """
    socs = _program_sock_values(settings)
    if not socs:
        return {"ok": False, "sock_soc": None, "message": SOCK_SOC_MISSING}
    unique = sorted(set(int(item) for item in socs))
    if len(unique) > 1:
        return {"ok": False, "sock_soc": None, "message": SOCK_SOC_CONFLICT}
    return {"ok": True, "sock_soc": unique[0], "message": ""}


def _bms_hold_tou_soc(settings: Optional[Dict[str, Any]] = None) -> int:
    """TOU-SOC beim Halt/Entladen: Elektriker-Sock%, sonst die gespeicherte Vorgabe."""
    status = sock_soc_status(settings)
    if status.get("ok") and status.get("sock_soc") is not None:
        return int(status["sock_soc"])
    return _idle_tou_soc(settings)


def _hhmm_minutes(raw: Any) -> Optional[int]:
    """Deye-Startzeit: Stunde mal 100 plus Minute, zum Beispiel 830 = 08:30."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    hour, minute = divmod(value, 100)
    if hour > 23 or minute > 59:
        return None
    return hour * 60 + minute


def _active_program_index(settings: Optional[Dict[str, Any]], now: Optional[datetime] = None) -> Optional[int]:
    """Slot, dessen Startzeit gerade gilt. Zeiten kommen aus dem Snapshot, Uhr aus Europe/Vienna."""
    times = _coerce_program_list((settings or {}).get("program_time"))
    if not times:
        return None
    moment = now or datetime.now(TZ)
    now_m = moment.hour * 60 + moment.minute
    best_index: Optional[int] = None
    best_start: Optional[int] = None
    latest_index: Optional[int] = None
    latest_start: Optional[int] = None
    for index, raw in enumerate(times):
        start = _hhmm_minutes(raw)
        if start is None:
            continue
        if latest_start is None or start > latest_start or (start == latest_start and index > (latest_index or 0)):
            latest_start = start
            latest_index = index
        if start <= now_m and (
            best_start is None or start > best_start or (start == best_start and index > (best_index or 0))
        ):
            best_start = start
            best_index = index
    if best_index is not None:
        return best_index
    return latest_index


def _active_program_soc(settings: Optional[Dict[str, Any]], now: Optional[datetime] = None) -> Optional[int]:
    """Sock% des Zeitslots. Die BMS-Schaltschwelle nutzt sock_soc_status, nicht diesen Wert."""
    socs = _program_sock_values(settings)
    index = _active_program_index(settings, now)
    if socs is None or index is None:
        return None
    return socs[index]


def _electrician_soc_limit(
    settings: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> Optional[int]:
    """BMS-Schaltschwelle: einheitlicher Sock% aus Programm 1–6.

    Aus bei oder unter diesem Wert, wieder Ein darüber. Fehlen Werte oder sind sie
    unterschiedlich, gibt es keine Schwelle — dann darf BMS nicht schreiben.
    """
    del now
    status = sock_soc_status(settings)
    if not status.get("ok") or status.get("sock_soc") is None:
        return None
    return int(status["sock_soc"])


def _soc_floor_hit(
    settings: Optional[Dict[str, Any]],
    live: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> bool:
    """Schreiben stoppen: kein Snapshot, kein Ladestand, oder Ladestand auf/unter der Elektrikergrenze."""
    floor = _electrician_soc_limit(settings, now)
    soc = _live_soc(live)
    if floor is None or soc is None:
        return True
    return soc <= float(floor)


def _soc_limit_blocks(
    settings: Optional[Dict[str, Any]],
    live: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> bool:
    """Nur eine bekannte Grenze bei bekanntem Ladestand. Fehlende Werte verriegeln nichts."""
    floor = _electrician_soc_limit(settings, now)
    soc = _live_soc(live)
    if floor is None or soc is None:
        return False
    return soc <= float(floor)


def _planning_enabled() -> bool:
    try:
        from energie_steuerung import load_settings as energy_settings

        return bool(energy_settings().get("algorithmische_planung"))
    except Exception:
        return False


def _runner_enabled() -> bool:
    """True, sobald Planung, Energiegemeinschaft oder Börsentarif an ist.

    Sind alle drei aus, darf der Grundverbrauchslauf Zukauf und Einspeisung
    nicht ins Register schreiben. Eingetragene Handwerte bleiben stehen.
    """
    try:
        from energie_steuerung import load_settings as energy_settings

        data = energy_settings()
    except Exception:
        return False
    return bool(
        data.get("algorithmische_planung")
        or data.get("gemeinschaft_nutzen")
        or data.get("boersentarif_nutzen")
    )


def _resume_ready(
    settings: Optional[Dict[str, Any]],
    live: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> bool:
    """Wieder an, sobald der Ladestand über dem einheitlichen Sock% liegt und die Planung an ist.

    Der Stopp bleibt bei oder unter dem Sock%-Wert, oder wenn der Schalter
    „Planung, keine Netzspitzen“ aus ist. Darüber startet BMS wieder wie bisher.
    """
    if not settings or not settings.get("soc_stop"):
        return False
    if not _planning_enabled():
        return False
    floor = _electrician_soc_limit(settings, now)
    soc = _live_soc(live)
    if floor is None or soc is None:
        return False
    return soc > float(floor)


def _should_autocapture(previous_serial: int, new_serial: int, settings: Optional[Dict[str, Any]]) -> bool:
    """Einmal lesen, wenn der Steuer-Logger neu gebunden wird. Nicht bei bekanntem, schon gepaartem Gerät."""
    try:
        previous = int(previous_serial or 0)
        new = int(new_serial or 0)
    except (TypeError, ValueError):
        return False
    if not new:
        return False
    data = settings or {}
    if data.get("install_captured") and int(data.get("install_captured_serial") or 0) == new:
        return False
    # Bekannte Seriennummer ohne Snapshot: nicht hier bei jedem Tracking.
    # Den einmaligen Versuch macht maybe_autocapture_install, solange BMS nicht schreibt.
    if previous == new and previous != 0 and not data.get("install_captured"):
        return False
    return previous != new


def _reset_install_autocapture() -> None:
    _autocapture_failures.clear()
    _autocapture_retry_at.clear()
    _autocapture_done.clear()


def _install_snapshot_valid(settings: Optional[Dict[str, Any]]) -> bool:
    """Gültig nur mit gesetztem Merker, passender Seriennummer und sechs vollständigen Programmen."""
    data = settings or {}
    if not data.get("install_captured"):
        return False
    try:
        captured = int(data.get("install_captured_serial") or 0)
        logger = int(data.get("logger_serial") or 0)
    except (TypeError, ValueError):
        return False
    if not captured or captured != logger:
        return False
    for key, highest in (
        ("program_soc", 100),
        ("program_power", 65535),
        ("program_charging", 65535),
        ("program_time", 65535),
    ):
        if _coerce_program_list(data.get(key), highest=highest) is None:
            return False
    return True


def maybe_autocapture_install(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Einmal Elektrikerwerte lesen, wenn für diese Seriennummer noch kein gültiger Stand da ist.

    Nach Erfolg nie wieder, auch nicht beim nächsten Prozessstart. Ein Lesefehler wird
    gemerkt und genau einmal später nachgezogen, nicht bei jedem Writer-Tick.
    Während real_mode oder release_pending stehen Stellwerte in den Registern, dann nicht lesen.
    """
    if settings is None:
        settings = load_settings()
    if _install_snapshot_valid(settings):
        return settings
    if _bms_is_writing(settings):
        return settings
    try:
        serial = int(settings.get("logger_serial") or 0)
    except (TypeError, ValueError):
        return settings
    if not serial or serial in _autocapture_done:
        return settings
    failures = _autocapture_failures.get(serial, 0)
    if failures >= 2:
        return settings
    if failures == 1 and time.monotonic() < _autocapture_retry_at.get(serial, 0.0):
        return settings
    fresh = load_settings()
    if _install_snapshot_valid(fresh):
        _autocapture_done.add(serial)
        return fresh
    if _bms_is_writing(fresh):
        return fresh
    try:
        fresh_serial = int(fresh.get("logger_serial") or 0)
    except (TypeError, ValueError):
        fresh_serial = 0
    if fresh_serial and fresh_serial != serial:
        serial = fresh_serial
        if serial in _autocapture_done or _autocapture_failures.get(serial, 0) >= 2:
            return fresh
    result = capture_install_from_inverter()
    if result.get("skipped"):
        return fresh
    if result.get("ok"):
        saved = result.get("settings") or load_settings()
        if _install_snapshot_valid(saved):
            done = int(saved.get("install_captured_serial") or serial)
            _autocapture_done.add(done)
            _autocapture_failures.pop(serial, None)
            _autocapture_retry_at.pop(serial, None)
            return saved
    _autocapture_failures[serial] = failures + 1
    if failures + 1 == 1:
        _autocapture_retry_at[serial] = time.monotonic() + AUTOCAPTURE_RETRY_SEC
    return fresh


def _writer_serial(settings: Dict[str, Any]) -> int:
    link = resolve_ha_link(str(settings.get("inverter") or ""), settings.get("known_entry_ids") or [])
    serial = int(link.get("serial") or 0) if link else 0
    if serial:
        return serial
    try:
        return int(settings.get("logger_serial") or 0)
    except (TypeError, ValueError):
        return 0


def _read_holding_retry(settings: Dict[str, Any], serial: int, address: int) -> int:
    host = settings.get("modbus_host") or ""
    port = int(settings.get("modbus_port") or 0)
    unit = int(settings.get("modbus_unit") or 1)
    last: Optional[BaseException] = None
    for _attempt in range(3):
        try:
            return read_holding(host, port, unit, serial, address)
        except OSError as exc:
            last = exc
            # Ein abgelaufener Wartezyklus ist schon die Antwort. Nicht noch zweimal vier Sekunden.
            if str(exc) == "keine passende Logger-Antwort":
                break
            time.sleep(0.3)
    raise OSError(str(last or "Lesen fehlgeschlagen"))


def _program_restore_rows(
    settings: Optional[Dict[str, Any]],
    keep_cloud_charge: bool = False,
) -> List[tuple]:
    """Gespeicherte Programmziele. Ohne Snapshot nichts schreiben, insbesondere nicht SOC 20.

    keep_cloud_charge: Programm-Laden nicht auf den Snapshot-Nullwert setzen. Ein
    Zwangsladen aus der Deye-App bleibt sonst nur wenige Sekunden an.
    """
    if not settings:
        return []
    socs = _coerce_program_list(settings.get("program_soc"), highest=100)
    powers = _coerce_program_list(settings.get("program_power"))
    charges = _coerce_program_list(settings.get("program_charging"))
    if not socs or not powers or not charges:
        return []
    rows: List[tuple] = []
    for index in range(PROGRAM_SLOTS):
        rows.append((REG_PROGRAM_POWER + index, f"Program {index + 1} Power", powers[index]))
        rows.append((REG_PROGRAM_SOC + index, f"Program {index + 1} SOC", socs[index]))
        charge = int(charges[index])
        if keep_cloud_charge and charge == 0:
            continue
        rows.append((REG_PROGRAM_CHARGE + index, f"Program {index + 1} Charging", charge))
    return rows


# Ein Abruf je zusammenhängendem Block. Die Verbindung bleibt für das ganze Lesen offen.
_CAPTURE_SPANS = (
    (0x0068, 1),
    (0x006C, 2),
    (0x0073, 3),
    (0x0080, 5),
    (0x008D, 2),
    (0x008F, 3),
    (0x0092, 1),
    (REG_PROGRAM_TIME, 12),
    (REG_PROGRAM_SOC, 12),
    (0x00B2, 1),
    (0x00BF, 1),
    (REG_MAX_IMPORT, 1),
)


class _LoggerRead:
    """Eine TCP-Verbindung für mehrere Solarman-Leseabrufe."""

    def __init__(self, sock: socket.socket, host: str, port: int, unit: int, serial: int) -> None:
        self.sock = sock
        self.host = host
        self.port = port
        self.unit = unit
        self.serial = serial

    @classmethod
    def connect(cls, settings: Dict[str, Any], serial: int) -> "_LoggerRead":
        host = str(settings.get("modbus_host") or settings.get("logger_ip") or "")
        port = int(settings.get("modbus_port") or 0)
        unit = int(settings.get("modbus_unit") or 1)
        sock = socket.create_connection((host, port), timeout=4.0)
        return cls(sock, host, port, unit, serial)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def reconnect(self) -> None:
        self.close()
        self.sock = socket.create_connection((self.host, self.port), timeout=4.0)

    def read_span(self, address: int, count: int, attempts: int = 3, timeout: float = 4.0) -> List[int]:
        """Ein Block. Antwortet der Logger nicht, neue Verbindung und noch einmal.

        Das gilt für jeden Logger, nicht für eine feste IP. Ein stiller erster
        Versuch ist kein endgültiger Fehler.
        """
        error: Optional[BaseException] = None
        for _attempt in range(max(1, int(attempts))):
            try:
                return read_solarman_span(
                    self.host,
                    self.port,
                    self.unit,
                    self.serial,
                    address,
                    count,
                    sock=self.sock,
                    timeout=timeout,
                )
            except OSError as exc:
                error = exc
                try:
                    self.reconnect()
                except OSError as reconnect_error:
                    error = reconnect_error
        raise OSError(str(error or "keine passende Logger-Antwort"))


def _stable_span(link: _LoggerRead, address: int, count: int) -> List[int]:
    """Einzeln gelesene Register zweimal holen. Home Assistant schickt dieselben Längen mit."""
    words = link.read_span(address, count)
    if int(count) != 1:
        return words
    again = link.read_span(address, count)
    if again == words:
        return words
    third = link.read_span(address, count)
    if third == again:
        return third
    return words


def _capture_register_map(link: _LoggerRead) -> Dict[int, int]:
    values: Dict[int, int] = {}
    for address, count in _CAPTURE_SPANS:
        words = _stable_span(link, address, count)
        for offset, word in enumerate(words):
            values[address + offset] = int(word)
    return values


def capture_install_from_inverter() -> Dict[str, Any]:
    """Elektrikerwerte und die sechs Programme einmal vom Wechselrichter lesen.

    Lesen geht immer, auch bei einem anderen Modell und auch unter 20 Prozent.
    Gespeichert als Elektrikerstand wird nur, solange BMS nicht schreibt. Sonst blieben
    die Stellwerte der Schleife als Original stehen und kämen beim Abschalten zurück.
    Eine Verbindung liest benachbarte Register zusammen.
    """
    settings = load_settings()
    writing = _bms_is_writing(settings)
    host = settings.get("modbus_host") or settings.get("logger_ip") or ""
    with _logger_io:
        serial = _serial_for_logger(host, _writer_serial(settings), settings, refresh=True)
        if not host or not serial:
            return {
                "ok": False,
                "message": "Kein Steuer-Logger mit Seriennummer. Zuerst den Wechselrichter hinzufügen.",
            }
        link: Optional[_LoggerRead] = None
        try:
            link = _LoggerRead.connect(settings, serial)
            values = _capture_register_map(link)
            updates: Dict[str, Any] = {}
            for key, (address, scale) in INSTALL_REGISTER_SCALE.items():
                updates[key] = int(values[address]) * int(scale)
            updates["program_time"] = [int(values[REG_PROGRAM_TIME + index]) for index in range(PROGRAM_SLOTS)]
            updates["program_power"] = [int(values[REG_PROGRAM_POWER + index]) for index in range(PROGRAM_SLOTS)]
            updates["program_soc"] = [int(values[REG_PROGRAM_SOC + index]) for index in range(PROGRAM_SLOTS)]
            updates["program_charging"] = [int(values[REG_PROGRAM_CHARGE + index]) for index in range(PROGRAM_SLOTS)]
            zero_export = int(values[0x0068])
            if zero_export >= 0x8000:
                zero_export -= 0x10000
            updates["idle_grid_w"] = _idle_grid_w({"idle_grid_w": zero_export})
            updates["idle_energy_pattern"] = _idle_energy_pattern({"idle_energy_pattern": int(values[0x008D])})
            updates["idle_work_mode"] = _idle_work_mode({"idle_work_mode": int(values[0x008E])})
            updates["idle_peak_w"] = _idle_peak_w({"idle_peak_w": int(values[0x00BF])})
            updates["install_time_of_use"] = int(values[0x0092])
            updates["install_grid_charge"] = int(values[0x0082])
            updates["install_grid_charge_a"] = int(values[0x0080])
            updates["install_microinverter"] = int(values[0x0084])
            switch = int(values[0x00B2])
            updates["install_peak_shaving"] = 1 if switch & (1 << GRID_PEAK_ENABLE_BIT) else 0
            updates["install_export_cutoff"] = 1 if switch & (1 << MICRO_EXPORT_CUTOFF_BIT) else 0
            updates["install_captured"] = True
            updates["install_captured_serial"] = serial
        except OSError as exc:
            outcome = {"ok": False, "message": f"Elektrikerwerte konnten nicht gelesen werden: {exc}"}
        else:
            if writing:
                shown = dict(settings)
                shown.update(updates)
                outcome = {
                    "ok": True,
                    "saved": False,
                    "message": (
                        "Vom Wechselrichter gelesen. Der gespeicherte Elektrikerstand bleibt, "
                        "solange BMS schreibt."
                    ),
                    "settings": shown,
                }
            else:
                saved = save_settings(updates)
                outcome = {
                    "ok": True,
                    "saved": True,
                    "message": "Elektrikerwerte vom Wechselrichter gelesen.",
                    "settings": saved,
                }
        finally:
            if link is not None:
                link.close()
        return outcome


def _stopped_for_soc(
    settings: Dict[str, Any],
    live: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Settings, wenn der Hold nicht schreiben darf. Nur der Sockel stoppt.

    Ein noch gesetztes soc_stop über dem Sockel bricht Planung und Linearzukauf
    nicht ab. Sonst bleibt der Zukauf aus, obwohl der Ladestand im Fenster liegt.
    Mit angeschaltetem Linearzukauf auf oder unter dem Sockel kein Stopp: dort
    fordert die Rampe vollen Zukauf, bis der Ladestand wieder über dem Sockel liegt.
    """
    floor = _electrician_soc_limit(settings, now)
    soc = _live_soc(live)
    if floor is not None and soc is None:
        # Kurz kein Ladestand, zum Beispiel direkt nach dem Start. Nicht verriegeln.
        return settings
    if floor is not None and soc is not None and soc <= float(floor):
        if _linear_window_kw(settings, live, now) is not None:
            return None
        if settings.get("real_mode") or not settings.get("soc_stop"):
            return save_settings({"real_mode": False, "soc_stop": True})
        return settings
    return None


def apply_soc_gate(
    settings: Dict[str, Any],
    live: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Vor den Holds: Stopp merken oder den automatischen Wiederanlauf freigeben.

    Einheitlicher Sock% steuert Aus (<=) und Ein (>). Fehlen oder widersprechen sich
    die Programm-Sock%-Werte, bleibt Schreiben aus. Ein kurz fehlender Ladestand
    schaltet das Häkchen nicht aus. release_pending hält den Wiederanlauf nicht fest,
    sobald der Ladestand über der Grenze liegt.
    Mit Linearzukauf im Fenster oder auf/unter dem Sockel bleibt Schreiben an;
    die Elektriker-Freigabe wartet, bis der Schalter aus ist oder kein linearer
    Halt mehr gefordert wird.
    Das Rückschreiben der Elektrikerwerte läuft einmal, mit Prüfrunden zu drei
    Versuchen, bis die Register stimmen. Danach wird bei gleichem Sockmin nicht
    noch einmal geschrieben.
    """
    global _soc_floor_released
    floor = _electrician_soc_limit(settings, now)
    soc = _live_soc(live)
    if floor is not None and soc is not None and soc > float(floor):
        _soc_floor_released = False
    sock = sock_soc_status(settings)
    if not sock.get("ok"):
        if settings.get("real_mode") or not settings.get("soc_stop"):
            return save_settings({"real_mode": False, "soc_stop": True})
        return settings
    linear_kw = _linear_window_kw(settings, live, now)
    if settings.get("soc_stop"):
        # Planung über dem Sockel, oder Linearzukauf im Fenster/unter dem Sockel:
        # der Stopp darf den Halt nicht festhalten.
        if _resume_ready(settings, live, now) or linear_kw is not None:
            return save_settings({"soc_stop": False})
        if settings.get("real_mode") and _soc_limit_blocks(settings, live, now):
            return save_settings({"real_mode": False, "soc_stop": True})
        return settings
    if settings.get("real_mode") and _soc_limit_blocks(settings, live, now):
        if linear_kw is not None:
            return settings
        return save_settings({"real_mode": False, "soc_stop": True})
    return settings


def _device_forces_grid_charge(
    settings: Dict[str, Any],
    serial: int,
    item: Dict[str, Any],
) -> bool:
    """True, wenn der Wechselrichter gerade Netzladen oder Programm-Grid hat.

    Das setzt die Deye-App als Zwangsladen. Nur oberhalb des Sockels und ohne
    händisches BMS-Aus bleibt es stehen. Am Sockel und bei manuell aus schreibt
    die Freigabe die Elektrikerwerte, auch Netzladen aus.
    Ein Lesefehler lässt die Elektrikerwerte stehen.
    """
    if not serial or not (settings or {}).get("modbus_host"):
        return False
    host = settings.get("modbus_host") or ""
    port = int(settings.get("modbus_port") or 0)
    unit = int(settings.get("modbus_unit") or 1)
    try:
        enable = item.get("grid_charge_register")
        if enable is not None:
            word = int(read_solarman_span(host, port, unit, int(serial), int(enable), 1, timeout=1.5)[0]) & 0xFFFF
            if word == 1:
                return True
        modes = read_solarman_span(
            host, port, unit, int(serial), REG_PROGRAM_CHARGE, PROGRAM_SLOTS, timeout=1.5
        )
        for mode in modes:
            if int(mode) & 0x3 in (1, 3):
                return True
    except OSError:
        return False
    return False


def _release_writes(
    item: Dict[str, Any],
    settings: Optional[Dict[str, Any]] = None,
    keep_cloud_charge: bool = False,
) -> List[tuple]:
    """Haltung einmal lösen: Elektrikerwerte, und die Programmziele nur aus dem Snapshot.

    keep_cloud_charge lässt Netzladen und Programm-Laden aus, wenn der Snapshot
    dort 0 wäre. Sonst überschreibt das Ausschalten der Planung den Cloud-Befehl.
    """
    if item.get("register") is None:
        return []
    idle_w = _idle_grid_w(settings)
    work_mode = _idle_work_mode(settings)
    pattern = _idle_energy_pattern(settings)
    peak_w = _idle_peak_w(settings)
    rows: List[tuple] = []
    if item.get("work_mode_register") is not None:
        rows.append((int(item["work_mode_register"]), "Work Mode", work_mode))
    if item.get("energy_pattern_register") is not None:
        rows.append((int(item["energy_pattern_register"]), "Energy Pattern", pattern))
    rows.append((int(item["register"]), item.get("register_name") or "Soll", idle_w))
    current = item.get("grid_charge_current_register")
    enable = item.get("grid_charge_register")
    if current is not None:
        rows.append((int(current), "Battery Grid Charging Current", _install_grid_charge_a(settings)))
    if enable is not None:
        charge = _install_grid_charge(settings)
        if not (keep_cloud_charge and charge == 0):
            rows.append((int(enable), "Battery Grid Charging", charge))
    if item.get("max_discharge_register") is not None:
        rows.append((REG_MAX_CHARGE, "Battery Max Charging Current", _install_value(settings, "install_max_charge_a")))
        rows.append(
            (
                int(item["max_discharge_register"]),
                "Battery Max Discharging Current",
                _install_value(settings, "install_max_discharge_a"),
            )
        )
        rows.append((REG_SHUTDOWN_SOC, "Battery Shutdown SOC", _install_value(settings, "install_shutdown_soc")))
        rows.append((REG_RESTART_SOC, "Battery Restart SOC", _install_value(settings, "install_restart_soc")))
        rows.append((REG_LOW_SOC, "Battery Low SOC", _install_value(settings, "install_low_soc")))
    if item.get("grid_peak_power_register") is not None:
        rows.append((int(item["grid_peak_power_register"]), "Grid Peak shaving", peak_w))
    if item.get("max_import_register") is not None:
        rows.append(
            (
                int(item["max_import_register"]),
                "Grid Max Import power",
                _install_value(settings, "install_max_import_w") // 10,
            )
        )
    if item.get("solar_sell_register") is not None:
        rows.append(
            (int(item["solar_sell_register"]), "Solar Sell", _install_solar_sell(settings))
        )
    if item.get("microinverter_register") is not None:
        rows.append((int(item["microinverter_register"]), "Microinverter", _install_microinverter(settings)))
    if item.get("sell_power_register") is not None:
        rows.append(
            (int(item["sell_power_register"]), "Export Surplus Power", _install_value(settings, "install_max_sell_w"))
        )
    schedule = item.get("time_of_use_register")
    if schedule is not None:
        rows.append((int(schedule), "Time of Use", _install_time_of_use(settings)))
        rows.extend(_program_restore_rows(settings, keep_cloud_charge=keep_cloud_charge))
    return rows


def _send_rows(settings: Dict[str, Any], serial: int, writes: List[tuple], raw: Optional[int]) -> Dict[str, Any]:
    done: List[str] = []
    from notstrom import filter_writes

    writes = filter_writes(writes, settings)
    try:
        for address, name, value in writes:
            _send_holding(
                settings["modbus_host"],
                settings["modbus_port"],
                settings["modbus_unit"],
                serial,
                address,
                value,
            )
            done.append(_phrase(address, name, value))
    except OSError as exc:
        written = "; ".join(done) if done else "Schreiben"
        return _write_result(False, f"{written}. Schreiben fehlgeschlagen: {exc}.", raw)
    return _write_result(True, "Geschrieben: " + "; ".join(done) + ".", raw)


def _read_peak_flags(item: Dict[str, Any], settings: Dict[str, Any], serial: int) -> Optional[int]:
    global _last_peak_flags
    register = item.get("grid_peak_enable_register")
    if register is None or not serial:
        return None
    for _attempt in range(3):
        try:
            value = int(
                read_solarman_holding(
                    settings["modbus_host"], settings["modbus_port"], settings["modbus_unit"], serial, int(register)
                )
            ) & 0xFFFF
            _last_peak_flags = value
            return value
        except OSError:
            time.sleep(0.3)
    return None


# Vom Wechselrichter zurückgelesene Haltewerte. Der SG04LP3 bestätigt Schreibbefehle auch,
# wenn er sie bei vielen Befehlen hintereinander verwirft (gesehen bei den TOU-Programmen).
# Der 60-Sekunden-Merker löscht bestätigte Werte nicht mehr. Es wird nur neu geschrieben,
# was vom Rücklesen abweicht.
CONFIRM_REFRESH_SEC = 60
WRITE_REGISTER_GAP_SEC = 0.05
READBACK_WAIT_SEC = 0.2
WRITE_ATTEMPTS = 3
# Programm-Sock% gilt erst nach mehreren gleichen Rücklesungen.
# Ein einzelnes Lesen direkt nach dem Schreiben ist am SG04LP3 kein Beweis:
# in einer langen Schreibfolge steht danach wieder der alte Wert (100 statt 15).
SOC_STABLE_READS = 3
SOC_STABLE_GAP_SEC = 0.6
# Dieselben frühen Elektrikerregister: ein Treffer mitten in der Folge reicht nicht.
# Spätere Schreibvorgänge setzen Max-Laden und Netzladen wieder auf den BMS-Wert
# (gesehen: 86 A statt 240 A, Netzladen AN statt AUS). Abschluss erst nach dem letzten Schreiben.
_FINAL_PASS_REGS = frozenset(
    {
        0x0068,  # Zero Export
        REG_MAX_CHARGE,  # 0x006C Max A Laden
        REG_MAX_DISCHARGE,  # 0x006D Max A Entladen
        0x0080,  # Netzladestrom
        0x0082,  # Netzladen
        0x008F,  # Max. Verkaufsleistung
        REG_SOLAR_SELL,  # 0x0091
    }
)
_confirmed: Dict[int, int] = {}
_confirmed_at = 0.0
# Nach einem fehlgeschlagenen Rücklesen von 0x006D nur ein Nachschreibversuch, nicht jeder Takt.
_discharge_link_lost = False
# Letzte gelesene Maske von 0x00B2. Eine fehlende Lesung baut Bit 4 darauf auf.
_last_peak_flags: Optional[int] = None
_LEGAL_WORDS = {
    0x008E: frozenset({0, 2}),
    0x008D: frozenset({0, 1}),
    0x0082: frozenset({0, 1}),
    0x0084: frozenset({0, 1}),
    0x0091: frozenset({0, 1}),
}


def _forget_confirmed() -> None:
    global _confirmed_at, _discharge_link_lost
    _confirmed.clear()
    _confirmed_at = 0.0
    _discharge_link_lost = False


def _word_allowed(address: int, word: int) -> bool:
    allowed = _LEGAL_WORDS.get(int(address))
    if allowed is not None and int(word) not in allowed:
        return False
    if 0x0073 <= int(address) <= 0x0075 or 0x00A6 <= int(address) <= 0x00AB:
        return 0 <= int(word) <= 100
    return True


def _prepare_writes(writes: List[tuple], settings: Optional[Dict[str, Any]]) -> List[tuple]:
    """Vor dem Senden: Adresse, 16-Bit, Elektriker-Decke, letzter Wert je Register.

    Unzulässige Modi und SOC-Werte gehen nicht auf die Leitung.
    """
    from notstrom import filter_writes

    capped = filter_writes(_cap_rows(writes, settings), settings)
    last: Dict[int, tuple] = {}
    order: List[int] = []
    for address, name, value in capped:
        try:
            addr = int(address)
            word = _u16(value)
        except (TypeError, ValueError):
            continue
        if addr < 0 or addr > 65535:
            continue
        if not _word_allowed(addr, word):
            continue
        if addr not in last:
            order.append(addr)
        last[addr] = (addr, str(name), word)
    return [last[addr] for addr in order]


def _read_on_sock(
    sock: socket.socket,
    host: str,
    port: int,
    unit: int,
    serial: int,
    address: int,
    solarman: bool,
) -> int:
    if solarman:
        return read_solarman_span(host, port, unit, serial, address, 1, sock=sock)[0]
    pdu = struct.pack(">BHH", 3, int(address) & 0xFFFF, 1)
    message = struct.pack(">HHHB", 1, 0, len(pdu) + 1, int(unit) & 0xFF) + pdu
    sock.settimeout(3.0)
    sock.sendall(message)
    data = sock.recv(32)
    if len(data) < 11 or data[7] != 3 or data[8] != 2:
        raise OSError("Rücklesen ohne Nutzdaten")
    return (data[9] << 8) | data[10]


def _write_on_sock(
    sock: socket.socket,
    host: str,
    port: int,
    unit: int,
    serial: int,
    address: int,
    value: int,
    solarman: bool,
) -> None:
    if solarman:
        write_solarman_multiple(host, port, unit, serial, address, value, sock=sock)
        return
    pdu = struct.pack(">BHH", 6, int(address) & 0xFFFF, _u16(value))
    message = struct.pack(">HHHB", 1, 0, len(pdu) + 1, int(unit) & 0xFF) + pdu
    sock.settimeout(3.0)
    sock.sendall(message)
    data = sock.recv(32)
    if len(data) < 9:
        raise OSError("keine vollständige Antwort")
    function = data[7]
    if function & 0x80:
        code = data[8] if len(data) > 8 else 0
        raise OSError(f"Modbus-Fehler {code}")
    if function != 6:
        raise OSError("unerwartete Antwort")


def _program_soc_register(address: int) -> bool:
    """True für die sechs Programm-Sock%-Register 0x00A6 bis 0x00AB."""
    return REG_PROGRAM_SOC <= int(address) < REG_PROGRAM_SOC + PROGRAM_SLOTS


def _final_pass_register(address: int) -> bool:
    """True für Register, die erst nach der ganzen Schreibfolge als bestätigt gelten."""
    return _program_soc_register(address) or int(address) in _FINAL_PASS_REGS


def _read_settled(
    sock: socket.socket,
    host: str,
    port: int,
    unit: int,
    serial: int,
    address: int,
    solarman: bool,
    wanted: int,
) -> int:
    """Ein Rücklesen. Weicht es ab, sofort noch einmal, bevor neu geschrieben wird."""
    actual = _u16(_read_on_sock(sock, host, port, unit, serial, address, solarman))
    if actual != wanted:
        actual = _u16(_read_on_sock(sock, host, port, unit, serial, address, solarman))
    return actual


def _verify_register(
    sock: socket.socket,
    host: str,
    port: int,
    unit: int,
    serial: int,
    address: int,
    name: str,
    value: int,
    solarman: bool,
) -> tuple:
    """Schreiben und zurücklesen.

    Andere Register: einmal lesen, bei Abweichung sofort ein zweites Mal.
    Programm-Sock%: mehrere Lesungen im Abstand. Der erste Treffer schließt
    die Prüfung nicht ab. Weicht eine spätere Lesung ab, wird neu geschrieben.
    """
    wanted = _u16(value)
    diff = _phrase(address, name, value)
    samples = SOC_STABLE_READS if _program_soc_register(address) else 1
    for _attempt in range(WRITE_ATTEMPTS):
        try:
            _write_on_sock(sock, host, port, unit, serial, address, wanted, solarman)
            time.sleep(READBACK_WAIT_SEC)
            actual = wanted
            stable = True
            for sample in range(samples):
                if sample:
                    time.sleep(SOC_STABLE_GAP_SEC)
                actual = _read_settled(
                    sock, host, port, unit, serial, address, solarman, wanted
                )
                if actual != wanted:
                    stable = False
                    break
            if stable:
                _confirmed[int(address)] = actual
                return True, ""
            diff = readback_diff(address, name, wanted, actual) or diff
        except OSError:
            diff = _phrase(address, name, value) + ", Rücklesen fehlgeschlagen"
    _confirmed.pop(int(address), None)
    return False, diff


def _reread_pass_rows(
    sock: socket.socket,
    host: str,
    port: int,
    unit: int,
    serial: int,
    rows: List[tuple],
    solarman: bool,
) -> List[str]:
    """Nach der ganzen Schreibfolge kritische Register noch einmal lesen.

    Was dazwischen verworfen wurde (Sock%, Max-Laden, Netzladen, …), ist nicht
    bestätigt und wird neu geschrieben. Ein Treffer mitten in der Folge zählt nicht.
    """
    missed: List[str] = []
    for address, name, value in rows:
        wanted = _u16(value)
        try:
            actual = _u16(_read_on_sock(sock, host, port, unit, serial, int(address), solarman))
        except OSError:
            _confirmed.pop(int(address), None)
            missed.append(_phrase(address, name, value) + ", Rücklesen fehlgeschlagen")
            continue
        if actual != wanted:
            _confirmed.pop(int(address), None)
            missed.append(readback_diff(address, name, wanted, actual) or _phrase(address, name, value))
        else:
            _confirmed[int(address)] = actual
    return missed


def _reread_program_soc(
    sock: socket.socket,
    host: str,
    port: int,
    unit: int,
    serial: int,
    rows: List[tuple],
    solarman: bool,
) -> List[str]:
    """Alias: Abschluss-Lesen für Programm-Sock% (und kompatible Aufrufer)."""
    return _reread_pass_rows(sock, host, port, unit, serial, rows, solarman)


def _rewrite_fallen_rows(
    sock: socket.socket,
    host: str,
    port: int,
    unit: int,
    serial: int,
    rows: List[tuple],
    solarman: bool,
    done: List[str],
    missed: List[str],
) -> None:
    """Abweichende Abschluss-Register erneut schreiben und danach noch einmal lesen."""
    for address, name, value in rows:
        if _confirmed.get(int(address)) == _u16(value):
            continue
        ok, diff = _verify_register(
            sock, host, int(port), int(unit), serial, int(address), name, int(value), solarman
        )
        if ok:
            done.append(_phrase(address, name, value))
        else:
            missed.append(diff or _phrase(address, name, value))
    if missed:
        return
    time.sleep(SOC_STABLE_GAP_SEC)
    missed.extend(_reread_pass_rows(sock, host, int(port), int(unit), serial, rows, solarman))


def _gate_max_discharge(
    settings: Dict[str, Any], serial: int, writes: List[tuple]
) -> List[tuple]:
    """0x006D nur bei neuem Soll oder abweichendem Rücklesen in die Schreibfolge lassen.

    Der Merker allein reicht nicht: nach einem Verbindungsabbruch kann er 240 A sagen,
    während im Wechselrichter ein anderer Wert steht. Passt das Rücklesen, geht das
    Register nicht mit auf die Leitung.
    """
    global _discharge_link_lost
    kept: List[tuple] = []
    row: Optional[tuple] = None
    for address, name, value in writes:
        if int(address) == REG_MAX_DISCHARGE:
            row = (int(address), str(name), _u16(value))
        else:
            kept.append((address, name, value))
    if row is None:
        return list(writes)
    wanted = int(row[2])
    if _confirmed.get(REG_MAX_DISCHARGE) != wanted and not _discharge_link_lost:
        kept.append(row)
        return kept
    host = str(settings.get("modbus_host") or "")
    try:
        actual = _u16(
            read_holding(host, int(settings["modbus_port"]), int(settings["modbus_unit"]), int(serial), REG_MAX_DISCHARGE)
        )
    except OSError:
        if not _discharge_link_lost:
            _discharge_link_lost = True
            _confirmed.pop(REG_MAX_DISCHARGE, None)
            kept.append(row)
        return kept
    _discharge_link_lost = False
    if actual != wanted:
        _confirmed.pop(REG_MAX_DISCHARGE, None)
        kept.append(row)
    else:
        _confirmed[REG_MAX_DISCHARGE] = actual
    return kept


def _restore_pass(
    sock: socket.socket,
    host: str,
    port: int,
    unit: int,
    serial: int,
    solarman: bool,
    touched: List[tuple],
) -> List[str]:
    """Register dieses Durchgangs auf den Stand davor zurückschreiben.

    touched enthält (Adresse, Name, vorheriger Wert oder None). Ohne vorherigen
    Wert wird nur der Merker gelöscht, damit der nächste Takt die Folge neu schreibt.
    """
    errors: List[str] = []
    for address, name, previous in reversed(touched):
        if previous is None:
            _confirmed.pop(int(address), None)
            continue
        try:
            _write_on_sock(sock, host, port, unit, serial, int(address), int(previous), solarman)
            _confirmed[int(address)] = int(previous)
        except OSError:
            _confirmed.pop(int(address), None)
            errors.append(_phrase(address, name, previous) + ", Rücksetzen fehlgeschlagen")
    return errors


def _send_verified(settings: Dict[str, Any], serial: int, writes: List[tuple], raw: Optional[int]) -> Dict[str, Any]:
    host, port, unit = settings["modbus_host"], settings["modbus_port"], settings["modbus_unit"]
    prepared = _prepare_writes(_gate_max_discharge(settings, serial, writes), settings)
    # 0x0068: jede neue Feldzahl, auch unter TOU_THROTTLE_STEP_W. Die 50-W-Schwelle gilt hier nicht.
    pending = [row for row in prepared if _confirmed.get(int(row[0])) != _u16(row[2])]
    if not pending:
        return _write_result(True, "Alle Haltewerte bestätigt, nichts neu geschrieben.", raw)
    block_serial = _serial_for_logger(str(host), serial, settings, refresh=False)
    solarman = int(port) == 8899 or bool(block_serial)
    if solarman and not block_serial:
        return _write_result(False, "Solarman-Seriennummer fehlt. Es wurde nichts geschrieben.", raw)
    done: List[str] = []
    missed: List[str] = []
    # 20 Sekunden ohne bestätigtes Register, nicht 20 Sekunden für die ganze Folge.
    last_progress = time.monotonic()
    touched: List[tuple] = []
    aborted = False
    try:
        sock = socket.create_connection((host, int(port)), timeout=4.0)
    except OSError as exc:
        return _write_result(False, f"Schreiben fehlgeschlagen: {exc}.", raw)
    try:
        for index, (address, name, value) in enumerate(pending):
            if time.monotonic() - last_progress >= WRITE_TICK_BUDGET_SEC:
                aborted = True
                break
            if index:
                time.sleep(WRITE_REGISTER_GAP_SEC)
            prior = _confirmed.get(int(address))
            ok, diff = _verify_register(
                sock, host, int(port), int(unit), block_serial, int(address), name, int(value), solarman
            )
            if ok:
                last_progress = time.monotonic()
                touched.append((int(address), name, None if prior is None else int(prior)))
                done.append(_phrase(address, name, value))
            else:
                missed.append(diff or _phrase(address, name, value))
        if aborted:
            missed.extend(
                _restore_pass(sock, host, int(port), int(unit), block_serial, solarman, touched)
            )
            missed.append("Schreibpfad-Timeout, angefangene Register zurückgesetzt")
            done = []
        # Abschluss erst nach dem letzten Schreiben: Sock% und kritische Elektrikerwerte
        # (Max-Laden, Netzladen, …). Ein ok mitten in der Folge zählt nicht als fertig.
        final_rows = [row for row in pending if _final_pass_register(row[0])]
        if final_rows and not missed and not aborted:
            time.sleep(SOC_STABLE_GAP_SEC)
            fallen = _reread_pass_rows(
                sock, host, int(port), int(unit), block_serial, final_rows, solarman
            )
            if fallen:
                # Kurze zweite Folge nur für Register, die der erste Durchgang verloren hat.
                _rewrite_fallen_rows(
                    sock,
                    host,
                    int(port),
                    int(unit),
                    block_serial,
                    final_rows,
                    solarman,
                    done,
                    missed,
                )
    finally:
        try:
            sock.close()
        except OSError:
            pass
    text = "Geschrieben und zurückgelesen: " + ("; ".join(done) if done else "nichts") + "."
    if missed:
        text += " Abweichung nach Rücklesen: " + "; ".join(missed) + "."
        return _write_result(False, text, raw)
    return _write_result(True, text, raw)


def _surplus_discharge_a(settings: Optional[Dict[str, Any]]) -> int:
    """Entladestrom im Lade-Soll: Elektriker-Decke mit TOU-Drosselung, sonst der alte Halt mit 0 A."""
    return _max_discharge_a(settings) if _tou_throttle_on(settings) else 0


def surplus_charge_rows(
    item: Dict[str, Any],
    settings: Dict[str, Any],
    setpoint_kw: float,
) -> List[tuple]:
    """Lade-Soll: Überschuss in den Speicher, nichts ins Netz.

    Exportgrenze 0 W, Solar Sell aus. Der Ladestrom folgt dem Soll. Entladehalt mit
    TOU-Drosselung über Programmleistung 0 W bei offenem 0x006D, sonst Entladestrom 0 A.
    Netzladung bleibt aus, damit kein Zukauf dazukommt.
    """
    watts = max(0, int(round(float(setpoint_kw) * 1000)))
    amps = _amps_for(watts, _max_charge_a(settings))
    rows: List[tuple] = []
    if item.get("work_mode_register") is not None:
        rows.append((int(item["work_mode_register"]), "Work Mode", WORK_MODE_ZERO_EXPORT_CT))
    if item.get("register") is not None:
        rows.append((int(item["register"]), item.get("register_name") or "Zero Export power", ZERO_EXPORT_IDLE_W))
    if item.get("energy_pattern_register") is not None:
        rows.append((int(item["energy_pattern_register"]), "Energy Pattern", ENERGY_PATTERN_LOAD_FIRST))
    if item.get("solar_sell_register") is not None:
        rows.append((int(item["solar_sell_register"]), "Solar Sell", SOLAR_SELL_OFF))
    if item.get("sell_power_register") is not None:
        rows.append((int(item["sell_power_register"]), "Export Surplus Power", 0))
    if item.get("max_discharge_register") is not None:
        rows.append(
            (int(item["max_discharge_register"]), "Battery Max Discharging Current", _surplus_discharge_a(settings))
        )
    if _tou_throttle_on(settings) and item.get("time_of_use_register") is not None:
        # Entladehalt über die Programmleistung, nur mit Netz wirksam.
        rows.append((int(item["time_of_use_register"]), "Time of Use", TOU_WEEK_ENABLED))
        for index in range(PROGRAM_SLOTS):
            rows.append((REG_PROGRAM_POWER + index, f"Program {index + 1} Power", 0))
    rows.append((REG_MAX_CHARGE, "Battery Max Charging Current", amps))
    current = item.get("grid_charge_current_register")
    enable = item.get("grid_charge_register")
    if current is not None:
        rows.append((int(current), "Battery Grid Charging Current", 0))
    if enable is not None:
        rows.append((int(enable), "Battery Grid Charging", 0))
    return rows


def _surplus_accepted(regs: Optional[Dict[str, Any]], settings: Optional[Dict[str, Any]] = None) -> bool:
    if not regs:
        return False
    return _registers_match_targets(
        regs,
        {"max_export_w": 0, "max_discharge_a": _surplus_discharge_a(settings), "solar_sell_on": False},
    )


def _remember_surplus_readback(settings: Optional[Dict[str, Any]] = None) -> None:
    """Rückgelesene Haltewerte in den direkten Registerstand übernehmen."""
    discharge_a = _surplus_discharge_a(settings)
    if (
        _confirmed.get(REG_SELL_POWER) != 0
        or _confirmed.get(REG_MAX_DISCHARGE) != discharge_a
        or _confirmed.get(REG_SOLAR_SELL) != 0
    ):
        return
    current = dict(_direct_registers)
    current.update(
        {
            "max_export_w": "0",
            "max_discharge_a": str(discharge_a),
            "solar_sell": "off",
            "source": "direct",
            "sampled_at": time.time(),
        }
    )
    _store_direct_registers(current)


def _write_surplus_charge(settings: Dict[str, Any], setpoint_kw: float) -> Dict[str, Any]:
    """Lade-Soll schreiben und an Exportgrenze, Entladestrom und Solar Sell prüfen."""
    base = INVERTERS.get(settings.get("inverter"), INVERTERS[DEFAULT_INVERTER])
    link = resolve_ha_link(str(settings.get("inverter") or ""), settings.get("known_entry_ids") or [])
    item = _control_item(base, link)
    rows = surplus_charge_rows(item, settings, setpoint_kw)
    host = settings.get("modbus_host") or ""
    serial = int(link.get("serial") or 0) if link else 0
    if not host or not rows:
        result = _write_result(False, "Lade-Soll nicht geschrieben. Modbus-Host fehlt.")
        result["accepted"] = False
        return result
    result = _send_verified(settings, serial, rows, 0)
    _remember_surplus_readback(settings)
    regs = read_register_state()
    accepted = _surplus_accepted(regs, settings)
    text = result.get("write_text") or ""
    if accepted:
        text += (
            f" Lade-Soll übernommen: Exportgrenze 0 W, Entladestrom {_surplus_discharge_a(settings)} A,"
            " Solar Sell aus."
        )
    else:
        text += " Lade-Soll nicht übernommen: Exportgrenze, Entladestrom oder Solar Sell weichen ab."
    out = _write_result(bool(result.get("command_sent")), text, result.get("raw"))
    out["accepted"] = accepted
    return out


# Weicht der Zähler vom Einspeise-Soll ab, diese Register gegen den Wechselrichter prüfen.
# Stehen sie noch auf dem Lade-Soll, ist der Merker veraltet und die Folge wird neu geschrieben.
_EXPORT_PROBE = (REG_MAX_CHARGE, 0x008E, REG_SELL_POWER, REG_SOLAR_SELL, 0x009A)
EXPORT_GRID_TOLERANCE_W = 500


def _drop_stale_export_confirm(
    settings: Dict[str, Any],
    serial: int,
    writes: List[tuple],
    live: Optional[Dict[str, Any]],
    target_w: int,
) -> None:
    """Merker löschen, wenn der Zähler vom Einspeise-Soll abweicht und die Register fremd sind.

    Der Lade-Soll-Schreiber sitzt in einem anderen Prozess. Er setzt Exportgrenze, Solar Sell
    und Programmleistung auf 0, ohne den Merker hier zu ändern. Der nächste Takt sähe sonst
    „alles bestätigt“ und ließe den Verkauf aus.
    """
    grid = _grid_w(live)
    if grid is None or abs(int(grid) - int(target_w)) <= EXPORT_GRID_TOLERANCE_W:
        return
    _drop_confirm_if_foreign(settings, serial, writes, _EXPORT_PROBE)


# Der Lade-Soll setzt 0x006C auf wenige Ampere und die Programmleistung auf 0 W.
# Die Batterie nimmt dann den Mikrowechselrichter nicht mehr auf, der Überschuss geht ins Netz.
_IMPORT_PROBE = (REG_MAX_CHARGE, REG_PROGRAM_POWER, 0x0082)


def _drop_stale_import_confirm(
    settings: Dict[str, Any],
    serial: int,
    writes: List[tuple],
) -> None:
    """Zukauf verfehlt: Merker löschen, wenn Ladestrom, Programmleistung oder Netzladen fremd sind.

    _drop_hold_confirmed deckt 0x006C und 0x009A–0x009F nicht ab. Ohne diese Prüfung
    meldet der Merker den Halt als bestätigt, während der Wechselrichter 7 A und 0 W hat.
    """
    _drop_confirm_if_foreign(settings, serial, writes, _IMPORT_PROBE)


def _drop_confirm_if_foreign(
    settings: Dict[str, Any],
    serial: int,
    writes: List[tuple],
    probe: tuple,
) -> None:
    wanted = {int(address): int(value) for address, _name, value in _prepare_writes(writes, settings)}
    host = str(settings.get("modbus_host") or "")
    if not host:
        return
    read_serial = _serial_for_logger(host, serial, settings, refresh=False)
    for address in probe:
        if address not in wanted:
            continue
        try:
            actual = _u16(
                read_holding(
                    host,
                    int(settings["modbus_port"]),
                    int(settings["modbus_unit"]),
                    int(read_serial),
                    address,
                )
            )
        except Exception:
            return
        if actual == wanted[address]:
            continue
        for key in wanted:
            _confirmed.pop(int(key), None)
        return


def _purchase_hold_active(settings: Dict[str, Any]) -> bool:
    """„Ins Register schreiben“ mit Zukauf ab der Planungsschwelle hält den Netzbezug."""
    if not settings.get("real_mode") or settings.get("manual_off"):
        return False
    try:
        return float(settings.get("target_grid_kw") or 0) >= PLANNING_MIN_KW
    except (TypeError, ValueError):
        return False


def apply_surplus_charge(setpoint_kw: float) -> Dict[str, Any]:
    """Gemessenes Lade-Soll an den Wechselrichter geben und die Übernahme prüfen."""
    from bms_handoff import register_writes_allowed

    settings = load_settings()
    try:
        commanded_export = float(settings.get("target_grid_kw") or 0) < 0
    except (TypeError, ValueError):
        commanded_export = False
    if settings.get("real_mode") and not settings.get("manual_off") and commanded_export:
        return {
            "ok": False,
            "accepted": False,
            "message": "Einspeise-Soll ist eingeschaltet. Lade-Soll schreibt die Exportgrenze nicht auf 0.",
        }
    if _purchase_hold_active(settings):
        return {
            "ok": False,
            "accepted": False,
            "message": (
                "Zukauf-Halt ist eingeschaltet. Lade-Soll schreibt Netzladen, Ladestrom "
                "und Programmleistung nicht dazwischen."
            ),
        }
    if settings.get("manual_off"):
        return {"ok": False, "accepted": False, "message": "Manuell aus. Lade-Soll wird nicht geschrieben."}
    if not register_writes_allowed():
        return {"ok": False, "accepted": False, "message": "Schreiben nicht freigegeben."}
    try:
        kw = round(float(setpoint_kw), 3)
    except (TypeError, ValueError):
        return {"ok": False, "accepted": False, "message": "Lade-Soll fehlt."}
    if kw <= 0.05:
        return {"ok": False, "accepted": False, "message": "Lade-Soll zu klein."}
    settings = save_settings({"surplus_charge_hold": True, "surplus_charge_kw": kw})
    written = _write_surplus_charge(settings, kw)
    accepted = bool(written.get("accepted"))
    return {
        "ok": accepted,
        "accepted": accepted,
        "setpoint_kw": kw,
        "message": written.get("write_text") or "",
    }


def clear_surplus_charge() -> Dict[str, Any]:
    """Lade-Soll lösen. Nur wenn es gehalten wird, damit kein Tick die Datei umsonst schreibt."""
    settings = load_settings()
    if not settings.get("surplus_charge_hold"):
        return settings
    return save_settings({"surplus_charge_hold": False, "surplus_charge_kw": 0.0})


def _planned_import_kw(plan: Optional[Dict[str, Any]]) -> float:
    try:
        return float((plan or {}).get("target_grid_kw") or 0)
    except (TypeError, ValueError):
        return 0.0


def _export_overrides_import(live: Optional[Dict[str, Any]]) -> bool:
    """Echte Einspeisung, die einen geplanten Zukauf verdrängen darf.

    Netz bei 0 und kleine Ausschläge wie −0,1 kW zählen als kein Bezug.
    Erst ab der Planungsschwelle von 0,2 kW ist es Einspeisung.
    """
    if not live:
        return False
    try:
        grid = live.get("grid_kw")
        if grid is None:
            return False
        return float(grid) < -PLANNING_MIN_KW
    except (TypeError, ValueError):
        return False


def _export_must_charge(settings: Dict[str, Any], live: Optional[Dict[str, Any]]) -> bool:
    """Einspeisung bei nicht vollem Akku muss in den Speicher, nicht ins Netz."""
    soc = _live_soc(live)
    if soc is not None and float(soc) >= SOC_FULL:
        return False
    if settings.get("surplus_charge_hold"):
        return True
    if soc is None or not live:
        return False
    try:
        grid = live.get("grid_kw")
        return grid is not None and float(grid) < -0.05
    except (TypeError, ValueError):
        return False


def _surplus_kw_for_export(settings: Dict[str, Any], live: Optional[Dict[str, Any]]) -> float:
    try:
        kw = float(settings.get("surplus_charge_kw") or 0)
    except (TypeError, ValueError):
        kw = 0.0
    if kw > 0.05:
        return round(kw, 3)
    try:
        grid = 0.0 if not live else float(live.get("grid_kw") or 0)
    except (TypeError, ValueError):
        grid = 0.0
    return round(max(0.0, -grid), 3)


def apply_write(
    settings: Dict[str, Any],
    plan: Dict[str, Any],
    live: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    global _needs_release, _tou_hold_applied, _tou_soc_applied, _release_sent, _release_attempts
    global _release_pause_until, _soc_floor_released, _hold_mode, _force_purchase_charge
    global _purchase_locked, _peak_trim_w
    from bms_handoff import ensure_direct_writes_for_bms, register_writes_allowed

    ensure_direct_writes_for_bms(settings)
    if not register_writes_allowed():
        return _write_result(False, "Schreiben aus. Kein zweiter Schreiber, direkter Weg nicht freigegeben.")
    commanded_export = False
    try:
        commanded_export = float((plan or {}).get("target_grid_kw") or 0) < 0
    except (TypeError, ValueError):
        commanded_export = False
    # Gewollte Einspeisung darf nicht ins Lade-Soll kippen, sobald der Zähler negativ wird.
    planned_kw = _planned_import_kw(plan)
    # Ein geplanter Zukauf bleibt Zukauf. Eine Einspeisung von 0,8 bis 1,3 kW
    # darf ihn nicht in den Lade-Soll kippen. Der Zähler springt sonst hin und her.
    keep_import = not commanded_export and planned_kw >= PLANNING_MIN_KW
    if commanded_export and settings.get("surplus_charge_hold"):
        settings = save_settings({"surplus_charge_hold": False, "surplus_charge_kw": 0.0})
    elif (
        settings.get("surplus_charge_hold")
        and _live_soc(live) is not None
        and float(_live_soc(live)) >= SOC_FULL
    ):
        settings = save_settings({"surplus_charge_hold": False, "surplus_charge_kw": 0.0})
    elif settings.get("surplus_charge_hold") and keep_import:
        # Geplanter Zukauf bei Netz 0: ein früherer Lade-Soll darf das Register nicht blockieren.
        settings = save_settings({"surplus_charge_hold": False, "surplus_charge_kw": 0.0})
    if (
        not commanded_export
        and not settings.get("manual_off")
        and not keep_import
        and _export_must_charge(settings, live)
    ):
        kw = _surplus_kw_for_export(settings, live)
        if kw > 0.05:
            if not settings.get("surplus_charge_hold"):
                settings = save_settings({"surplus_charge_hold": True, "surplus_charge_kw": kw})
            return _write_surplus_charge(settings, kw)
    if _sample_is_stale(live):
        return _write_result(False, "Messwerte älter als ein Schreibtakt. Nichts berechnet oder geschrieben.")
    sock = sock_soc_status(settings)
    if settings.get("real_mode") and not sock.get("ok"):
        settings = save_settings({"real_mode": False, "soc_stop": True})
        return _write_result(False, str(sock.get("message") or SOCK_SOC_MISSING))
    if settings.get("real_mode") and _soc_limit_blocks(settings, live):
        # Linearzukauf auf/unter dem Sockel hält Schreiben und den Zukauf-Soll.
        if _linear_window_kw(settings, live) is None:
            settings = save_settings({"real_mode": False, "soc_stop": True})
    elif (
        settings.get("real_mode")
        and _electrician_soc_limit(settings) is not None
        and _live_soc(live) is None
    ):
        if keep_import:
            return _write_result(
                True,
                "Zukauf gehalten. Ladestand kurz nicht gelesen, Register bleiben.",
            )
        return _write_result(False, "Ladestand fehlt kurz. Es wird nichts geschrieben.")
    base = INVERTERS.get(settings.get("inverter"), INVERTERS[DEFAULT_INVERTER])
    link = resolve_ha_link(str(settings.get("inverter") or ""), settings.get("known_entry_ids") or [])
    item = _control_item(base, link)
    register_text = _register_text(item)
    if not settings.get("real_mode"):
        # BMS aus: nichts halten, nur die offene Freigabe zu Ende prüfen.
        # release_pending nicht bei jedem Tick zurücksetzen: das hat die Freigabe endlos neu geschrieben.
        # Nach erfolgreicher Verifikation kein weiteres Schreiben. Drei Versuche je Runde,
        # danach eine Pause von einem Schreib-Takt und eine neue Runde, bis die Register stimmen.
        if not _release_due(settings):
            return _write_result(False, "Aus. Es wird nichts geschrieben.")
        if time.monotonic() < _release_pause_until:
            return _write_result(False, "Aus. Nächste Prüfrunde wartet den bestehenden Takt ab.")
        if _release_sent:
            _needs_release = False
            _clear_release_pending(settings)
            return _write_result(False, "Aus. Es wird nichts geschrieben.")
        host = settings.get("modbus_host") or ""
        serial = int(link.get("serial") or 0) if link else 0
        # Händisch aus und der Sockel schreiben die Elektrikerwerte vollständig zurück,
        # außer ein Linearzukauf-Halt fordert weiter Zukauf (auch auf/unter dem Sockel).
        # Ein Cloud-Zwangsladen bleibt nur darüber und nur ohne manual_off stehen.
        restore_electrician = bool(settings.get("manual_off")) or (
            _soc_limit_blocks(settings, live) and not _purchase_hold_above_sockel(settings, live)
        )
        keep_cloud = False if restore_electrician else _device_forces_grid_charge(settings, serial, item)
        writes = _release_writes(item, settings, keep_cloud_charge=keep_cloud)
        if not host or not writes:
            return _write_result(False, "Aus. Freigabe bleibt offen: Modbus-Host oder Schreibliste fehlt.")
        peak_flags = _read_peak_flags(item, settings, serial)
        writes = writes + _release_flag_row(item, peak_flags, settings)
        soc_now = _live_soc(live)
        if _purchase_hold_above_sockel(settings, live) and not (
            soc_now is not None and float(soc_now) >= SOC_FULL
        ):
            # Freigabe darf Netzladen und Kappung nicht ausknipsen, solange der Zukauf gilt.
            # Ein Soll von 0 kW darf die Rampe im Fenster nicht auf 0 ziehen.
            keep_w = int(round(float(settings.get("target_grid_kw") or 0) * 1000))
            ramp_kw = _linear_window_kw(settings, live)
            if ramp_kw is not None:
                keep_w = max(keep_w, int(round(float(ramp_kw) * 1000)))
            _append_purchase_hold(writes, item, keep_w, peak_flags, settings, replace=True)
            # Programmziel und Netzladestart bleiben der Zukauf, nicht der Sockel.
            writes.extend(_tou_program_writes(item, 100, 1, with_power=True, settings=settings))
            start = item.get("grid_charge_start_register")
            if start is not None and soc_now is not None:
                writes.append(
                    (int(start), "Battery Grid Charging Start", _purchase_charge_start(float(soc_now)))
                )
        else:
            start = item.get("grid_charge_start_register")
            if start is not None:
                writes.append((int(start), "Battery Grid Charging Start", ELECTRICIAN_GRID_CHARGE_START))
        flags_unread = item.get("grid_peak_enable_register") is not None and peak_flags is None
        with _lock:
            if _release_sent or not _release_due(settings):
                return _write_result(False, "Aus. Es wird nichts geschrieben.")
            _forget_confirmed()
            result = _send_verified(settings, serial, writes, _idle_grid_w(settings))
            charge_addr = item.get("grid_charge_register")
            charge_held = charge_addr is not None and _confirmed.get(int(charge_addr)) == 1
            _reset_hold(None, settings)
            _forget_confirmed()
            _last_write["at"] = time.monotonic()
            _last_write["signature"] = ("release",)
            _last_write["result"] = result
            verified = bool(result.get("command_sent")) and "Abweichung" not in (result.get("write_text") or "")
            if flags_unread:
                result = _write_result(
                    False,
                    (result.get("write_text") or "")
                    + " Abweichung nach Rücklesen: System work switch nicht gelesen, Export-Abschaltung ungeprüft.",
                    result.get("raw"),
                )
                verified = False
            if verified:
                keep_charge = keep_cloud or (charge_held and _purchase_hold_above_sockel(settings, live))
                ha_errors = _sync_ha_release(settings, keep_grid_charge=keep_charge)
                if ha_errors:
                    # Modbus ist bestätigt. Ein HA-Lesefehler startet die Freigabe
                    # nicht neu, sonst wird der Cloud-Zwangsladebefehl im Takt gelöscht.
                    result = _write_result(
                        True,
                        (result.get("write_text") or "")
                        + " Home Assistant nicht nachgezogen: "
                        + "; ".join(ha_errors)
                        + ". Modbus-Freigabe ist abgeschlossen.",
                        result.get("raw"),
                    )
            if verified:
                _release_sent = True
                _release_attempts = 0
                _release_pause_until = 0.0
                _needs_release = False
                if _soc_limit_blocks(settings, live) or (
                    settings.get("soc_stop") and not _purchase_hold_above_sockel(settings, live)
                ):
                    _soc_floor_released = True
                _clear_release_block()
                _clear_release_pending(settings)
            else:
                _release_attempts += 1
                _release_sent = False
                if _release_attempts >= RELEASE_ATTEMPT_LIMIT:
                    _release_attempts = 0
                    _release_pause_until = time.monotonic() + SAMPLE_GAP_SEC
                    result = _write_result(
                        False,
                        (result.get("write_text") or "")
                        + " Drei Versuche ohne Bestätigung. Nächste Runde folgt im bestehenden Takt.",
                        result.get("raw"),
                    )
            return result
    if not item.get("writable") or item.get("register") is None:
        return _write_result(False, item.get("note") or "Für diesen Typ wird nichts geschrieben.")
    target_w = _grid_setpoint_word((plan or {}).get("target_grid_kw"))
    # Register 0x0068 ist der Feldwert in Watt, Vorzeichen bleibt.
    # Nicht idle_grid_w, nicht die Differenz, nicht die Programmleistung.
    raw = target_w
    host = settings.get("modbus_host") or ""
    if not host:
        return _write_result(False, f"{register_text}. Modbus-Host fehlt, es wurde nichts geschrieben.", raw)
    serial = int(link.get("serial") or 0) if link else 0
    writes = [(int(item["register"]), item.get("register_name") or "Soll", target_w)]
    peak_flags = _read_peak_flags(item, settings, serial)
    # Maske merken, bevor der Cache gelöscht wird. Eine fehlende Lesung bleibt None.
    held_flags = peak_flags if peak_flags is not None else _peak_base_word(item, None)
    previous_target = _hold_target_w
    target_changed = previous_target is not None and target_w != previous_target
    if target_w != previous_target:
        _reset_hold(target_w, settings)
    soc_now = _live_soc(live)
    battery_full = soc_now is not None and float(soc_now) >= SOC_FULL
    floor = _electrician_soc_limit(settings)
    purchase = (
        bool(settings.get("real_mode"))
        and not settings.get("manual_off")
        and target_w >= 200
        and not battery_full
        and floor is not None
        and soc_now is not None
        and float(soc_now) > float(floor)
    )
    collapsed = purchase and _grid_collapsed_under_target(target_w, live)
    _purchase_locked = bool(keep_import)
    if _purchase_locked:
        _peak_trim_w = 0
    # Verfehlter Zukauf löscht den Merker, damit Netzladen neu geschrieben wird.
    # Die Watt bleiben der Soll: die Nachführung ist bei geplantem Zukauf aus.
    if target_changed or collapsed:
        _drop_hold_confirmed(item)
    _force_purchase_charge = collapsed
    peak_missing = False
    if collapsed:
        _hold_mode = "charge"
    try:
        if target_w < 0:
            rows, tou_soc, tou_charging = _feed_writes(item, -target_w, live, settings, held_flags)
        else:
            rows, tou_soc, tou_charging = _import_writes(
                item,
                target_w,
                live,
                held_flags,
                immediate=bool(settings.get("exchange_hold")),
                settings=settings,
            )
        writes.extend(rows)
        grid_w = _grid_w(live)
        grid_above_target = grid_w is not None and int(grid_w) > int(target_w)
        discharge_above_target = (
            target_w >= 0
            and grid_above_target
            and _hold_mode == "discharge"
        )
        # Netz-Laden nur, wenn das Netz unter dem Soll liegt: collapsed oder Lade-Modus.
        # Liegt das Netz über dem Soll und der Modus ist Entladen, bleiben Elektriker-Sock%
        # und tou_charging 0. Sonst sperrt Bit 0 die Entladung ins Haus.
        charge_needed = (not discharge_above_target) and (
            collapsed or _hold_mode == "charge"
        )
        # Netz klar über dem Soll: Netzladen nicht erneut erzwingen.
        if grid_above_target and not collapsed and _grid_over_target(target_w, live):
            charge_needed = False
        if purchase and soc_now is not None and charge_needed:
            # Zeitschaltuhr und Netzladestart über dem Ladestand. Der Sockel bleibt aus.
            tou_soc, tou_charging = 100, 1
            start = item.get("grid_charge_start_register")
            if start is not None:
                writes.append(
                    (int(start), "Battery Grid Charging Start", _purchase_charge_start(float(soc_now)))
                )
        if collapsed:
            peak_missing = item.get("grid_peak_enable_register") is not None and held_flags is None
            _append_purchase_hold(
                writes, item, target_w, held_flags, settings, replace=True, min_amps=_commanded_amps
            )
            _drop_hold_confirmed(item)
        else:
            peak_missing = False
    finally:
        _force_purchase_charge = False
        _purchase_locked = False
    tou_state = (tou_soc, tou_charging)
    writes.extend(
        _tou_program_writes(
            item, tou_soc, tou_charging, with_power=True, settings=settings, power_w=_tou_throttle_w
        )
    )
    signature = (
        item["id"],
        tuple((address, value) for address, _name, value in writes),
        host,
        settings["modbus_port"],
        settings["modbus_unit"],
    )
    now = time.monotonic()
    with _lock:
        _needs_release = True
        _release_sent = False
        _mark_release_pending(settings)
        if target_w < 0:
            _drop_stale_export_confirm(settings, serial, writes, live, target_w)
        elif collapsed:
            _drop_stale_import_confirm(settings, serial, writes)
        result = _send_verified(settings, serial, writes, raw)
        if collapsed:
            # Frische Rücklesung steht im Merker. Der Zähler ist noch unter dem Soll:
            # das ist kein bestätigter Halt.
            _drop_hold_confirmed(item)
            if peak_missing or "nichts neu geschrieben" in (result.get("write_text") or ""):
                result = _write_result(
                    False,
                    "Halt nicht bestätigt: Zähler unter dem Soll"
                    + (" oder 0x00B2 nicht gelesen." if peak_missing else "."),
                    raw,
                )
        _last_write["at"] = now
        _last_write["signature"] = signature
        _last_write["result"] = result
        _tou_hold_applied = True
        _tou_soc_applied = tou_state
        return result


def _ha_matches(entity: str, expected: str, current: str) -> bool:
    if expected == "off":
        return current in ("off", "0")
    if expected == "on":
        return current in ("on", "1", "true")
    if current == expected:
        return True
    try:
        return float(current) == float(expected)
    except (TypeError, ValueError):
        return False


def _sync_ha_release(settings: Optional[Dict[str, Any]] = None, keep_grid_charge: bool = False) -> List[str]:
    """Home Assistant schreibt keine Wechselrichter-Register mehr."""
    del settings, keep_grid_charge
    return []


def _load_log() -> List[Dict[str, Any]]:
    if not LOG_FILE.is_file():
        return []
    try:
        raw = json.loads(LOG_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return raw if isinstance(raw, list) else []


def _save_log(rows: List[Dict[str, Any]]) -> None:
    LOG_FILE.write_text(json.dumps(rows[:LOG_LIMIT], indent=2) + "\n", encoding="utf-8")


def _log_line(live: Dict[str, Any], plan: Dict[str, Any], write: Dict[str, Any], label: str) -> str:
    grid = live.get("grid_kw")
    grid_text = "Netz unbekannt" if grid is None else f"Netz {grid:.1f} kW"
    soll = plan.get("target_grid_kw")
    peak = plan.get("peak_shave_kw")
    peak_text = "Spitze unbekannt" if peak is None else f"Spitze {peak:.1f} kW"
    battery = plan.get("battery_setpoint_kw")
    if battery is None:
        battery_text = "Batterie-Soll unbekannt"
    else:
        battery_text = f"Batterie-Soll {battery:+.1f} kW ({plan.get('action')})"
    return f"{label}: {grid_text}, Zukauf/Einspeisung {soll:+.1f} kW, {peak_text}, {battery_text}. {write.get('write_text')}"


def _remember(live: Dict[str, Any], plan: Dict[str, Any], write: Dict[str, Any], label: str) -> List[Dict[str, Any]]:
    log = _load_log()
    now = datetime.now(TZ)
    fresh = True
    if log:
        try:
            previous = datetime.fromisoformat(log[0]["at"])
            fresh = (now - previous).total_seconds() >= SAMPLE_GAP_SEC
        except (KeyError, TypeError, ValueError):
            fresh = True
    if fresh:
        log.insert(
            0,
            {
                "at": now.isoformat(timespec="seconds"),
                "text": _log_line(live, plan, write, label),
                "command_sent": bool(write.get("command_sent")),
            },
        )
        _save_log(log)
    return log


# Unter diesem Zukauf schreibt die Planung nichts ins Register. 0,02 kW wäre nur Rauschen.
PLANNING_MIN_KW = 0.2


def planning_write_kw(raw: Optional[float]) -> Optional[float]:
    """Zukauf, der ins Register darf. Darunter None, es wird nichts geschrieben."""
    try:
        kw = round(float(raw), 2)
    except (TypeError, ValueError):
        return None
    if kw < PLANNING_MIN_KW:
        return None
    return kw


def _bms_is_writing(settings: Dict[str, Any]) -> bool:
    """Schreiben oder eine laufende Freigabe.

    Nach dem Abbruch bei unverändertem Soll hängt das Neulesen nicht mehr an release_pending.
    """
    if settings.get("real_mode"):
        return True
    if settings.get("release_pending") and _release_loop_locked(settings):
        return False
    return bool(settings.get("release_pending"))


def _auto_hold_blocked(settings: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Manuell aus: Planung, Gemeinschaft, Börse und Linearzukauf schalten nicht wieder ein."""
    if not settings.get("manual_off"):
        return None
    if (
        settings.get("real_mode")
        or settings.get("planning_hold")
        or settings.get("community_hold")
        or settings.get("exchange_hold")
        or settings.get("linear_hold")
    ):
        return save_settings(
            {
                "real_mode": False,
                "planning_hold": False,
                "community_hold": False,
                "exchange_hold": False,
                "linear_hold": False,
            }
        )
    return settings


def apply_planning_hold(
    settings: Optional[Dict[str, Any]] = None,
    live: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    global _manual_write_hold
    """Planung, keine Netzspitzen: Rest der letzten Tage ab 0,2 kW ins BMS-Register.

    Nur bei eingeschaltetem Schalter. Aus schreibt keinen Zukauf. Hielt die Planung
    vorher einen Wert, wird er freigegeben. Der angezeigte Empfohlene Zukauf zählt nicht.
    Liegt der Ladestand über dem Sockel, startet der Zukauf auch dann, wenn soc_stop
    vom letzten Sockel noch gesetzt ist. Auf oder unter dem Sockel bleibt der Stopp.
    """
    if settings is None:
        settings = load_settings()
    if settings.get("community_hold") or settings.get("exchange_hold"):
        return settings
    try:
        from energie_steuerung import load_settings as energy_settings

        planning_on = bool(energy_settings().get("algorithmische_planung"))
    except Exception:
        return settings
    if settings.get("manual_off") and planning_on:
        # Planung an: „Manuell aus“ darf den Grundverbrauchszukauf nicht still blockieren.
        settings = save_settings({"manual_off": False})
    blocked = _auto_hold_blocked(settings)
    if blocked is not None:
        return blocked
    holding = bool(settings.get("planning_hold"))
    if not planning_on:
        if _manual_write_hold and settings.get("real_mode") and not settings.get("manual_off"):
            # Nutzer hat Schreiben selbst eingeschaltet. Planung aus lässt den Schalter stehen.
            if holding:
                return save_settings({"planning_hold": False})
            return settings
        if holding:
            # Planung aus, auch händisch: Schreiben aus. Die Freigabe stellt Elektrikerwerte
            # zurück, lässt ein erkanntes Cloud-Zwangsladen aber stehen.
            return save_settings({"real_mode": False, "planning_hold": False})
        return settings
    _manual_write_hold = False
    raw = None
    try:
        from grundverbrauch_rechner import recommended_import_kw

        raw = recommended_import_kw(str(BACKEND_DIR))
    except Exception:
        # Lesefehler ist kein fehlender Bezug und schaltet das BMS nicht ab.
        return settings
    if raw is None:
        return settings
    try:
        risk_kw = round(float(raw), 2)
    except (TypeError, ValueError):
        return settings
    if risk_kw < PLANNING_MIN_KW:
        # Unter 0,2 kW nicht abschalten. Letzten Soll definiert halten.
        return settings
    kw = planning_write_kw(risk_kw)
    if kw is None:
        return settings
    stopped = _stopped_for_soc(settings, live, now)
    if stopped is not None:
        return stopped
    updates: Dict[str, Any] = {"real_mode": True, "target_grid_kw": kw, "planning_hold": True}
    if settings.get("soc_stop"):
        updates["soc_stop"] = False
    if (
        holding
        and settings.get("real_mode")
        and not settings.get("soc_stop")
        and abs(float(settings.get("target_grid_kw") or 0) - kw) < 0.01
    ):
        return settings
    return save_settings(updates)


def apply_community_hold(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Energiegemeinschaft ohne PV: frische Einspeisung der Mitglieder als Zukauf.

    Alle Mitglieder der Gemeinschaft werden addiert. Unter 0,2 kW wird
    nichts geschrieben. Mit PV-Anlage ist der Schalter aus, dann passiert hier nichts.
    """
    if settings is None:
        settings = load_settings()
    blocked = _auto_hold_blocked(settings)
    if blocked is not None:
        return blocked
    try:
        from energie_steuerung import load_settings as energy_settings

        use_community = bool(energy_settings().get("gemeinschaft_nutzen"))
    except Exception:
        return settings
    holding = bool(settings.get("community_hold"))
    if not use_community:
        if holding:
            updates: Dict[str, Any] = {"community_hold": False}
            if not settings.get("planning_hold") and not settings.get("exchange_hold"):
                updates["real_mode"] = False
            return save_settings(updates)
        return settings
    try:
        from energiegemeinschaft_mesh import peer_surplus_kw

        kw = planning_write_kw(peer_surplus_kw())
    except Exception:
        kw = None
    if kw is None:
        if holding:
            updates = {"community_hold": False}
            if not settings.get("planning_hold") and not settings.get("exchange_hold"):
                updates["real_mode"] = False
            return save_settings(updates)
        return settings
    stopped = _stopped_for_soc(settings)
    if stopped is not None:
        return stopped
    if (
        holding
        and settings.get("real_mode")
        and abs(float(settings.get("target_grid_kw") or 0) - kw) < 0.01
    ):
        return settings
    return save_settings({"real_mode": True, "target_grid_kw": kw, "community_hold": True})


def apply_exchange_hold(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Börsentarif: Buy nur unter der Preislinie, Sell nur darüber.

    Die kW kommen jedes Mal von den Schiebern. Der Zukauf wird auf das aktuelle
    Max. Netzbezug begrenzt. Zwischen den Linien wird nichts erzwungen.
    """
    if settings is None:
        settings = load_settings()
    blocked = _auto_hold_blocked(settings)
    if blocked is not None:
        return blocked
    if settings.get("community_hold"):
        return settings
    try:
        from energie_steuerung import load_settings as energy_settings

        use_tariff = bool(energy_settings().get("boersentarif_nutzen"))
    except Exception:
        return settings
    holding = bool(settings.get("exchange_hold"))
    if not use_tariff:
        if holding:
            updates: Dict[str, Any] = {"exchange_hold": False}
            if not settings.get("planning_hold"):
                updates["real_mode"] = False
            return save_settings(updates)
        return settings
    try:
        from boersenhandel import load_settings as trade_settings
        from boersenhandel import price_view, tariff_grid_kw

        trade = trade_settings()
        price = price_view(trade["exchange"], "24h", trade).get("current_ct_kwh")
    except Exception:
        return settings
    if price is None:
        return settings
    caps = install_caps_kw(settings)
    kw = tariff_grid_kw(
        price,
        trade["buy_ct_kwh"],
        trade["sell_ct_kwh"],
        trade.get("buy_kw"),
        trade.get("sell_kw"),
        caps["import_kw"],
        caps["sell_kw"],
    )
    if kw is None:
        if holding:
            updates = {"exchange_hold": False}
            if not settings.get("planning_hold"):
                updates["real_mode"] = False
            return save_settings(updates)
        return settings
    stopped = _stopped_for_soc(settings)
    if stopped is not None:
        return stopped
    if (
        holding
        and settings.get("real_mode")
        and abs(float(settings.get("target_grid_kw") or 0) - kw) < 0.01
    ):
        return settings
    return save_settings({"real_mode": True, "target_grid_kw": kw, "exchange_hold": True})


# Linearer Zukauf nur mit gespeichertem Schalter linear_zukauf.
# Fenster: zehn Prozentpunkte über dem BMS-Sockel bis knapp darüber.
# Auf oder unter dem Sockel: voller Zukauf (100 % von install_max_import_w),
# solange der Schalter an ist — Ziel ist, den SoC wieder über den Sockel zu heben.
SOC_RAMP_MARGIN = 10
# Nur Fallback, wenn kein Elektriker-Sockel (program_soc) lesbar ist.
SOC_RAMP_DEFAULT_SOCKEL = 20
# Am oberen Rand des Fensters, bevor die Gerade darüber liegt.
SOC_RAMP_START_FRACTION = 0.1


def reset_netzbezug_ramp_state() -> None:
    """Kein Prozesszustand. An/Aus steht in den Einstellungen."""
    return None


def _gespeicherter_max_import_w(settings: Optional[Dict[str, Any]]) -> float:
    """Gespeicherter Elektrikerwert install_max_import_w in Watt.

    Nicht die Wechselrichter-Nennleistung. Fehlt der Wert, gilt die gespeicherte Vorgabe.
    """
    raw = None if settings is None else settings.get("install_max_import_w")
    if raw in (None, ""):
        return float(INSTALL_DEFAULTS["install_max_import_w"])
    try:
        return float(str(raw).replace(",", ".").strip())
    except (TypeError, ValueError):
        return float(INSTALL_DEFAULTS["install_max_import_w"])


def _netzbezug_sockel_soc(sockel_soc: Optional[float]) -> float:
    """Storage-Sockel / Tauchziel in Prozent. Dynamisch, kein fixer 20/30-Wert."""
    if sockel_soc is None:
        return float(SOC_RAMP_DEFAULT_SOCKEL)
    try:
        return float(sockel_soc)
    except (TypeError, ValueError):
        return float(SOC_RAMP_DEFAULT_SOCKEL)


def netzbezug_rampe_schwelle(sockel_soc: Optional[float]) -> float:
    """Rampen-Start: eingestellter Sockel plus zehn Prozentpunkte."""
    return _netzbezug_sockel_soc(sockel_soc) + SOC_RAMP_MARGIN


def netzbezug_soc_rampe_kw(
    soc: Optional[float],
    sockel_soc: Optional[float],
    max_import_w: float,
) -> Optional[float]:
    """Linearer Zukauf im Fenster Sockel+10 bis über dem Sockel, in kW.

    Spitzenleistung ist der gespeicherte Max. Netzbezug, bei jeder Steuerung ein
    anderer Wert. Am oberen Rand 10 % davon, auf halbem Weg 50 %, am Sockel 100 %.
    Auf oder unter dem Sockel: voller Zukauf (100 % der Spitze), damit der Halt
    den SoC wieder über den Sockel heben kann. Über dem Fenster None.
    """
    if soc is None:
        return None
    try:
        soc_f = float(soc)
        peak_w = float(max_import_w)
    except (TypeError, ValueError):
        return None
    if peak_w <= 0:
        return None
    floor = _netzbezug_sockel_soc(sockel_soc)
    upper = floor + SOC_RAMP_MARGIN
    if soc_f > upper:
        return None
    if soc_f <= floor:
        return round(peak_w / 1000.0, 2)
    fraction = (upper - soc_f) / float(SOC_RAMP_MARGIN)
    fraction = min(1.0, max(SOC_RAMP_START_FRACTION, fraction))
    return round(peak_w * fraction / 1000.0, 2)


def _linear_window_kw(
    settings: Optional[Dict[str, Any]],
    live: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Optional[float]:
    """Rampen-Soll, solange der Schalter an ist und der Ladestand im Fenster oder darunter liegt."""
    if not settings or not _flag_on(settings.get("linear_zukauf")):
        return None
    floor = _electrician_soc_limit(settings, now)
    soc = _live_soc(live)
    if floor is None or soc is None:
        return None
    return netzbezug_soc_rampe_kw(soc, floor, _gespeicherter_max_import_w(settings))


def _grundverbrauch_floor_kw() -> Optional[float]:
    """Rest der letzten Tage vom Grundverbrauchsrechner als Untergrenze in kW.

    Fehlt der Wert oder ist er 0, gibt es keine Untergrenze. 0 kW darf die
    Rampe nicht auf 0 ziehen und hebt sie auch nicht an.
    """
    try:
        from grundverbrauch_rechner import recommended_import_kw

        raw = recommended_import_kw(str(BACKEND_DIR))
    except Exception:
        return None
    try:
        if raw is None:
            return None
        kw = round(max(0.0, float(raw)), 2)
    except (TypeError, ValueError):
        return None
    if kw < PLANNING_MIN_KW:
        return None
    return kw


def _other_hold_active(settings: Dict[str, Any]) -> bool:
    return bool(
        settings.get("planning_hold")
        or settings.get("community_hold")
        or settings.get("exchange_hold")
    )


def apply_linear_zukauf(
    settings: Optional[Dict[str, Any]] = None,
    live: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Schalter „Linearzukauf ab 10 Prozent“: Rampe im Fenster, voller Zukauf darunter.

    Aus, oder Ladestand über dem Fenster: kein linearer Zukauf. Lief er vorher,
    wird der Halt gelöst, ohne einen parallel laufenden Planungshalt auszuschalten.
    Im Fenster und auf/unter dem Sockel: linear_hold an, real_mode an, soc_stop aus.
    Unter dem Sockel gilt voller Zukauf aus install_max_import_w. Ein niedrigerer
    planning_hold-Soll darf die Rampe nicht stehen lassen.
    Der berechnete Zukauf liegt nie unter dem empfohlenen Wert vom
    Grundverbrauchsrechner. Liegt die Gerade darunter, gilt der empfohlene Zukauf.
    """
    if settings is None:
        settings = load_settings()
    blocked = _auto_hold_blocked(settings)
    if blocked is not None:
        return blocked
    enabled = _flag_on(settings.get("linear_zukauf"))
    holding = bool(settings.get("linear_hold"))
    if not enabled:
        if not holding:
            return settings
        updates: Dict[str, Any] = {"linear_hold": False}
        if not _other_hold_active(settings):
            updates["real_mode"] = False
        return save_settings(updates)
    floor = _electrician_soc_limit(settings, now)
    soc = _live_soc(live)
    if floor is None or soc is None:
        return settings
    kw = netzbezug_soc_rampe_kw(soc, floor, _gespeicherter_max_import_w(settings))
    if kw is None:
        # Über dem Fenster: linearen Halt lösen, Planungshalt nicht anfassen.
        if not holding:
            return settings
        updates = {"linear_hold": False}
        if not _other_hold_active(settings):
            updates["real_mode"] = False
        return save_settings(updates)
    floor_kw = _grundverbrauch_floor_kw()
    # Nur eine positive Empfehlung hebt die Rampe. 0 kW lässt sie stehen.
    if floor_kw is not None and floor_kw > kw:
        kw = floor_kw
    updates: Dict[str, Any] = {"real_mode": True, "target_grid_kw": kw, "linear_hold": True}
    if settings.get("soc_stop"):
        updates["soc_stop"] = False
    if (
        holding
        and settings.get("real_mode")
        and not settings.get("soc_stop")
        and abs(float(settings.get("target_grid_kw") or 0) - kw) < 0.01
    ):
        return settings
    return save_settings(updates)


def runner_write(settings: Dict[str, Any], plan: Dict[str, Any], live: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Register für Zukauf und Einspeisung nur, wenn eine der drei Planungen an ist
    oder der Nutzer auf der BMS-Seite selbst „Ins Register schreiben“ eingeschaltet hat.

    Beim Ausschalten prüft der Sonderbetrieb einmal die Elektrikerwerte.
    Ein späterer manueller Befehl wird nicht wieder überschrieben.
    """
    if not settings.get("real_mode") and not settings.get("electrician_restore_done"):
        from sonderbetrieb import restore_electrician_if_idle

        restored = restore_electrician_if_idle(settings)
        if restored.get("wrote"):
            return _write_result(bool(restored.get("ok")), restored.get("message") or "")
    if not _runner_enabled() and not settings.get("real_mode") and not _release_due(settings):
        return _write_result(
            False,
            "Planung, Energiegemeinschaft und Börse aus. Zukauf und Einspeisung bleiben stehen.",
        )
    return apply_write(settings, plan, live)


def soll_netzbezug_kw(
    settings: Optional[Dict[str, Any]],
    live: Optional[Dict[str, Any]] = None,
    planning_on: bool = False,
    now: Optional[datetime] = None,
) -> float:
    """Soll-Netzbezug, bevor apply_write schreibt. Schreibt selbst nicht.

    Ohne „Planung, keine Netzspitzen“ und ohne aktives Schreiben: kein Zukauf (0).
    Mit Planung oder wenn real_mode / ein Halt schon läuft: der gespeicherte
    target_grid_kw, auch negativ. Negativ ist Einspeisung und wird nicht auf 0 gezogen.
    Den linearen Zukauf setzt apply_linear_zukauf vorher dort hinein,
    solange der Schalter an ist und der Ladestand im Fenster oder darunter liegt.
    Das Modbus-Schreiben bleibt an real_mode („Ins Register schreiben“) gebunden.
    """
    del live, now
    data = settings or {}
    try:
        raw = float(data.get("target_grid_kw") or 0)
    except (TypeError, ValueError):
        return 0.0
    base = raw if raw < 0 else max(0.0, raw)
    active = bool(
        data.get("real_mode")
        or data.get("planning_hold")
        or data.get("community_hold")
        or data.get("exchange_hold")
    )
    if not planning_on and not active:
        return 0.0
    return base


_mac_tracker_started = False
_mac_tracker_last = 0.0
_logger_resolver_started = False
_logger_resolve_messages: List[str] = []
LOGGER_RESOLVE_OK_SEC = 15 * 60
LOGGER_RESOLVE_MIN_SEC = 30
LOGGER_RESOLVE_MAX_SEC = 15 * 60


def _updates_are_published_here() -> bool:
    """Nur der Veröffentlichungs-Pi. Eine Slave-Steuerung hat diese Datei nicht."""
    try:
        from public_update import is_publisher
        return bool(is_publisher())
    except Exception:
        return False


def _logger_fallback_host(settings: Dict[str, Any]) -> str:
    return (
        _host(settings.get("logger_last_known_ip"))
        or _host(settings.get("modbus_host"))
        or _host(settings.get("logger_ip"))
    )


def _log_logger_resolve(message: str) -> None:
    text = f"bms-logger: {message}"
    print(text, flush=True)
    _logger_resolve_messages.append(text)
    del _logger_resolve_messages[:-20]


def _pick_local_logger(settings: Dict[str, Any], items: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Ein Logger im Netz gilt. Bei mehreren nur die gespeicherte Seriennummer."""
    usable = [item for item in items if _host(item.get("ip")) and _format_mac(item.get("mac"))]
    try:
        serial = int(settings.get("logger_serial") or 0)
    except (TypeError, ValueError):
        serial = 0
    if serial:
        for item in usable:
            try:
                found_serial = int(item.get("serial") or 0)
            except (TypeError, ValueError):
                found_serial = 0
            if found_serial == serial:
                return item
    if len(usable) == 1:
        return usable[0]
    return None


def _remember_confirmed_logger(settings: Dict[str, Any], found: Dict[str, Any]) -> Dict[str, Any]:
    host = _host(found.get("ip"))
    mac = _format_mac(found.get("mac"))
    fallback = _logger_fallback_host(settings)
    try:
        serial = int(found.get("serial") or settings.get("logger_serial") or 0)
    except (TypeError, ValueError):
        serial = 0
    if not host or not mac:
        message = f"Logger-Antwort ohne IP oder MAC. Adresse {fallback or 'keine'} bleibt."
        _log_logger_resolve(message)
        return {"ok": False, "ip": fallback, "message": message}
    changed = (
        _host(settings.get("modbus_host")) != host
        or _host(settings.get("logger_ip")) != host
        or _format_mac(settings.get("logger_mac")) != mac
        or _host(settings.get("logger_last_known_ip")) != host
        or (serial and int(settings.get("logger_serial") or 0) != serial)
    )
    if not changed:
        return {
            "ok": True,
            "changed": False,
            "ip": host,
            "mac": mac,
            "message": f"Logger {host} ist schon eingetragen.",
        }
    now = datetime.now(TZ).isoformat(timespec="seconds")
    settings["logger_last_known_ip"] = host
    if not any(item.get("control") for item in settings.get("tracked_inverters") or []):
        settings["tracked_inverters"] = list(settings.get("tracked_inverters") or []) + [{
            "id": "control",
            "name": "Steuer-Logger",
            "mac": mac,
            "serial": serial,
            "ip": host,
            "port": 8899,
            "unit": 1,
            "role": "erzeugung",
            "control": True,
            "tracked_at": now,
        }]
    _sync_control_logger(settings, host, mac, serial, now)
    if int(settings.get("modbus_port") or 0) in (0, 502):
        settings["modbus_port"] = 8899
    try:
        _persist_settings(settings)
    except Exception as exc:
        message = f"Logger {host} gefunden, Speichern fehlgeschlagen ({exc}). Adresse {fallback or 'keine'} bleibt."
        _log_logger_resolve(message)
        return {"ok": False, "ip": fallback, "message": message}
    ha_note = ""
    try:
        ha = sync_logger_to_ha(host, mac, serial)
        if not ha.get("ok"):
            ha_note = " " + str(ha.get("message") or "Home Assistant nicht nachgezogen.")
    except Exception as exc:
        ha_note = f" Home Assistant nicht nachgezogen ({exc})."
    message = f"Logger {host} · MAC {mac} eingetragen.{ha_note}".strip()
    _log_logger_resolve(message)
    return {"ok": True, "changed": True, "ip": host, "mac": mac, "serial": serial, "message": message}


def resolve_logger_address() -> Dict[str, Any]:
    """Logger im lokalen Netz finden und die Adresse eintragen. Wirft nie.

    Der Veröffentlichungs-Pi bleibt bei seiner eingetragenen Adresse.
    Eine Slave-Steuerung prüft die aktuelle Adresse und sucht nur, wenn sie nicht antwortet.
    Ein Fehlschlag lässt die letzte bekannte Adresse stehen.
    """
    try:
        settings = load_settings()
        fallback = _logger_fallback_host(settings)
        if _updates_are_published_here():
            return {
                "ok": True,
                "skipped": True,
                "ip": fallback,
                "message": "Veröffentlichungs-Pi sucht nicht selbst.",
            }
        current = _host(settings.get("modbus_host")) or _host(settings.get("logger_ip"))
        if current:
            try:
                confirmed = _confirm_logger_at_ip(current)
            except Exception as exc:
                confirmed = None
                _log_logger_resolve(f"Prüfung von {current} fehlgeschlagen ({exc}).")
            if confirmed:
                return _remember_confirmed_logger(settings, confirmed)
        try:
            items = discover_loggers(timeout=2.0) or []
        except Exception as exc:
            items = []
            _log_logger_resolve(f"Netzsuche fehlgeschlagen ({exc}).")
        chosen = _pick_local_logger(settings, items)
        if not chosen:
            if len(items) > 1:
                message = (
                    f"Mehrere Logger im Netz ({len(items)}), keine eindeutige Seriennummer. "
                    f"Adresse {fallback or 'keine'} bleibt."
                )
            else:
                message = f"Kein Logger im lokalen Netz. Adresse {fallback or 'keine'} bleibt."
            _log_logger_resolve(message)
            return {"ok": False, "ip": fallback, "message": message}
        return _remember_confirmed_logger(settings, chosen)
    except Exception as exc:
        fallback = ""
        try:
            fallback = _logger_fallback_host(load_settings())
        except Exception:
            fallback = ""
        message = f"Suche fehlgeschlagen ({exc}). Adresse {fallback or 'keine'} bleibt."
        _log_logger_resolve(message)
        return {"ok": False, "ip": fallback, "message": message}


def _ensure_logger_resolver() -> None:
    """Hintergrundsuche. Ein Fehler hier stoppt den Lese- und Schreiblauf nicht."""
    global _logger_resolver_started
    if _logger_resolver_started:
        return
    _logger_resolver_started = True

    def loop() -> None:
        delay = 5.0
        while True:
            try:
                time.sleep(delay)
                result = resolve_logger_address()
                if result.get("ok"):
                    delay = float(LOGGER_RESOLVE_OK_SEC)
                else:
                    delay = min(float(LOGGER_RESOLVE_MAX_SEC), max(float(LOGGER_RESOLVE_MIN_SEC), delay * 2))
                    _log_logger_resolve(f"Nächster Versuch in {int(delay)} Sekunden.")
            except Exception as exc:
                delay = min(float(LOGGER_RESOLVE_MAX_SEC), max(float(LOGGER_RESOLVE_MIN_SEC), delay * 2))
                _log_logger_resolve(
                    f"Hintergrundsuche abgebrochen ({exc}). Lesen läuft weiter. "
                    f"Nächster Versuch in {int(delay)} Sekunden."
                )

    threading.Thread(target=loop, name="bms-logger-resolve", daemon=True).start()


def _ensure_mac_tracker() -> None:
    """Periodisch Logger-MAC/IP prüfen und Änderungen nach Home Assistant schreiben."""
    global _mac_tracker_started, _mac_tracker_last
    if _mac_tracker_started:
        return
    _mac_tracker_started = True

    def loop() -> None:
        global _mac_tracker_last
        # Sofort einmal, danach alle LOGGER_TRACK_GAP_SEC (3600 = stündlich) für jede gespeicherte MAC.
        # Kein PV-Poller: die Anzeige liest nur Home Assistant, nicht die Solarman-Register.
        _mac_tracker_last = time.monotonic() - LOGGER_TRACK_GAP_SEC
        while True:
            try:
                now = time.monotonic()
                if now - _mac_tracker_last >= LOGGER_TRACK_GAP_SEC:
                    refresh_tracked_inverters()
                    _mac_tracker_last = time.monotonic()
            except Exception:
                pass
            time.sleep(15)

    threading.Thread(target=loop, name="bms-mac-tracker", daemon=True).start()


def _shadow_read_measurements(settings: Dict[str, Any]) -> None:
    """Messregister auf der bestehenden Logger-Sperre lesen und nur vergleichen.

    Ist die Sperre belegt, wird keine weitere Verbindung geöffnet. Schreiben
    passiert hier nicht. Home Assistant wird nicht gestoppt.
    """
    from bms_handoff import fallback_to_ha, ha_must_stay_running, record_shadow

    ha_must_stay_running()
    if not _logger_io.acquire(blocking=False):
        record_shadow(None, "Logger belegt, keine weitere Verbindung")
        return
    link: Optional[_LoggerRead] = None
    try:
        host = _host(settings.get("modbus_host") or settings.get("logger_ip"))
        if not host:
            record_shadow(None, "Logger-Adresse fehlt")
            return
        try:
            hinted = int(settings.get("logger_serial") or 0)
        except (TypeError, ValueError):
            hinted = 0
        serial = _serial_for_logger(host, hinted, settings, refresh=False)
        if not serial:
            record_shadow(None, "Solarman-Seriennummer fehlt")
            return
        link = _LoggerRead.connect(settings, serial)
        battery = link.read_span(0x024C, 3, attempts=1, timeout=1.5)
        grid = link.read_span(0x0271, 1, attempts=1, timeout=1.5)
        pv = link.read_span(0x02A0, 2, attempts=1, timeout=1.5)
        pv_w = int(pv[0]) + int(pv[1])
        direct = {
            "soc_percent": int(battery[0]),
            "battery_kw": round(-_signed16(battery[2]) / 1000.0, 3),
            "grid_kw": round(_signed16(grid[0]) / 1000.0, 3),
            "pv_kw": round(pv_w / 1000.0, 3),
            "sampled_at": time.time(),
            "source": "direct",
        }
        words, sensor_error = _read_sensor_words(link)
        try:
            from solarman_sensors import decode_sensors, hold_sensor_rows

            direct["sensors"] = hold_sensor_rows(decode_sensors(words), fresh=True)
        except Exception as exc:
            direct["sensors"] = []
            sensor_error = sensor_error or str(exc)
        direct["pv_kw"] = _pv_kw_from_sensors(pv_w, direct["sensors"])
        if _sensor_watts(direct["sensors"], "Total Grid Power") == "NA":
            direct["grid_kw"] = None
        if _sensor_watts(direct["sensors"], "Battery Power") == "NA":
            direct["battery_kw"] = None
        if _sensor_watts(direct["sensors"], "Battery SOC") == "NA":
            direct["soc_percent"] = None
        if sensor_error:
            direct["sensor_error"] = sensor_error
        try:
            status_values = _read_status_map(link)
            if status_values:
                direct["registers"] = _format_status_map(status_values)
                _store_direct_registers(direct["registers"])
        except OSError:
            pass
        record_shadow(direct, None)
    except OSError as exc:
        fallback_to_ha(str(exc))
    finally:
        if link is not None:
            link.close()
        _logger_io.release()


def _sensor_watts(rows: List[Dict[str, Any]], name: str):
    """Zahl, 'NA' nach Ablauf der Haltezeit, oder None wenn der Sensor fehlt."""
    for row in rows:
        if not isinstance(row, dict) or row.get("name") != name:
            continue
        value = row.get("value")
        if value == "NA":
            return "NA"
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        return None
    return None


def _pv_kw_from_sensors(string_watts: float, rows: List[Dict[str, Any]]):
    """PV1+PV2 plus Mikroinverter. Ein abgelaufener Sensor macht die Summe zu NA."""
    parts = [
        _sensor_watts(rows, "PV1 Power"),
        _sensor_watts(rows, "PV2 Power"),
        _sensor_watts(rows, "Microinverter Power"),
    ]
    if any(part == "NA" for part in parts):
        return None
    total = float(string_watts)
    micro = parts[2]
    if isinstance(micro, float):
        total += micro
    return round(total / 1000.0, 3)


def _read_sensor_words(link: _LoggerRead) -> tuple:
    """Weitere Ausgangsregister auf derselben Verbindung. Ein Fehlschlag löscht die Steuerwerte nicht."""
    from solarman_sensors import SENSOR_SPANS

    words: Dict[int, int] = {}
    errors: List[str] = []
    for address, count in SENSOR_SPANS:
        try:
            got = link.read_span(address, count, attempts=1, timeout=1.5)
        except OSError as exc:
            errors.append(f"0x{address:04X}: {exc}")
            continue
        for offset, word in enumerate(got):
            words[int(address) + offset] = int(word) & 0xFFFF
    return words, "; ".join(errors)


_tick_began = 0.0
_tick_finished = 0.0
_relaunch_lock = threading.Lock()
_REGISTER_UNSEEN = object()
_last_register_fingerprint: Any = _REGISTER_UNSEEN
_register_stale_ticks = 0
_last_recovery_reason = ""


def reset_bms_recovery_state() -> None:
    """Zähler der automatischen BMS-Wiederherstellung zurücksetzen (Tests)."""
    global _last_register_fingerprint, _register_stale_ticks, _last_recovery_reason
    _last_register_fingerprint = _REGISTER_UNSEEN
    _register_stale_ticks = 0
    _last_recovery_reason = ""


def _writer_tick_stalled(now: Optional[float] = None) -> bool:
    """True, wenn der aktuelle Schreibdurchgang die Grenze überschritten hat.

    Ein abgeschlossener Takt, auch mit anschließender Pause, ist kein Hänger.
    """
    began = _tick_began
    finished = _tick_finished
    if began <= 0 or finished >= began:
        return False
    clock = time.monotonic() if now is None else float(now)
    return clock - began > WRITE_TICK_LIMIT_SEC


def _purchase_hold_for_recovery(settings: Optional[Dict[str, Any]]) -> bool:
    """Zukauf-Halt: Elektrikerwerte dürfen bei der Wiederherstellung nicht angefasst werden."""
    data = settings or {}
    if data.get("manual_off"):
        return False
    if data.get("linear_hold") or data.get("planning_hold") or data.get("community_hold") or data.get("exchange_hold"):
        return True
    return _purchase_hold_active(data)


def _bms_recovery_watch_active(settings: Optional[Dict[str, Any]]) -> bool:
    """Überwachung nur, wenn BMS schreiben oder Zukauf halten soll."""
    data = settings or {}
    if data.get("manual_off"):
        return False
    return bool(
        data.get("real_mode")
        or data.get("linear_hold")
        or data.get("planning_hold")
        or data.get("community_hold")
        or data.get("exchange_hold")
        or _flag_on(data.get("linear_zukauf"))
    )


def _bms_register_fingerprint(regs: Optional[Dict[str, Any]] = None) -> Optional[tuple]:
    """Frischheit des BMS-Registerstands. sampled_at ändert sich bei jedem erfolgreichen Lesen."""
    data = regs
    if data is None:
        with _direct_registers_lock:
            data = dict(_direct_registers)
    if not data:
        return None
    stamp = data.get("sampled_at")
    if stamp is None:
        return None
    try:
        return ("t", float(stamp))
    except (TypeError, ValueError):
        return None


def note_register_hang_check(
    settings: Optional[Dict[str, Any]],
    regs: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Echter Hänger: BMS-Register-Snapshot über viele Takte ohne Aktualisierung.

    Lastschwankungen und Soll/Grundverbrauch gegen Register zählen nicht.
    Liefert den Neustartgrund nach REGISTER_STALE_TICKS unveränderten Takten.
    """
    global _last_register_fingerprint, _register_stale_ticks, _last_recovery_reason
    if not _bms_recovery_watch_active(settings):
        _last_register_fingerprint = _REGISTER_UNSEEN
        _register_stale_ticks = 0
        return None
    fp = _bms_register_fingerprint(regs)
    if _last_register_fingerprint is _REGISTER_UNSEEN:
        if fp is None:
            return None
        _last_register_fingerprint = fp
        _register_stale_ticks = 0
        return None
    if fp is not None and fp != _last_register_fingerprint:
        _last_register_fingerprint = fp
        _register_stale_ticks = 0
        return None
    # Gleicher Stand (oder kurz kein neuer Snapshot nach bekanntem Stand).
    if fp is None and _last_register_fingerprint is _REGISTER_UNSEEN:
        return None
    _register_stale_ticks += 1
    if _register_stale_ticks < REGISTER_STALE_TICKS:
        return None
    reason = f"BMS-Register seit {REGISTER_STALE_TICKS} Takten unverändert"
    _last_recovery_reason = reason
    return reason


def prepare_bms_recovery(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Vor dem Neustart: Schreibmerker löschen, Elektrikerwerte bei Zukauf-Halt unangetastet.

    Kein Freigabe-Schreiben, kein Zurücksetzen von real_mode / linear_hold / planning_hold.
    """
    global _register_stale_ticks, _last_register_fingerprint
    holding = _purchase_hold_for_recovery(settings)
    _forget_confirmed()
    _register_stale_ticks = 0
    _last_register_fingerprint = _REGISTER_UNSEEN
    try:
        base = INVERTERS.get((settings or {}).get("inverter"), INVERTERS[DEFAULT_INVERTER])
        link = resolve_ha_link(str((settings or {}).get("inverter") or ""), (settings or {}).get("known_entry_ids") or [])
        item = _control_item(base, link)
        _drop_hold_confirmed(item)
    except Exception:
        pass
    return {
        "purchase_hold": holding,
        "electrician_untouched": True,
        "real_mode": bool((settings or {}).get("real_mode")),
        "linear_hold": bool((settings or {}).get("linear_hold")),
        "planning_hold": bool((settings or {}).get("planning_hold")),
    }


def recover_bms_service(reason: str, settings: Optional[Dict[str, Any]] = None) -> bool:
    """BMS-Dienst neu laden: hängender Schreibpfad oder eingefrorener Register-Stand.

    Bei aktivem Zukauf-Halt bleiben Elektrikerwerte stehen. Der Prozessstart schreibt
    den Zukauf-Soll erneut, ohne Freigabe dazwischen.
    """
    global _last_recovery_reason
    data = settings if settings is not None else load_settings()
    prepared = prepare_bms_recovery(data)
    _last_recovery_reason = str(reason or "")
    hold_note = " Zukauf-Halt bleibt, Elektrikerwerte unangetastet." if prepared["purchase_hold"] else ""
    print(f"bms-recovery: {reason}.{hold_note}", flush=True)
    _relaunch_app(reason)
    return True


def _relaunch_app(reason: str) -> None:
    """Dashboard-Prozess ersetzen. Ein hängender Thread lässt sich nicht einzeln beenden.

    Nur der echte Dashboard-Start setzt MINER_DASHBOARD_APP. Tests und Importe bleiben stehen.
    Zwei Neustarts dicht hintereinander werden ausgelassen.
    """
    if os.environ.get("MINER_DASHBOARD_APP") != "1":
        print(f"bms-watchdog: {reason}. Neustart nur im Dashboard-Prozess.", flush=True)
        return
    with _relaunch_lock:
        stamp_path = Path("/dev/shm/bms_last_relaunch")
        now = time.time()
        try:
            last = float(stamp_path.read_text(encoding="utf-8") or 0)
        except (OSError, ValueError):
            last = 0.0
        if now - last < RELAUNCH_COOLDOWN_SEC:
            print(f"bms-watchdog: {reason}. Neustart liegt noch in der Pause.", flush=True)
            return
        try:
            stamp_path.write_text(str(now), encoding="utf-8")
        except OSError:
            pass
    print(f"bms-watchdog: {reason}. Dashboard wird neu gestartet.", flush=True)
    python = sys.executable
    app = str(BACKEND_DIR / "app.py")
    log_dir = Path(os.environ.get("MINER_LOG_DIR", "/dev/shm/minersteuerung/logs"))
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_fp = open(log_dir / "Flask_Backend.log", "a", encoding="utf-8")
    except OSError:
        log_fp = subprocess.DEVNULL
    code = (
        "import os, time\n"
        f"old = {os.getpid()}\n"
        "time.sleep(1)\n"
        "try:\n"
        "    os.kill(old, 9)\n"
        "except OSError:\n"
        "    pass\n"
        "time.sleep(0.5)\n"
        f"os.chdir({str(BACKEND_DIR)!r})\n"
        f"os.execv({python!r}, [{python!r}, {app!r}])\n"
    )
    subprocess.Popen(
        [python, "-c", code],
        cwd=str(BACKEND_DIR),
        start_new_session=True,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
        env=os.environ.copy(),
    )
    time.sleep(0.2)
    os._exit(75)


def _apply_hold_tick(settings: Dict[str, Any], live: Dict[str, Any]) -> Dict[str, Any]:
    """Sockel, Planung und Linearzukauf setzen den Soll — unabhängig vom Schreib-Gate.

    Die Schreibsperre darf den Linearzukauf im Fenster nicht still verwerfen.
    Register-Schreiben folgt danach nur bei freigegebenem direktem Weg.
    """
    settings = maybe_autocapture_install(settings)
    settings = apply_soc_gate(settings, live)
    settings = apply_community_hold(settings)
    if not settings.get("community_hold"):
        settings = apply_exchange_hold(settings)
    # Planung prüft den Grundverbrauchsrechner bei jedem Tick. Ab 0,2 kW
    # setzt sie target_grid_kw und schaltet real_mode ein, auch wenn beides
    # vorher aus war. Ausgeschalteter Schalter „keine Netzspitzen“ gibt frei.
    if not settings.get("community_hold") and not settings.get("exchange_hold"):
        settings = apply_planning_hold(settings, live)
    settings = apply_linear_zukauf(settings, live)
    return settings


def _read_loop() -> None:
    global _tick_began, _tick_finished
    while True:
        _tick_began = time.monotonic()
        try:
            from bms_handoff import (
                ensure_direct_writes_for_bms,
                ha_must_stay_running,
                register_writes_allowed,
                touch_read_heartbeat,
            )

            touch_read_heartbeat()
            ha_must_stay_running()
            settings = load_settings()
            _shadow_read_measurements(settings)
            live = read_live()
            if _sample_is_stale(live):
                time.sleep(SAMPLE_GAP_SEC)
                continue
            # Holds zuerst: Linearzukauf/Planung setzen den Soll auch dann,
            # wenn der direkte Schreibweg noch nicht freigegeben war.
            settings = _apply_hold_tick(settings, live)
            # Alleiniger BMS-Weg: Cutoff an, HA-/Legacy-Schreiben aus → direct frei.
            ensure_direct_writes_for_bms(settings)
            if register_writes_allowed():
                if settings.get("real_mode"):
                    reapply_dauerzukauf_test()
                # Linearer Zukauf steht nur bei angeschaltetem Schalter in target_grid_kw.
                target_kw = soll_netzbezug_kw(settings, live, _planning_enabled())
                plan = simulate(
                    live.get("grid_kw"),
                    live.get("battery_kw"),
                    target_kw,
                    settings["peak_cap_kw"],
                )
                item = INVERTERS[settings["inverter"]]
                write = runner_write(settings, plan, live)
                text = write.get("write_text") or ""
                if settings.get("real_mode") or write.get("command_sent") or "Abweichung" in text:
                    _remember(live, plan, write, item["label"])
            if not settings.get("real_mode"):
                try:
                    if _queue_release_if_drift(settings):
                        settings = load_settings()
                except Exception:
                    pass
            try:
                _audit_snapshot_if_due(settings)
            except Exception:
                pass
            # Einmal pro Takt: echter Hänger, wenn der Register-Snapshot nicht mehr
            # aktualisiert wird (nicht Soll/Last-Abweichung). Bei Zukauf-Halt bleiben
            # Elektrikerwerte unangetastet.
            hang_reason = note_register_hang_check(settings)
            if hang_reason:
                recover_bms_service(hang_reason, settings)
        except Exception:
            pass
        finally:
            _tick_finished = time.monotonic()
        time.sleep(SAMPLE_GAP_SEC)


def _start_read_thread() -> None:
    global _writer_started, _writer_thread
    if _writer_thread is not None and _writer_thread.is_alive():
        return
    _writer_started = True
    _writer_thread = threading.Thread(target=_read_loop, name="bms-modbus", daemon=True)
    _writer_thread.start()


def _supervise_read_thread() -> None:
    """Thread neu starten, wenn er tot ist. Hängt der Schreibpfad, den Prozess ersetzen.

    Ein lebendiger Thread, der im Logger-Aufruf steckt, schreibt keinen Herzschlag mehr
    und lässt sich nicht einzeln abbrechen. Dann startet das Dashboard neu.
    Eingefrorene BMS-Register über viele Takte prüft die Schreibschleife selbst.
    """
    while True:
        time.sleep(5)
        alive = _writer_thread is not None and _writer_thread.is_alive()
        if alive and _writer_tick_stalled():
            try:
                settings = load_settings()
            except Exception:
                settings = None
            recover_bms_service(
                f"Schreibpfad hängt seit über {int(WRITE_TICK_LIMIT_SEC)} Sekunden",
                settings,
            )
            continue
        if alive:
            continue
        try:
            from bms_handoff import note_read_thread_dead

            note_read_thread_dead()
        except Exception:
            pass
        _start_read_thread()


def _ensure_writer() -> None:
    global _read_supervisor_started
    _ensure_mac_tracker()
    _ensure_logger_resolver()
    _start_read_thread()
    if _read_supervisor_started:
        return
    _read_supervisor_started = True
    threading.Thread(target=_supervise_read_thread, name="bms-read-watchdog", daemon=True).start()


def _on_off_label(value: int) -> str:
    return "on" if int(value) else "off"


def _work_mode_label(value: int) -> str:
    return {
        WORK_MODE_EXPORT_FIRST: "Export First",
        WORK_MODE_ZERO_EXPORT_CT: "Zero Export To CT",
    }.get(int(value), str(value))


def _pattern_label(value: int) -> str:
    return {
        ENERGY_PATTERN_BATTERY_FIRST: "Battery First",
        ENERGY_PATTERN_LOAD_FIRST: "Load First",
    }.get(int(value), str(value))


def _program_charge_label(value: int) -> str:
    value = int(value)
    if value & 1:
        return "Grid"
    if value & TOU_SELL_BIT:
        return "Sell"
    return "Battery"


# Anzeige-Sollwerte in wenigen Blöcken. Nicht zwölf einzelne Verbindungen:
# der Logger lässt dann das Neulesen fallen.
_STATUS_SPANS = (
    (0x0068, 1),
    (0x006C, 2),
    (0x0080, 5),
    (0x008D, 5),
    (0x009E, 1),
    (0x00AA, 1),
    (0x00B0, 1),
    (0x00BF, 1),
)
_direct_registers: Dict[str, Any] = {}
_direct_registers_lock = threading.Lock()


def _store_direct_registers(regs: Dict[str, Any]) -> None:
    global _direct_registers
    with _direct_registers_lock:
        _direct_registers = dict(regs)


def _read_status_map(link: _LoggerRead) -> Dict[int, int]:
    """Sollregister auf einer schon offenen Solarman-Verbindung."""
    values: Dict[int, int] = {}
    for address, count in _STATUS_SPANS:
        words = link.read_span(address, count, attempts=1, timeout=1.5)
        for offset, word in enumerate(words):
            values[address + offset] = int(word)
    return values


def _format_status_map(values: Dict[int, int]) -> Dict[str, Any]:
    return {
        "zero_export_w": str(values[0x0068]),
        "work_mode": _work_mode_label(values[0x008E]),
        "energy_pattern": _pattern_label(values[0x008D]),
        "peak_w": str(values[0x00BF]),
        "grid_charge": _on_off_label(values[0x0082]),
        "grid_charge_a": str(values[0x0080]),
        "max_charge_a": str(values[0x006C]),
        "max_discharge_a": str(values[0x006D]),
        "program_soc": str(values[0x00AA]),
        "program_charging": _program_charge_label(values[0x00B0]),
        "program_power": str(values[0x009E]),
        "max_export_w": str(values[0x008F]),
        "solar_sell": _on_off_label(values[0x0091]),
        "source": "direct",
        "sampled_at": time.time(),
    }


def _read_inverter_registers(settings: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Sollwerte direkt vom Logger, nur wenn die Lese-Verbindung gerade frei ist."""
    host = _host(settings.get("modbus_host") or settings.get("logger_ip"))
    try:
        hinted = int(settings.get("logger_serial") or 0)
    except (TypeError, ValueError):
        return None
    if not host:
        return None
    if not _logger_io.acquire(blocking=False):
        return None
    link: Optional[_LoggerRead] = None
    try:
        serial = _serial_for_logger(host, hinted, settings)
        if not serial:
            return None
        link = _LoggerRead.connect(settings, serial)
        formatted = _format_status_map(_read_status_map(link))
    except (OSError, KeyError):
        return None
    finally:
        if link is not None:
            link.close()
        _logger_io.release()
    _store_direct_registers(formatted)
    return formatted


def _read_register_state_ha(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Früher Home Assistant. Die Steuerung liest Register nur noch direkt."""
    del settings
    return {}


def read_register_state() -> Dict[str, Any]:
    """Soll-Register aus der direkten Solarman-Lesung.

    Dieselbe Verbindung wie Netz, PV und Batterie. Home Assistant wird nicht
    gefragt. Eine eigene Verbindung vom Seitenabruf gibt es nicht: der letzte
    Stand der Lese-Schleife reicht für die Driftprüfung.
    """
    with _direct_registers_lock:
        cached = dict(_direct_registers)
    if cached.get("max_export_w") not in (None, "") and cached.get("solar_sell") not in (None, ""):
        return cached
    try:
        from bms_handoff import last_direct

        direct = last_direct()
    except Exception:
        direct = {}
    regs = direct.get("registers") if isinstance(direct, dict) else None
    if isinstance(regs, dict) and regs.get("max_export_w") not in (None, ""):
        return dict(regs)
    return {}


def status(record: bool = True) -> Dict[str, Any]:
    _ensure_writer()
    settings = load_settings()
    base = INVERTERS.get(settings.get("inverter"), INVERTERS[DEFAULT_INVERTER])
    link = resolve_ha_link(str(settings.get("inverter") or ""), settings.get("known_entry_ids") or [])
    item = _control_item(base, link)
    live = read_live()
    judgement = assess(live.get("soc_percent"), settings["target_grid_kw"], settings["peak_cap_kw"])
    plan = simulate(
        live.get("grid_kw"),
        live.get("battery_kw"),
        settings["target_grid_kw"],
        settings["peak_cap_kw"],
    )
    # Nur der Hintergrundlauf schreibt. Ein Seitenabruf alle 5 s würde sonst
    # denselben Strom noch einmal nachziehen und die Schwingung verstärken.
    write = _last_write["result"] or _write_result(False, "Aus. Es wird nichts geschrieben.")
    plan["command_sent"] = bool(write.get("command_sent"))
    plan["write_text"] = write.get("write_text") or ""
    plan["raw"] = write.get("raw")
    log = _load_log()
    del record
    return {
        "settings": settings,
        "inverter": {
            "id": item["id"],
            "label": item["label"],
            "detail": item["detail"],
            "register_text": _register_text(item),
            "note": item.get("note") or "",
            "writable": bool(item.get("writable")),
        },
        "inverters": inverter_choices(str(settings.get("inverter") or "")),
        "logger": {
            "ip": settings.get("logger_ip") or settings.get("modbus_host") or "",
            "mac": settings.get("logger_mac") or "",
            "serial": int(settings.get("logger_serial") or 0),
            "tracked_at": settings.get("logger_tracked_at") or "",
            "port": 8899,
            "interval_sec": LOGGER_TRACK_GAP_SEC,
        },
        "tracked_inverters": [
            {
                "id": item.get("id"),
                "name": item.get("name"),
                "mac": item.get("mac"),
                "serial": item.get("serial"),
                "ip": item.get("ip"),
                "control": bool(item.get("control")),
                "role": "erzeugung",
                "tracked_at": item.get("tracked_at") or "",
                "pv_kw": None,
            }
            for item in (settings.get("tracked_inverters") or [])
        ],
        "discovered": _last_discovery,
        "live": live,
        "registers": read_register_state(),
        "sock_soc": sock_soc_status(settings),
        "assessment": judgement,
        "plan": plan,
        "log": log[:LOG_LIMIT],
        "command_sent": bool(write["command_sent"]),
    }
