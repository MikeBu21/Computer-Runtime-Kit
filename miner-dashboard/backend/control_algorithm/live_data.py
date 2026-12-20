# -*- coding: utf-8 -*-
"""Live-Daten aus bestehendem Dashboard."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from control_algorithm.config import BACKEND_DIR


def _parse_float(raw: Any) -> Optional[float]:
    if raw is None or raw == "" or raw == "n/a":
        return None
    try:
        return float(str(raw).replace(",", ".").strip())
    except ValueError:
        return None


def load_live_snapshot(base_dir: Optional[str] = None) -> Dict[str, Any]:
    base = base_dir or str(BACKEND_DIR)
    try:
        from dashboard_battery import load_battery_data, load_battery_soc
        from miner_flow_data import build_flow_response

        bat = load_battery_data()
        flow = build_flow_response(
            base,
            load_battery_soc,
            bat.get("power_kw"),
        )
        flow["battery_soc"] = bat.get("soc") or flow.get("battery_soc")
        flow["battery_power_kw"] = bat.get("power_kw")

        role_sums = flow.get("role_sums") if isinstance(flow.get("role_sums"), dict) else {}
        roles = flow.get("flow_point_roles") if isinstance(flow.get("flow_point_roles"), dict) else {}

        pv_raw = _parse_float(flow.get("pv"))
        hydro_raw = _parse_float(flow.get("hydro") or flow.get("wasserkraft"))
        grid_raw = _parse_float(flow.get("grid"))
        battery_power = bat.get("power_kw")
        soc = _parse_float(flow.get("battery_soc") or bat.get("soc"))
        pv_known = pv_raw
        grid_known = _parse_float(role_sums.get("netz"))
        if grid_known is None:
            grid_known = grid_raw
        try:
            from bms_handoff import snapshot_is_stale

            snap_stale = snapshot_is_stale()
        except Exception:
            snap_stale = True
        ha_usable = (
            not snap_stale
            and soc is not None
            and pv_known is not None
            and grid_known is not None
        )

        # Frische Direktlesung gilt auch dann, wenn die HA-Datei gerade
        # angefasst wurde. Fehlende Werte bleiben None und werden nicht 0.
        direct_numbers = None
        try:
            from bms_handoff import direct_is_fresh, last_direct
            from miner_flow_data import direct_role_numbers

            sample = last_direct()
            if direct_is_fresh(sample):
                direct_numbers = direct_role_numbers(sample)
        except Exception:
            direct_numbers = None

        if direct_numbers is not None:
            try:
                from miner_flow_data import apply_direct_role_alignment, role_sum_if_present

                apply_direct_role_alignment(flow, sample)
                role_sums = flow.get("role_sums") if isinstance(flow.get("role_sums"), dict) else dict(role_sums)
            except Exception:
                role_sum_if_present = None
            soc = direct_numbers.get("soc_percent")
            pv_kw = (
                role_sum_if_present(flow, "erzeugung")
                if role_sum_if_present
                else direct_numbers.get("pv_kw")
            )
            if pv_kw is None:
                pv_kw = direct_numbers.get("pv_kw")
            grid_kw = (
                role_sum_if_present(flow, "netz")
                if role_sum_if_present
                else direct_numbers.get("grid_kw")
            )
            if grid_kw is None:
                grid_kw = direct_numbers.get("grid_kw")
            battery_power = (
                role_sum_if_present(flow, "speicher")
                if role_sum_if_present
                else direct_numbers.get("battery_kw")
            )
            if battery_power is None:
                battery_power = direct_numbers.get("battery_kw")
            house_kw = (
                role_sum_if_present(flow, "verbraucher")
                if role_sum_if_present
                else direct_numbers.get("house_kw")
            )
            if house_kw is None:
                house_kw = direct_numbers.get("house_kw")
            verbrauch = house_kw
            erzeugung_kw = pv_kw
            hydro_kw = hydro_raw
            measurements_usable = (
                soc is not None and pv_kw is not None and grid_kw is not None
            )
            if house_kw is None:
                aktuell = None
            else:
                from miner_flow_data import _format_direct_kw

                aktuell = _format_direct_kw(house_kw)
            snapshot = {
                "measurements_usable": measurements_usable,
                "soc_percent": soc,
                "pv_kw": pv_kw,
                "grid_kw": grid_kw,
                "verbrauch_kw": verbrauch,
                "battery_power_kw": battery_power,
                "house_kw": house_kw,
                "wohnhaus_kw": house_kw,
                "hydro_kw": hydro_kw,
                "erzeugung_kw": erzeugung_kw,
                "role_sums": role_sums,
                "miner_status": _combined_device_status(),
                "aktueller_verbrauch_kw": aktuell,
            }
            return _apply_watchdog(snapshot, ha_usable)

        measurements_usable = ha_usable
        if pv_raw is None:
            pv_raw = 0.0
        if hydro_raw is None:
            hydro_raw = 0.0
        if grid_raw is None:
            grid_raw = 0.0

        erzeugung_kw = _parse_float(role_sums.get("erzeugung"))
        if erzeugung_kw is None:
            erzeugung_kw = pv_raw + hydro_raw

        # Zusatz-Produzenten (Rolle Erzeugung) in pv_kw falten, damit bestehende
        # pv_kw-/pv+hydro-Pfade die Rollensumme sehen, ohne Hydro-Forecast zu brechen.
        hydro_in_erz = hydro_raw if roles.get("wasserkraft", "erzeugung") == "erzeugung" else 0.0
        pv_in_erz = pv_raw if roles.get("pv", "erzeugung") == "erzeugung" else 0.0
        extra_erz = float(erzeugung_kw) - pv_in_erz - hydro_in_erz
        pv_kw = pv_in_erz + max(0.0, extra_erz)
        hydro_kw = hydro_in_erz

        grid_kw = _parse_float(role_sums.get("netz"))
        if grid_kw is None:
            grid_kw = grid_raw

        verbrauch = _parse_float(flow.get("verbrauch_gesamt"))
        if verbrauch is None:
            verbrauch = _parse_float(role_sums.get("verbraucher"))
        # Hauslast = Summe Rolle Verbraucher (früher nur Wohnhaus)
        house_kw = _parse_float(role_sums.get("verbraucher"))
        if house_kw is None:
            house_kw = _parse_float(flow.get("haus") or flow.get("wohnhaus"))
        if verbrauch is None:
            verbrauch = house_kw

        bat_role = _parse_float(role_sums.get("speicher"))
        if bat_role is not None:
            battery_power = bat_role

        if not measurements_usable:
            try:
                from bms_handoff import direct_is_fresh, last_direct

                direct = last_direct()
            except Exception:
                direct = {}
            if direct_is_fresh(direct):
                soc = direct.get("soc_percent")
                pv_known = direct.get("pv_kw")
                grid_known = direct.get("grid_kw")
                if direct.get("battery_kw") is not None:
                    battery_power = direct.get("battery_kw")
                pv_kw = pv_known
                grid_kw = grid_known
                measurements_usable = (
                    soc is not None and pv_known is not None and grid_known is not None
                )
            else:
                pv_kw = pv_known
                grid_kw = grid_known
        snapshot = {
            "measurements_usable": measurements_usable,
            "soc_percent": soc,
            "pv_kw": pv_kw if pv_kw is not None else (0.0 if measurements_usable else None),
            "grid_kw": grid_kw if grid_kw is not None else (0.0 if measurements_usable else None),
            "verbrauch_kw": verbrauch if verbrauch is not None else (0.0 if measurements_usable else None),
            "battery_power_kw": battery_power if battery_power is not None else (0.0 if measurements_usable else None),
            "house_kw": house_kw if house_kw is not None else (0.0 if measurements_usable else None),
            "wohnhaus_kw": house_kw if house_kw is not None else (0.0 if measurements_usable else None),
            "hydro_kw": hydro_kw if hydro_kw is not None else (0.0 if measurements_usable else None),
            "erzeugung_kw": float(erzeugung_kw or 0.0) if measurements_usable else erzeugung_kw,
            "role_sums": role_sums,
            "miner_status": _combined_device_status(),
            "aktueller_verbrauch_kw": flow.get("verbrauch_gesamt")
            if flow.get("verbrauch_gesamt") not in (None, "", "n/a")
            else None,
        }
        return _apply_watchdog(snapshot, ha_usable)
    except Exception as e:
        return _apply_watchdog(
            {
                "error": str(e),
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
    base = base_dir or str(BACKEND_DIR)
    try:
        from energy_stats_24h import get_stats_24h

        stats = get_stats_24h(base)
        gen = stats.get("generation") or stats.get("generation_kwh") or {}
        return float(gen.get("pv", 0) or 0)
    except Exception:
        from control_algorithm.paths import energy_file

        path = energy_file(base, "energy_stats_24h.json")
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                g = data.get("generation_kwh") or {}
                return float(g.get("pv", 0) or 0)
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
