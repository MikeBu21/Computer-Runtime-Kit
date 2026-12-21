# -*- coding: utf-8 -*-
"""Live-Daten aus bestehendem Dashboard."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from control_algorithm.config import BACKEND_DIR


def load_live_snapshot(base_dir: Optional[str] = None) -> Dict[str, Any]:
    base = base_dir or str(BACKEND_DIR)
    try:
        from miner_flow_data import _format_direct_kw, load_role_snapshot

        snap = load_role_snapshot(base)
        if not snap.get("ok"):
            return _apply_watchdog(
                {
                    "error": snap.get("error") or "Rollenbibliothek fehlt.",
                    "library_ok": False,
                    "soc_percent": None,
                    "pv_kw": None,
                    "grid_kw": None,
                    "verbrauch_kw": None,
                    "house_kw": None,
                    "battery_power_kw": None,
                    "measurements_usable": False,
                    "miner_status": _combined_device_status(),
                    "role_sums": {},
                },
                False,
            )
        pv_kw = snap.get("erzeugung_kw")
        grid_kw = snap.get("netz_kw")
        battery_power = snap.get("speicher_kw")
        house_kw = snap.get("verbraucher_kw")
        soc = snap.get("soc_percent")
        measurements_usable = soc is not None and pv_kw is not None and grid_kw is not None
        aktuell = None if house_kw is None else _format_direct_kw(house_kw)
        snapshot = {
            "measurements_usable": measurements_usable,
            "library_ok": True,
            "soc_percent": soc,
            "pv_kw": pv_kw,
            "grid_kw": grid_kw,
            "verbrauch_kw": house_kw,
            "battery_power_kw": battery_power,
            "house_kw": house_kw,
            "wohnhaus_kw": house_kw,
            "hydro_kw": None,
            "erzeugung_kw": pv_kw,
            "role_sums": snap.get("role_sums") or {},
            "miner_status": _combined_device_status(),
            "aktueller_verbrauch_kw": aktuell,
        }
        return _apply_watchdog(snapshot, False)
    except Exception as e:
        return _apply_watchdog(
            {
                "error": str(e),
                "library_ok": False,
                "soc_percent": None,
                "pv_kw": None,
                "grid_kw": None,
                "measurements_usable": False,
                "miner_status": {},
            },
            False,
        )


def _apply_watchdog(payload: Dict[str, Any], ha_usable: bool) -> Dict[str, Any]:
    """Fehlt der Lese-Thread oder sind die Direktwerte zu alt, ist das ein Verbindungsverlust."""
    try:
        from bms_handoff import watchdog_status

        status = watchdog_status()
    except Exception:
        status = {
            "state": "read_thread_dead",
            "connection_lost": True,
            "message": "Verbindungsverlust: der Lesezweig ist nicht erreichbar.",
        }
    payload["watchdog"] = status.get("state")
    payload["connection_lost"] = bool(status.get("connection_lost"))
    payload["watchdog_message"] = str(status.get("message") or "")
    payload["safe_state"] = bool(payload["connection_lost"] and not ha_usable)
    if payload["safe_state"]:
        payload["measurements_usable"] = False
    return payload


def _combined_device_status() -> Dict[str, str]:
    """Miner-SSH-Status + HA-Steckdosen/Schalter (entity_id als Schlüssel)."""
    from dashboard_miner_status import load_miner_status_map

    status = dict(load_miner_status_map())
    try:
        from device_registry import get_ha_device_status_map

        status.update(get_ha_device_status_map())
    except Exception:
        pass
    return status


def get_actual_pv_kwh_today(base_dir: Optional[str] = None) -> float:
    """Gemessene Tageserzeugung aus der Rolle Erzeugung, nicht aus der PV-Kachel."""
    base = base_dir or str(BACKEND_DIR)
    try:
        from energy_timeseries_24h import load_timeseries_state

        ts = load_timeseries_state(base)
        samples = list(ts.get("samples") or [])
        total = 0.0
        used = 0
        for i in range(1, len(samples)):
            s0, s1 = samples[i - 1], samples[i]
            if s0.get("erzeugung") is None or s1.get("erzeugung") is None:
                continue
            m0 = float(s0.get("m") or 0)
            m1 = float(s1.get("m") or 0)
            if m1 <= m0:
                continue
            avg = (float(s0["erzeugung"]) + float(s1["erzeugung"])) / 2.0
            total += max(0.0, avg) * ((m1 - m0) / 60.0)
            used += 1
        if used:
            return round(total, 4)
    except Exception:
        pass
    try:
        from energy_stats_24h import get_stats_24h

        stats = get_stats_24h(base)
        totals = stats.get("totals") or {}
        if totals.get("erzeugung_gesamt_kwh") is not None:
            return float(totals.get("erzeugung_gesamt_kwh") or 0)
        gen = stats.get("generation") or stats.get("generation_kwh") or {}
        return float(gen.get("pv", 0) or 0) + float(gen.get("hydro", 0) or 0)
    except Exception:
        from control_algorithm.paths import energy_file

        path = energy_file(base, "energy_stats_24h.json")
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                g = data.get("generation_kwh") or {}
                return float(g.get("pv", 0) or 0) + float(g.get("hydro", 0) or 0)
            except Exception:
                pass
    return 0.0


def load_miner_credentials(ip: str, miners: List[Dict[str, Any]]) -> Dict[str, str]:
    for m in miners:
        if m.get("ip") == ip:
            return {
                "username": m.get("username", "root"),
                "password": m.get("password", ""),
            }
    return {"username": "root", "password": ""}
