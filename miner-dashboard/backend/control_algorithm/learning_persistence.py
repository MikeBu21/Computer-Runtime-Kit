# -*- coding: utf-8 -*-
"""
Dauerhafte Lerndaten – überleben Config-Änderungen und State-Wipes.

Gespeichert getrennt von control_algorithm_state.json, damit Fingerprint-Resets
oder teilweise State-Verluste die trainierten Parameter/History nicht löschen.
"""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, Optional

from control_algorithm.config import BACKEND_DIR

LEARNING_STORE_PATH = BACKEND_DIR / "control_algorithm_learning_store.json"

# Keys im State, die zum Trainingsgut gehören und nie stillschweigend gelöscht werden.
LEARNING_STATE_KEYS = (
    "steering_learning",
    "forecast_pace_learning",
    "yield_history",
    "soc_history",
    "performance_ratio",
    "yield_factor",
    "slot_factors",
    "hour_slot_factors",
    "accuracy_score",
    "days_since_reset",
    "learning_reset_at",
    "learning_plant_fingerprint",
    "base_load_scale",
    "battery_efficiency",
    "soc_accuracy_score",
    "soc_days_since_reset",
)


def _as_float(raw: Any, default: float = 1.0) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def is_default_performance_ratio(raw: Any) -> bool:
    return abs(_as_float(raw, 1.0) - 1.0) < 0.0005


def is_default_hour_factors(raw: Any) -> bool:
    if not isinstance(raw, dict) or not raw:
        return True
    for value in raw.values():
        if abs(_as_float(value, 1.0) - 1.0) >= 0.0005:
            return False
    return True


def last_learned_from_history(history: Any) -> Dict[str, Any]:
    """Letzter brauchbarer Abend mit gelernten Werten, nicht Ausreißer."""
    if not isinstance(history, list):
        return {}
    for entry in reversed(history):
        if not isinstance(entry, dict):
            continue
        if entry.get("excluded") or entry.get("skipped_low_values"):
            continue
        if entry.get("skipped_inconsistent_actual") or entry.get("calibration_reverted"):
            continue
        pr = entry.get("performance_ratio")
        hours = entry.get("hour_slot_factors")
        if pr is None and not hours:
            continue
        out: Dict[str, Any] = {}
        if pr is not None and not is_default_performance_ratio(pr):
            out["performance_ratio"] = _as_float(pr)
            out["yield_factor"] = _as_float(pr)
        if isinstance(hours, dict) and not is_default_hour_factors(hours):
            out["hour_slot_factors"] = deepcopy(hours)
        if out:
            return out
    return {}


def restore_persisted_learning(state: Dict[str, Any], store: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Holt gelernte PR/Stundenfaktoren zurück, wenn der State auf 1,0 gefallen ist."""
    data = store if isinstance(store, dict) else {}
    history = state.get("yield_history") or data.get("yield_history") or []
    learned = last_learned_from_history(history)
    stored_pr = data.get("performance_ratio")
    stored_hours = data.get("hour_slot_factors")
    if stored_pr is not None and not is_default_performance_ratio(stored_pr):
        learned["performance_ratio"] = _as_float(stored_pr)
        learned["yield_factor"] = _as_float(data.get("yield_factor", stored_pr))
    if isinstance(stored_hours, dict) and not is_default_hour_factors(stored_hours):
        learned["hour_slot_factors"] = deepcopy(stored_hours)
    # Bewusster Reset: 1,0 bleibt stehen, alte Historie darf das nicht rückgängig machen.
    if state.get("learning_reset_at") and int(state.get("days_since_reset") or 0) < 14:
        return state
    if is_default_performance_ratio(state.get("performance_ratio")) and "performance_ratio" in learned:
        state["performance_ratio"] = learned["performance_ratio"]
        state["yield_factor"] = learned.get("yield_factor", learned["performance_ratio"])
    if is_default_hour_factors(state.get("hour_slot_factors")) and "hour_slot_factors" in learned:
        state["hour_slot_factors"] = deepcopy(learned["hour_slot_factors"])
    return state


def extract_learning_payload(state: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in LEARNING_STATE_KEYS:
        if key in state and state[key] is not None:
            out[key] = deepcopy(state[key])
    return out


def load_learning_store(path: Optional[Path] = None) -> Dict[str, Any]:
    p = path or LEARNING_STORE_PATH
    if not p.is_file():
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_learning_store(state: Dict[str, Any], path: Optional[Path] = None) -> None:
    """Schreibt aktuelles Trainingsgut atomar in die Sidecar-Datei."""
    p = path or LEARNING_STORE_PATH
    payload = extract_learning_payload(state)
    if not payload:
        return
    # Bestehenden Store mergen: nie kürzere History über längere schreiben
    existing = load_learning_store(p)
    merged = dict(existing)
    for key, val in payload.items():
        old = existing.get(key)
        if old is None:
            merged[key] = deepcopy(val)
            continue
        # Listen: längere behalten, sonst neu
        if isinstance(val, list) and isinstance(old, list):
            merged[key] = deepcopy(val if len(val) >= len(old) else old)
            continue
        # Dict mit history (steering / pace): History und Params zusammenführen
        if isinstance(val, dict) and isinstance(old, dict):
            combined = deepcopy(old)
            combined.update(deepcopy(val))
            old_hist = old.get("history") if isinstance(old.get("history"), list) else []
            new_hist = val.get("history") if isinstance(val.get("history"), list) else []
            if len(old_hist) > len(new_hist):
                combined["history"] = deepcopy(old_hist)
            elif new_hist:
                combined["history"] = deepcopy(new_hist)
            # Params: State gewinnt (aktuelles Training), fehlende Keys aus Store
            old_p = old.get("params") if isinstance(old.get("params"), dict) else {}
            new_p = val.get("params") if isinstance(val.get("params"), dict) else {}
            if old_p or new_p:
                params = dict(old_p)
                params.update(new_p)
                combined["params"] = params
            merged[key] = combined
            continue
        # Gelernte PR/Stundenfaktoren nie durch Standard 1,0 überschreiben,
        # außer nach bewusstem Reset.
        conscious_reset = bool(state.get("learning_reset_at"))
        if (
            not conscious_reset
            and key in ("performance_ratio", "yield_factor")
            and is_default_performance_ratio(val)
        ):
            if old is not None and not is_default_performance_ratio(old):
                merged[key] = deepcopy(old)
                continue
        if not conscious_reset and key == "hour_slot_factors" and is_default_hour_factors(val):
            if isinstance(old, dict) and not is_default_hour_factors(old):
                merged[key] = deepcopy(old)
                continue
        merged[key] = deepcopy(val)
    tmp = p.with_suffix(p.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
        tmp.replace(p)
    except Exception:
        try:
            if tmp.is_file():
                tmp.unlink()
        except Exception:
            pass


def merge_learning_into_state(state: Dict[str, Any], path: Optional[Path] = None) -> Dict[str, Any]:
    """
    Lädt Sidecar und füllt fehlende/geleerte Lerndaten im State nach.
    State-Werte mit mehr History gewinnen; leere State-History wird aus Store geheilt.
    """
    store = load_learning_store(path)
    if not store:
        return state
    for key in LEARNING_STATE_KEYS:
        stored = store.get(key)
        if stored is None:
            continue
        current = state.get(key)
        if current is None:
            state[key] = deepcopy(stored)
            continue
        if isinstance(stored, list) and isinstance(current, list):
            if len(current) == 0 and len(stored) > 0:
                state[key] = deepcopy(stored)
            elif len(stored) > len(current):
                # Store hat mehr Tage – anhängen/ersetzen mit längerer Historie
                state[key] = deepcopy(stored)
            continue
        if isinstance(stored, dict) and isinstance(current, dict):
            store_hist = stored.get("history") if isinstance(stored.get("history"), list) else []
            cur_hist = current.get("history") if isinstance(current.get("history"), list) else []
            if len(cur_hist) == 0 and len(store_hist) > 0:
                restored = deepcopy(current)
                restored["history"] = deepcopy(store_hist)
                # Params: State behalten wenn vorhanden, sonst Store
                if not restored.get("params") and stored.get("params"):
                    restored["params"] = deepcopy(stored["params"])
                elif isinstance(restored.get("params"), dict) and isinstance(
                    stored.get("params"), dict
                ):
                    # Fehlende Param-Keys aus Store nachziehen, State überschreibt
                    merged_p = dict(stored["params"])
                    merged_p.update(restored["params"])
                    restored["params"] = merged_p
                if restored.get("last_run") is None and stored.get("last_run"):
                    restored["last_run"] = stored.get("last_run")
                if not restored.get("last_adjustments") and stored.get("last_adjustments"):
                    restored["last_adjustments"] = deepcopy(stored["last_adjustments"])
                state[key] = restored
            elif len(store_hist) > len(cur_hist):
                restored = deepcopy(current)
                restored["history"] = deepcopy(store_hist)
                state[key] = restored
            continue
        # Skalare: wenn State Default-Reset-verdächtig (z. B. days_since_reset 0 und Store >0)
        if key in ("days_since_reset", "soc_days_since_reset", "accuracy_score", "soc_accuracy_score"):
            try:
                if float(current or 0) == 0 and float(stored or 0) > 0:
                    state[key] = deepcopy(stored)
            except (TypeError, ValueError):
                pass
            continue
        if key in ("performance_ratio", "yield_factor"):
            if is_default_performance_ratio(current) and not is_default_performance_ratio(stored):
                state[key] = deepcopy(stored)
            continue
        if key in ("hour_slot_factors", "slot_factors"):
            if is_default_hour_factors(current) and isinstance(stored, dict) and not is_default_hour_factors(stored):
                state[key] = deepcopy(stored)
    return restore_persisted_learning(state, store)
