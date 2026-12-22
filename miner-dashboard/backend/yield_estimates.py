#!/usr/bin/env python3
"""Fertige Tages-Schätzwerte: reine Wetterprognose und Musterschätzung.

Die Bibliothek misst keine Sensoren und bildet keine Summen. Sie liest nur
die bereits fertigen Punktwerte und gibt sie getrennt zurück.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

YIELD_ESTIMATE_KEYS = ("weather_today_kwh", "pattern_kwh")

YIELD_ESTIMATE_LABELS = {
    "weather_today_kwh": "Ertrag heute geschätzt",
    "pattern_kwh": "Musterschätzung",
}


def _optional_kwh(raw: Any) -> Optional[float]:
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    if value < 0:
        return None
    return round(value, 2)


def weather_forecast_today_kwh(state: Optional[Dict[str, Any]]) -> Optional[float]:
    """Reiner Wetterprognose-Wert. Kein Muster, kein Override, kein Risiko."""
    data = state if isinstance(state, dict) else {}
    stored = _optional_kwh(data.get("weather_forecast_today_kwh"))
    if stored is not None:
        return stored
    detail = data.get("pv_forecast_detail")
    if isinstance(detail, dict):
        detail_kwh = _optional_kwh(detail.get("today_adj_kwh"))
        if detail_kwh is not None:
            return detail_kwh
    return _optional_kwh(data.get("morning_pv_forecast_kwh"))


def pattern_estimate_kwh(state: Optional[Dict[str, Any]]) -> Optional[float]:
    """Musterschätzung als eigener Punktwert, ohne Wetterprognose einzumischen."""
    data = state if isinstance(state, dict) else {}
    pattern = data.get("pv_pattern_estimate")
    if not isinstance(pattern, dict):
        return None
    return _optional_kwh(pattern.get("estimated_kwh"))


def weather_today_kwh_or_zero(state: Optional[Dict[str, Any]] = None) -> float:
    """Reine Wetterprognose als Zahl. Fehlt sie, gilt 0 statt eines Mischwerts."""
    value = load_yield_estimates(state).get("weather_today_kwh")
    return 0.0 if value is None else float(value)


def load_yield_estimates(state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Zwei getrennte fertige Schätzwerte für Anzeige und Telegram."""
    if state is None:
        try:
            from control_algorithm.config import load_state

            state = load_state()
        except Exception:
            state = {}
    weather = weather_forecast_today_kwh(state)
    pattern = pattern_estimate_kwh(state)
    return {
        "weather_today_kwh": weather,
        "pattern_kwh": pattern,
        "source_weather": "weather_forecast",
        "source_pattern": "pattern",
    }


def yield_estimates_status() -> Dict[str, Any]:
    """Startprüfung: ohne diese Bibliothek gibt es keine Ersatz-Schätzwerte."""
    try:
        import yield_estimates as lib

        keys = tuple(getattr(lib, "YIELD_ESTIMATE_KEYS", ()) or ())
        if keys != YIELD_ESTIMATE_KEYS:
            return {
                "ok": False,
                "library_ok": False,
                "error": "yield_estimates.py liefert nicht die zwei Schätzwerte.",
            }
        return {"ok": True, "library_ok": True, "keys": list(keys), "error": ""}
    except Exception as exc:
        return {
            "ok": False,
            "library_ok": False,
            "error": f"Schätzbibliothek yield_estimates fehlt oder ist unlesbar: {exc}",
        }
