# -*- coding: utf-8 -*-
"""Automatischer Anlagen-Neustart des Raspberry Pi.

Einstellung und Fälligkeit. Der eigentliche Neustart läuft über denselben
Hilfsbefehl wie der manuelle Knopf auf der Neustart-Seite.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

BACKEND_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = BACKEND_DIR / "pi_auto_reboot.json"
DEFAULT_INTERVAL_DAYS = 30
MIN_INTERVAL_DAYS = 1
MAX_INTERVAL_DAYS = 365
# Nach einem ausgelösten Neustart nicht sofort erneut anstoßen.
COOLDOWN_SEC = 6 * 3600

_lock = threading.Lock()
_last_fire_monotonic = 0.0


def _now() -> datetime:
    return datetime.now().astimezone()


def _parse_stamp(raw: Any) -> Optional[datetime]:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=_now().tzinfo)
    return value


def _clamp_days(raw: Any) -> int:
    try:
        days = int(round(float(str(raw).replace(",", ".").strip())))
    except (TypeError, ValueError):
        days = DEFAULT_INTERVAL_DAYS
    return max(MIN_INTERVAL_DAYS, min(MAX_INTERVAL_DAYS, days))


def default_settings() -> Dict[str, Any]:
    return {
        "enabled": False,
        "interval_days": DEFAULT_INTERVAL_DAYS,
        "last_reboot_at": None,
        "armed_at": None,
        "updated_at": None,
    }


def load_settings(path: Optional[Path] = None) -> Dict[str, Any]:
    target = path or SETTINGS_FILE
    data = default_settings()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return data
    if not isinstance(raw, dict):
        return data
    data["enabled"] = bool(raw.get("enabled"))
    data["interval_days"] = _clamp_days(raw.get("interval_days"))
    for key in ("last_reboot_at", "armed_at", "updated_at"):
        stamp = _parse_stamp(raw.get(key))
        data[key] = stamp.isoformat(timespec="seconds") if stamp else None
    return data


def save_settings(updates: Optional[Dict[str, Any]] = None, path: Optional[Path] = None) -> Dict[str, Any]:
    target = path or SETTINGS_FILE
    with _lock:
        data = load_settings(target)
        changes = updates or {}
        if "enabled" in changes:
            wanted = bool(changes["enabled"])
            if wanted and not data["enabled"]:
                data["armed_at"] = _now().isoformat(timespec="seconds")
            data["enabled"] = wanted
            if not wanted:
                data["armed_at"] = None
        if "interval_days" in changes:
            data["interval_days"] = _clamp_days(changes["interval_days"])
        if "last_reboot_at" in changes:
            stamp = _parse_stamp(changes.get("last_reboot_at"))
            data["last_reboot_at"] = stamp.isoformat(timespec="seconds") if stamp else None
        data["updated_at"] = _now().isoformat(timespec="seconds")
        target.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return dict(data)


def next_due_at(settings: Optional[Dict[str, Any]] = None) -> Optional[datetime]:
    data = settings or load_settings()
    if not data.get("enabled"):
        return None
    days = _clamp_days(data.get("interval_days"))
    anchor = _parse_stamp(data.get("last_reboot_at")) or _parse_stamp(data.get("armed_at"))
    if anchor is None:
        return _now() + timedelta(days=days)
    return anchor + timedelta(days=days)


def status(path: Optional[Path] = None) -> Dict[str, Any]:
    data = load_settings(path)
    due = next_due_at(data)
    return {
        **data,
        "next_due_at": due.isoformat(timespec="seconds") if due else None,
        "interval_label": (
            "einmal pro Monat"
            if int(data.get("interval_days") or 0) == DEFAULT_INTERVAL_DAYS
            else f"alle {int(data['interval_days'])} Tage"
        ),
    }


def is_due(settings: Optional[Dict[str, Any]] = None, now: Optional[datetime] = None) -> bool:
    data = settings or load_settings()
    if not data.get("enabled"):
        return False
    due = next_due_at(data)
    if due is None:
        return False
    moment = now or _now()
    return moment >= due


def mark_rebooted(path: Optional[Path] = None, when: Optional[datetime] = None) -> Dict[str, Any]:
    stamp = (when or _now()).isoformat(timespec="seconds")
    return save_settings({"last_reboot_at": stamp}, path=path)


def maybe_fire_reboot(schedule_reboot) -> Optional[Dict[str, Any]]:
    """Wenn fällig: Neustart anstoßen. schedule_reboot() liefert None bei Erfolg.

    Rückgabe None = nichts getan. Sonst Status nach dem Versuch.
    """
    import time

    global _last_fire_monotonic
    with _lock:
        data = load_settings()
        if not is_due(data):
            return None
        now_mono = time.monotonic()
        if now_mono - float(_last_fire_monotonic) < COOLDOWN_SEC:
            return None
        _last_fire_monotonic = now_mono
    error = schedule_reboot()
    if error:
        return {"ok": False, "message": str(error), **status()}
    mark_rebooted()
    return {"ok": True, "message": "Auto-Neustart ausgelöst.", **status()}
