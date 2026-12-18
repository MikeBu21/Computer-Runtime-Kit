# -*- coding: utf-8 -*-
"""Schreib-Übergabe für den Wechselrichter. Nur der direkte Logger.

Home Assistant liest und schreibt in der Steuerung nicht. Messwerte und
Register kommen aus der direkten Solarman-Lesung. Eine zweite Verbindung
wird nicht geöffnet.

Register-Schreiben ist der direkte Weg, sobald BMS Zukauf halten soll
(Linearzukauf, Planung, real_mode). Home-Assistant- und Legacy-Schreiben
bleiben aus.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

BACKEND_DIR = Path(__file__).resolve().parent
STATE_PATH = BACKEND_DIR / "bms_write_handoff.json"
SHADOW_PATH = Path("/dev/shm/bms_direct_shadow.json")
SNAPSHOT_PATH = Path("/dev/shm/ha_snapshot.json")

SNAPSHOT_MAX_AGE_SEC = 30
DIRECT_MAX_AGE_SEC = 12
READ_WATCHDOG_SEC = 30
AGREE_NEEDED = 20
TOLERANCE = {
    "soc_percent": 1.5,
    "battery_kw": 0.4,
    "grid_kw": 0.4,
    "pv_kw": 0.5,
}

_lock = threading.Lock()
_test_allow_writes = False
_last_direct: Dict[str, Any] = {}
_state: Dict[str, Any] = {
    "manual_cutoff_confirmed": True,
    "ha_register_writes_enabled": False,
    "legacy_register_writes_enabled": False,
    "direct_register_writes_enabled": False,
    "preferred_measurement_source": "direct",
    "agree_streak": 0,
    "michael_removal_go_ahead": False,
    "note": (
        "Messwerte und Register nur direkt. Home Assistant liest und schreibt nicht."
    ),
}


def testing_allow_register_writes(allowed: bool) -> None:
    """Nur für Tests. Der laufende Dienst lässt die Sperre zu."""
    global _test_allow_writes
    _test_allow_writes = bool(allowed)


def _load_disk() -> None:
    global _state
    if not STATE_PATH.is_file():
        _persist()
        return
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if isinstance(raw, dict):
        _state.update(raw)


def _persist() -> None:
    text = json.dumps(_state, indent=2, ensure_ascii=False) + "\n"
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(STATE_PATH)


def state() -> Dict[str, Any]:
    with _lock:
        _load_disk()
        return dict(_state)


def exclusive_write_path_clear() -> bool:
    """Cutoff bestätigt und kein Home-Assistant- oder Legacy-Registerschreiben."""
    with _lock:
        _load_disk()
        return bool(
            _state.get("manual_cutoff_confirmed")
            and not _state.get("ha_register_writes_enabled")
            and not _state.get("legacy_register_writes_enabled")
        )


def bms_wants_register_writes(settings: Optional[Dict[str, Any]]) -> bool:
    """True, wenn BMS Zukauf oder Schreiben halten bzw. anfordern soll."""
    data = settings or {}
    return bool(
        data.get("real_mode")
        or data.get("linear_zukauf")
        or data.get("linear_hold")
        or data.get("planning_hold")
        or data.get("community_hold")
        or data.get("exchange_hold")
    )


def ensure_direct_writes_for_bms(settings: Optional[Dict[str, Any]] = None) -> bool:
    """Direkten BMS-Schreibweg öffnen, sobald BMS Zukauf halten soll.

    Home-Assistant- und Legacy-Schreiben werden dabei ausgeschaltet.
    Liefert True, wenn danach register_writes_allowed gilt.
    """
    if _test_allow_writes:
        return True
    if not bms_wants_register_writes(settings):
        return register_writes_allowed()
    with _lock:
        _load_disk()
        _state["ha_register_writes_enabled"] = False
        _state["legacy_register_writes_enabled"] = False
        _state["preferred_measurement_source"] = "direct"
        if not _state.get("direct_register_writes_enabled"):
            _state["direct_register_writes_enabled"] = True
            _state["note"] = "Direkter BMS-Schreibweg. Home Assistant liest und schreibt nicht."
        _persist()
        return True


def register_writes_allowed() -> bool:
    """True nur für den direkten Schreibweg. Home Assistant schreibt nicht."""
    if _test_allow_writes:
        return True
    with _lock:
        _load_disk()
        return bool(
            _state.get("direct_register_writes_enabled")
            and not _state.get("ha_register_writes_enabled")
            and not _state.get("legacy_register_writes_enabled")
        )


def ha_must_stay_running() -> bool:
    """Die Steuerung stoppt Home Assistant nicht. Sie liest und schreibt ihn nicht."""
    return True


def rollback_steps() -> list:
    """Rückweg, ohne einen Dienst zu löschen und ohne einen zweiten Logger-Client."""
    return [
        "preferred_measurement_source auf direct lassen",
        "direct_register_writes_enabled auf false lassen",
        "Home Assistant nicht als Mess- oder Schreibquelle verwenden",
        "Keine zweite Verbindung zum Logger öffnen",
    ]


def removal_permitted() -> bool:
    """Abbau nur nach ausdrücklichem Ja. Der Auslöser setzt das nicht."""
    with _lock:
        _load_disk()
        return bool(_state.get("michael_removal_go_ahead"))


def _parse_stamp(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def snapshot_age_sec(now: Optional[datetime] = None) -> Optional[float]:
    """Alter von ha_snapshot.json. None, wenn der Snapshot fehlt oder keinen Stempel hat."""
    if not SNAPSHOT_PATH.is_file():
        return None
    try:
        raw = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    stamp = _parse_stamp(raw.get("updated_at") if isinstance(raw, dict) else None)
    if stamp is None:
        return None
    clock = now or datetime.now(timezone.utc)
    return (clock - stamp).total_seconds()


def snapshot_is_stale(now: Optional[datetime] = None) -> bool:
    age = snapshot_age_sec(now)
    return age is None or age > SNAPSHOT_MAX_AGE_SEC


def _direct_from_shadow() -> Dict[str, Any]:
    """Die letzte Lesung der Schreibprozess-Schleife. Andere Prozesse haben sie nicht im Speicher."""
    try:
        raw = json.loads(SHADOW_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    direct = raw.get("direct") if isinstance(raw, dict) else None
    return dict(direct) if isinstance(direct, dict) else {}


def _present_direct(sample: Dict[str, Any]) -> Dict[str, Any]:
    """Nach einer Minute ohne neue Lesung sind alle Messwerte NA."""
    from solarman_sensors import readings_expired

    if not readings_expired(sample.get("sampled_at")):
        return sample
    shown = dict(sample)
    for key in TOLERANCE:
        shown[key] = None
    rows = shown.get("sensors")
    if isinstance(rows, list):
        shown["sensors"] = [
            {**row, "value": "NA"} if isinstance(row, dict) else row for row in rows
        ]
    return shown


def last_direct() -> Dict[str, Any]:
    with _lock:
        if _last_direct:
            sample = dict(_last_direct)
        else:
            sample = None
    if sample is None:
        sample = _direct_from_shadow()
    if not sample:
        return {}
    return _present_direct(sample)


def direct_is_fresh(sample: Optional[Dict[str, Any]] = None) -> bool:
    data = sample if sample is not None else last_direct()
    age = time_age((data or {}).get("sampled_at"))
    return age is not None and age <= DIRECT_MAX_AGE_SEC and data.get("soc_percent") is not None


def read_watchdog_sec() -> float:
    """Grenze, ab der fehlende Werte als Verbindungsverlust gelten. Mindestens 5 s."""
    with _lock:
        _load_disk()
        raw = _state.get("read_watchdog_sec", READ_WATCHDOG_SEC)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = float(READ_WATCHDOG_SEC)
    return max(5.0, value)


def _read_shadow_raw() -> Dict[str, Any]:
    try:
        raw = json.loads(SHADOW_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def assess_read_health(
    *,
    thread_alive: Optional[bool],
    heartbeat_age: Optional[float],
    sample_age: Optional[float],
    limit: float,
) -> Dict[str, Any]:
    """Frische Werte, stehende Verbindung oder toter Lese-Thread bei lebendem Prozess."""
    if thread_alive is False or heartbeat_age is None or heartbeat_age > limit:
        message = (
            "Verbindungsverlust: der Lese-Thread liefert keine Lebenszeichen mehr. "
            "Der Prozess kann dabei noch laufen."
        )
        state = "read_thread_dead"
    elif sample_age is None or sample_age > limit:
        message = (
            f"Verbindungsverlust: seit über {int(limit)} Sekunden keine frischen "
            "Wechselrichterwerte."
        )
        state = "connection_lost"
    else:
        message = ""
        state = "ok"
    lost = state != "ok"
    return {
        "state": state,
        "connection_lost": lost,
        "read_thread_dead": state == "read_thread_dead",
        "message": message,
        "limit_sec": limit,
        "heartbeat_age_sec": None if heartbeat_age is None else round(heartbeat_age, 1),
        "sample_age_sec": None if sample_age is None else round(sample_age, 1),
    }


def watchdog_status() -> Dict[str, Any]:
    raw = _read_shadow_raw()
    sample = last_direct()
    alive = raw.get("read_thread_alive")
    return assess_read_health(
        thread_alive=None if alive is None else bool(alive),
        heartbeat_age=time_age(raw.get("read_heartbeat_at")),
        sample_age=time_age(sample.get("sampled_at")),
        limit=read_watchdog_sec(),
    )


def touch_read_heartbeat() -> None:
    """Lebenszeichen des Lese-Threads. Ein toter Thread schreibt das nicht mehr."""
    with _lock:
        payload = _read_shadow_raw()
        payload["read_heartbeat_at"] = time.time()
        payload["read_thread_alive"] = True
        _write_shadow(payload)


def note_read_thread_dead() -> None:
    """Der überwachende Thread sieht, dass nur der Lese-Thread fehlt."""
    with _lock:
        payload = _read_shadow_raw()
        payload["read_thread_alive"] = False
        _write_shadow(payload)


def source_status() -> Dict[str, Any]:
    """Aktive Messquelle für die Seite. Nur die letzte direkte Lesung."""
    direct = last_direct()
    fresh = direct_is_fresh(direct)
    preferred = "direct"
    if fresh:
        active = "direct"
        label = "Direkter Solarman-Lesezweig"
    else:
        active = "none"
        label = "Keine Werte"
    age = time_age(direct.get("sampled_at"))
    sensors = direct.get("sensors") if isinstance(direct.get("sensors"), list) else []
    shown = {key: direct.get(key) for key in TOLERANCE}
    if sensors and all(isinstance(row, dict) and row.get("value") == "NA" for row in sensors):
        shown = {key: "NA" for key in TOLERANCE}
    return {
        "active": active,
        "label": label,
        "values_arriving": bool(fresh),
        "age_sec": None if age is None else round(age, 1),
        "direct": shown,
        "home_assistant": {key: None for key in TOLERANCE},
        "writes_allowed": register_writes_allowed(),
        "preferred": preferred,
        "sensors": sensors,
        "watchdog": watchdog_status(),
    }


def prefer_direct_measurements() -> bool:
    with _lock:
        _load_disk()
        sample = dict(_last_direct) or _direct_from_shadow()
        return direct_is_fresh(sample)


def time_age(stamp: Any) -> Optional[float]:
    try:
        return time_module_age(float(stamp))
    except (TypeError, ValueError):
        return None


def time_module_age(stamp: float) -> float:
    import time

    return time.time() - stamp


def fallback_to_ha(reason: str = "") -> None:
    """Loggerfehler merken. Die Messquelle bleibt direkt, Home Assistant springt nicht ein."""
    with _lock:
        _load_disk()
        _state["preferred_measurement_source"] = "direct"
        _state["agree_streak"] = 0
        if reason:
            _state["last_fallback"] = reason
        _persist()


def _ha_absent(ha: Dict[str, Any]) -> bool:
    """Home Assistant liefert keine Vergleichswerte. Das ist kein Widerspruch zur Direktlesung."""
    return all(ha.get(key) is None for key in TOLERANCE)


def _close_enough(direct: Dict[str, Any], ha: Dict[str, Any]) -> bool:
    for key, tolerance in TOLERANCE.items():
        left = direct.get(key)
        right = ha.get(key)
        if left is None or right is None:
            return False
        try:
            if abs(float(left) - float(right)) > tolerance:
                return False
        except (TypeError, ValueError):
            return False
    return True


def record_shadow(direct: Optional[Dict[str, Any]], ha: Any = None) -> Dict[str, Any]:
    """Direkte Lesung merken. Ein Home-Assistant-Vergleich findet nicht statt."""
    del ha
    global _last_direct
    with _lock:
        _load_disk()
        _state["preferred_measurement_source"] = "direct"
        if not isinstance(direct, dict):
            _state["agree_streak"] = 0
            _state["last_fallback"] = "Direktwerte fehlen"
            _persist()
            previous = _read_shadow_raw()
            kept = previous.get("direct") if isinstance(previous.get("direct"), dict) else None
            _write_shadow({"ok": False, "detail": _state["last_fallback"], "direct": kept})
            return dict(_state)
        _last_direct = dict(direct)
        _state["agree_streak"] = AGREE_NEEDED
        _state["last_fallback"] = ""
        _persist()
        _write_shadow(
            {
                "ok": True,
                "direct": direct,
                "home_assistant": {},
                "agree_streak": _state["agree_streak"],
                "preferred_measurement_source": "direct",
                "register_writes_allowed": False,
            }
        )
        return dict(_state)


def _write_shadow(payload: Dict[str, Any]) -> None:
    payload = dict(payload)
    previous = _read_shadow_raw()
    for key in ("read_heartbeat_at", "read_thread_alive"):
        if key not in payload and key in previous:
            payload[key] = previous[key]
    payload["at"] = datetime.now(timezone.utc).isoformat()
    payload["ha_left_running"] = True
    try:
        if SHADOW_PATH.parent.is_dir():
            SHADOW_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


_load_disk()
