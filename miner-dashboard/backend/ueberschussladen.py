# -*- coding: utf-8 -*-
"""PV-Überschussladen für die Go-e: Einstellungen, Modi, 5-Sekunden-Laufzeit."""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from goe_charger import (
    charger_live_status,
    find_charger,
    load_chargers,
    local_set,
    local_status,
)

BACKEND_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = BACKEND_DIR / "ueberschussladen_settings.json"
RUNTIME_FILE = BACKEND_DIR / "ueberschussladen_runtime.json"
STATE_FILE = BACKEND_DIR / "control_algorithm_state.json"
CONFIG_FILE = BACKEND_DIR / "control_algorithm_config.json"

MODE_BATTERY_FULL = "battery_full_remainder"
MODE_ALGORITHM = "control_algorithm"
VOLT = 230.0
MIN_AMP = 6
MAX_AMP = 32
TICK_SEC = 5

_lock = threading.Lock()
_thread_started = False
_last_ids_at = 0.0
_last_applied_mode = ""


def default_settings() -> Dict[str, Any]:
    return {
        "enabled": False,
        "charger_serial": "",
        "has_car": False,
        "surplus_mode": MODE_BATTERY_FULL,
        "max_charge_kw": 11.0,
        "min_feed_w": 1400,
        "pgt_w": -200,
        "min_amp": 6,
        "psm": 0,
        "manual_start": False,
        "battery_protect": False,
    }


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _as_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


def _as_float(raw: Any, default: float) -> float:
    try:
        return float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        return default


def _as_int(raw: Any, default: int) -> int:
    try:
        return int(round(float(str(raw).replace(",", "."))))
    except (TypeError, ValueError):
        return default


def phase_count(psm: int) -> int:
    return 1 if int(psm) == 1 else 3


def max_kw_for_phases(psm: int) -> float:
    return 7.4 if int(psm) == 1 else 22.0


def kw_to_amp(kw: float, psm: int) -> int:
    phases = phase_count(psm)
    amp = int(round((float(kw) * 1000.0) / (VOLT * phases)))
    return max(MIN_AMP, min(MAX_AMP, amp))


def amp_to_kw(amp: int, psm: int) -> float:
    return round((int(amp) * VOLT * phase_count(psm)) / 1000.0, 2)


def normalize_settings(raw: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    data = default_settings()
    if isinstance(raw, dict):
        data.update(raw)
    mode = str(data.get("surplus_mode") or MODE_BATTERY_FULL)
    if mode not in (MODE_BATTERY_FULL, MODE_ALGORITHM):
        mode = MODE_BATTERY_FULL
    psm = _as_int(data.get("psm"), 0)
    if psm not in (0, 1, 2):
        psm = 0
    max_kw = _as_float(data.get("max_charge_kw"), 11.0)
    max_kw = max(1.4, min(max_kw_for_phases(psm), max_kw))
    min_amp = _as_int(data.get("min_amp"), 6)
    min_amp = max(MIN_AMP, min(MAX_AMP, min_amp))
    serial = str(data.get("charger_serial") or "").strip()
    if serial:
        try:
            from goe_charger import normalize_serial

            serial = normalize_serial(serial)
        except ValueError:
            serial = ""
    return {
        "enabled": _as_bool(data.get("enabled")),
        "charger_serial": serial,
        "has_car": _as_bool(data.get("has_car")),
        "surplus_mode": mode,
        "max_charge_kw": round(max_kw, 2),
        "min_feed_w": max(0, _as_int(data.get("min_feed_w"), 1400)),
        "pgt_w": _as_int(data.get("pgt_w"), -200),
        "min_amp": min_amp,
        "psm": psm,
        "manual_start": _as_bool(data.get("manual_start")),
        "battery_protect": _as_bool(data.get("battery_protect")),
    }


def load_settings() -> Dict[str, Any]:
    return normalize_settings(_read_json(SETTINGS_FILE, {}))


def save_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    current = load_settings()
    merged = dict(current)
    merged.update(payload or {})
    saved = normalize_settings(merged)
    if saved["enabled"] and not saved["charger_serial"]:
        chargers = load_chargers()
        if len(chargers) == 1:
            saved["charger_serial"] = str(chargers[0].get("serial") or "")
        elif not chargers:
            raise ValueError("Zuerst eine Go-e-Ladestation hinzufügen.")
        else:
            raise ValueError("Bitte eine Ladestation auswählen.")
    if saved["charger_serial"] and not find_charger(saved["charger_serial"]):
        raise ValueError("Die gewählte Ladestation ist nicht gespeichert.")
    if not saved["enabled"]:
        saved["manual_start"] = False
    _write_json(SETTINGS_FILE, saved)
    apply_charger_mode(saved)
    return saved


def load_runtime() -> Dict[str, Any]:
    data = _read_json(RUNTIME_FILE, {})
    return data if isinstance(data, dict) else {}


def save_runtime(data: Dict[str, Any]) -> None:
    _write_json(RUNTIME_FILE, data)


def _max_soc() -> float:
    cfg = _read_json(CONFIG_FILE, {})
    try:
        return float((cfg or {}).get("max_soc_percent") or 95.0)
    except (TypeError, ValueError):
        return 95.0


def _live() -> Dict[str, Any]:
    try:
        from control_algorithm.live_data import load_live_snapshot

        snap = load_live_snapshot(str(BACKEND_DIR))
        return snap if isinstance(snap, dict) else {}
    except Exception:
        return {}


def ids_payload(
    grid_kw: Optional[float],
    pv_kw: Optional[float],
    battery_kw: Optional[float],
    hold_for_battery: bool = False,
) -> Dict[str, float]:
    if grid_kw is None or pv_kw is None:
        raise ValueError("Messwerte fehlen")
    p_grid = float(grid_kw) * 1000.0
    if hold_for_battery and p_grid < 0:
        p_grid = 0.0
    p_pv = max(0.0, float(pv_kw) * 1000.0)
    p_akku = 0.0 if battery_kw is None else -float(battery_kw) * 1000.0
    return {"pGrid": round(p_grid, 1), "pPv": round(p_pv, 1), "pAkku": round(p_akku, 1)}


def mode_a_hold(soc: Optional[float], max_soc: float) -> bool:
    if soc is None:
        return True
    return float(soc) + 0.05 < float(max_soc)


def algorithm_setpoint(live: Dict[str, Any], settings: Dict[str, Any]) -> Dict[str, Any]:
    """Soll aus dem bestehenden Steuerungsalgorithmus, ohne die Miner-Logik zu ersetzen."""
    state = _read_json(STATE_FILE, {})
    if not isinstance(state, dict):
        state = {}
    projection = state.get("balance_projection") if isinstance(state.get("balance_projection"), dict) else {}
    grid_kw = live.get("grid_kw")
    soc = live.get("soc_percent")
    export_kw = max(0.0, -float(grid_kw)) if grid_kw is not None else 0.0
    miner_budget = 0.0
    try:
        miner_budget = max(0.0, float(projection.get("miner_budget_kw") or 0.0))
    except (TypeError, ValueError):
        miner_budget = 0.0
    target_soc = 65.0
    try:
        from energie_steuerung import SOC_TARGET_PERCENT

        target_soc = float(SOC_TARGET_PERCENT)
    except Exception:
        target_soc = 65.0
    try:
        if projection.get("target_soc") is not None:
            target_soc = min(target_soc, float(projection.get("target_soc")))
    except (TypeError, ValueError):
        pass
    tomorrow = projection.get("pv_yield_tomorrow_kwh")
    battery_can_absorb = bool(state.get("battery_can_absorb", True))
    spill = bool(state.get("flex_spill_allowed"))
    earlier = False
    reason = "wartet auf zugewiesenen Überschuss"
    if soc is not None and float(soc) + 0.05 >= float(target_soc):
        earlier = True
        reason = "Speicher hat das Planungsziel erreicht"
    if not battery_can_absorb or spill:
        earlier = True
        reason = "Speicher nimmt keinen weiteren Überschuss auf"
    try:
        if tomorrow is not None and float(tomorrow) < 4.0 and export_kw > 0.2:
            earlier = True
            reason = "Morgen wenig Sonne, deshalb früher laden"
    except (TypeError, ValueError):
        pass
    leftover = max(0.0, export_kw)
    if miner_budget > 0 and leftover > 0:
        leftover = max(0.0, leftover)
    allow = earlier and leftover * 1000.0 >= float(settings.get("min_feed_w") or 1400)
    charge_kw = min(float(settings.get("max_charge_kw") or 11.0), leftover) if allow else 0.0
    return {
        "allow": allow,
        "charge_kw": round(charge_kw, 3),
        "reason": reason if allow else reason,
        "export_kw": round(export_kw, 3),
        "miner_budget_kw": round(miner_budget, 3),
        "target_soc": target_soc,
    }


def _selected_charger(settings: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    serial = settings.get("charger_serial") or ""
    if serial:
        return find_charger(serial)
    chargers = load_chargers()
    return chargers[0] if len(chargers) == 1 else None


def apply_charger_mode(settings: Optional[Dict[str, Any]] = None) -> None:
    settings = settings or load_settings()
    charger = _selected_charger(settings)
    if not charger or not charger.get("host"):
        return
    host = str(charger["host"])
    ama = kw_to_amp(float(settings["max_charge_kw"]), int(settings["psm"]))
    try:
        if not settings.get("enabled"):
            local_set(host, {"fup": False, "lmo": 3, "frc": 0, "ama": ama})
            return
        if settings.get("manual_start"):
            local_set(
                host,
                {
                    "lmo": 3,
                    "fup": False,
                    "frc": 2,
                    "ama": ama,
                    "amp": ama,
                    "psm": int(settings["psm"]),
                },
            )
            return
        if settings.get("surplus_mode") == MODE_ALGORITHM:
            local_set(
                host,
                {
                    "lmo": 3,
                    "fup": False,
                    "frc": 1,
                    "ama": ama,
                    "psm": int(settings["psm"]),
                },
            )
            return
        local_set(
            host,
            {
                "lmo": 4,
                "fup": True,
                "acp": True,
                "frm": 2,
                "pgt": int(settings["pgt_w"]),
                "fst": int(settings["min_feed_w"]),
                "ama": ama,
                "psm": int(settings["psm"]),
                "frc": 0,
            },
        )
    except Exception as exc:
        print(f"[Überschussladen] Wallbox-Modus nicht gesetzt: {exc}", flush=True)


def start_manual() -> Dict[str, Any]:
    settings = load_settings()
    if not settings.get("has_car"):
        raise ValueError("Auto-Laden ist nicht aktiviert. Schalte auf der Seite Überschussladen ‚Hast du ein Auto?‘ ein.")
    charger = _selected_charger(settings)
    if not charger:
        raise ValueError("Zuerst eine Go-e-Ladestation hinzufügen.")
    live = charger_live_status(charger)
    if not live.get("plugged"):
        raise ValueError("Das Auto ist nicht angesteckt.")
    settings["manual_start"] = True
    settings["enabled"] = True
    _write_json(SETTINGS_FILE, normalize_settings(settings))
    apply_charger_mode(load_settings())
    return {
        "ok": True,
        "message": f"Laden begonnen. Höchstens {load_settings()['max_charge_kw']:g} kW.",
        "max_charge_kw": load_settings()["max_charge_kw"],
    }


def stop_manual() -> Dict[str, Any]:
    settings = load_settings()
    settings["manual_start"] = False
    _write_json(SETTINGS_FILE, normalize_settings(settings))
    apply_charger_mode(load_settings())
    return {"ok": True, "message": "Manuelles Laden beendet. Es gilt wieder der Überschuss-Modus."}


def public_status() -> Dict[str, Any]:
    settings = load_settings()
    live = _live()
    charger = _selected_charger(settings)
    charger_status = charger_live_status(charger) if charger else {}
    runtime = load_runtime()
    ids_age = None
    if runtime.get("ids_at"):
        try:
            ids_age = max(0.0, time.time() - float(runtime["ids_at"]))
        except (TypeError, ValueError):
            ids_age = None
    algo = None
    if settings.get("surplus_mode") == MODE_ALGORITHM:
        algo = algorithm_setpoint(live, settings)
    return {
        "ok": True,
        "settings": settings,
        "chargers": [
            {"serial": c.get("serial"), "label": c.get("label") or c.get("serial")}
            for c in load_chargers()
        ],
        "live": {
            "pv_kw": live.get("pv_kw"),
            "grid_kw": live.get("grid_kw"),
            "battery_kw": live.get("battery_power_kw"),
            "soc_percent": live.get("soc_percent"),
            "measurements_usable": bool(live.get("measurements_usable")),
        },
        "charger": charger_status,
        "ids_fresh": ids_age is not None and ids_age <= 12,
        "ids_age_sec": None if ids_age is None else round(ids_age, 1),
        "runtime": runtime,
        "algorithm": algo,
        "max_amp": kw_to_amp(float(settings["max_charge_kw"]), int(settings["psm"])),
        "max_soc_percent": _max_soc(),
        "has_pv_community_locked": True,
    }


def runtime_tick() -> Dict[str, Any]:
    global _last_ids_at, _last_applied_mode
    settings = load_settings()
    charger = _selected_charger(settings)
    result = {
        "enabled": bool(settings.get("enabled")),
        "manual_start": bool(settings.get("manual_start")),
        "mode": settings.get("surplus_mode"),
        "ids_sent": False,
        "message": "",
        "ids_at": _last_ids_at or None,
    }
    if not charger or not charger.get("host"):
        result["message"] = "Keine lokale Ladestation"
        save_runtime(result)
        return result
    host = str(charger["host"])
    status = charger_live_status(charger)
    plugged = bool(status.get("plugged"))
    if settings.get("manual_start") and (not plugged or int(status.get("car") or 0) == 4):
        settings["manual_start"] = False
        _write_json(SETTINGS_FILE, normalize_settings(settings))
        apply_charger_mode(load_settings())
        result["manual_start"] = False
        result["message"] = "Manuelles Laden beendet, Auto voll oder abgesteckt"
        save_runtime(result)
        return result
    if not settings.get("enabled"):
        result["message"] = "Überschussladen aus"
        save_runtime(result)
        return result
    ama = kw_to_amp(float(settings["max_charge_kw"]), int(settings["psm"]))
    try:
        local_set(host, {"ama": ama, "psm": int(settings["psm"])})
    except Exception:
        pass
    if settings.get("manual_start"):
        try:
            local_set(host, {"frc": 2, "amp": ama, "lmo": 3, "fup": False})
            result["message"] = "Manuell per Telegram gestartet"
        except Exception as exc:
            result["message"] = str(exc)
        save_runtime(result)
        return result
    if not plugged:
        try:
            local_set(host, {"frc": 1})
        except Exception:
            pass
        result["message"] = "Kein Auto angesteckt"
        save_runtime(result)
        return result
    live = _live()
    if not live.get("measurements_usable"):
        result["message"] = "Messwerte fehlen"
        save_runtime(result)
        return result
    mode = settings.get("surplus_mode")
    if mode == MODE_ALGORITHM:
        setpoint = algorithm_setpoint(live, settings)
        result["algorithm"] = setpoint
        try:
            if setpoint["allow"]:
                amp = kw_to_amp(float(setpoint["charge_kw"]), int(settings["psm"]))
                amp = max(int(settings["min_amp"]), min(ama, amp))
                local_set(host, {"lmo": 3, "fup": False, "frc": 2, "amp": amp, "ama": ama})
                result["message"] = setpoint["reason"]
            else:
                local_set(host, {"frc": 1, "fup": False, "lmo": 3})
                result["message"] = setpoint["reason"]
        except Exception as exc:
            result["message"] = str(exc)
        save_runtime(result)
        return result
    hold = mode_a_hold(live.get("soc_percent"), _max_soc())
    try:
        payload = ids_payload(
            live.get("grid_kw"),
            live.get("pv_kw"),
            live.get("battery_power_kw"),
            hold_for_battery=hold or bool(settings.get("battery_protect")),
        )
        local_set(
            host,
            {
                "ids": payload,
                "lmo": 4,
                "fup": True,
                "ama": ama,
                "pgt": int(settings["pgt_w"]),
                "fst": int(settings["min_feed_w"]),
            },
        )
        _last_ids_at = time.time()
        result["ids_sent"] = True
        result["ids_at"] = _last_ids_at
        result["ids"] = payload
        result["message"] = (
            "Speicher hat Vorrang, Auto wartet"
            if hold
            else "Wallbox erhält Energiedaten"
        )
    except Exception as exc:
        result["message"] = str(exc)
    save_runtime(result)
    return result


def _loop() -> None:
    while True:
        try:
            runtime_tick()
        except Exception as exc:
            print(f"[Überschussladen] {type(exc).__name__}: {exc}", flush=True)
        time.sleep(TICK_SEC)


def start_runtime_thread() -> None:
    global _thread_started
    if _thread_started:
        return
    _thread_started = True
    threading.Thread(target=_loop, daemon=True, name="ueberschussladen").start()
