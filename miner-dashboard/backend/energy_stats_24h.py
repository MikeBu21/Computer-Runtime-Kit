#!/usr/bin/env python3
"""24-Stunden-Energiestatistik: kW-Messwerte → kWh, Reset täglich um 0:00."""
from __future__ import annotations

import json
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from miner_flow_data import build_flow_response


def _flow_battery_power_kw() -> Optional[float]:
    try:
        from miner_flow_data import load_role_snapshot

        snap = load_role_snapshot(str(Path(__file__).resolve().parent))
        if snap.get("ok") and snap.get("speicher_kw") is not None:
            return float(snap["speicher_kw"])
    except Exception:
        pass
    return None

_lock = threading.Lock()
SAMPLE_SECONDS = 6  # gleich Enline/auto_control-Intervall
BATTERY_IDLE_KW = 0.1
# Nur bei neuer Enline-Messung (Datei-mtime) integrieren – kein 5-s-Doppelzählen.
_FLOW_MTIME_FILES = (
    "pv_value.txt",
    "wasserkraft_value.txt",
    "erzeugung_gesamt_value.txt",
    "energy_value.txt",
    "betrieb_value.txt",
    "wohnhaus_value.txt",
    "kelag_value.txt",
    "bezug_value.txt",
    "lieferung_value.txt",
    "enline_values.json",
    "verbrauch_gesamt_value.txt",
    "betrieb_anzeige_value.txt",
)
_MAX_CATCHUP_SECONDS = 900  # max. 15 Min pro Lücke (Neustart), nicht ganzer Tag


def _stats_path(base_dir: str) -> Path:
    try:
        from ram_cache import is_enabled, live_energy_path

        if is_enabled():
            return live_energy_path(base_dir, "energy_stats_24h.json")
    except Exception:
        pass
    return Path(base_dir) / "energy_monitor" / "energy_stats_24h.json"


def _empty_state(today: str) -> Dict[str, Any]:
    return {
        "date": today,
        "last_sample": None,
        "bootstrapped": False,
        "verbrauch_gesamt_kwh": 0.0,
        "generation_kwh": {"pv": 0.0, "hydro": 0.0, "ladung": 0.0, "entladung": 0.0},
        "consumption_kwh": {"betrieb": 0.0, "haus": 0.0, "netz": 0.0, "verkauf": 0.0},
        "chart_kwh": {},
    }


_LEGACY_GEN_MAP = {
    "gen_pv": "pv",
    "gen_hydro": "hydro",
    "gen_ladung": "ladung",
    "gen_entladung": "entladung",
}
_LEGACY_CON_MAP = {
    "con_betrieb": "betrieb",
    "con_haus": "haus",
    "con_netz": "netz",
    "con_verkauf": "verkauf",
}


def _parse_kw(raw: Any) -> Optional[float]:
    from solarman_sensors import finite_number

    number = finite_number(raw)
    if number is None:
        return None
    return max(0.0, number)


def _parse_kw_signed(raw: Any) -> Optional[float]:
    from solarman_sensors import finite_number

    return finite_number(raw)


def _grid_bezug_kw(raw: Any) -> float:
    """Netzbezug (positiver Netz-/Kelag-Wert)."""
    signed = _parse_kw_signed(raw)
    if signed is None:
        return None
    return max(0.0, signed)


def _grid_verkauf_kw(raw: Any) -> float:
    """Einspeisung ins Netz (negativer Netz-Wert als positive kW)."""
    signed = _parse_kw_signed(raw)
    if signed is None:
        return None
    return max(0.0, -signed)


def _generation_defaults() -> Dict[str, float]:
    return {"pv": 0.0, "hydro": 0.0, "ladung": 0.0, "entladung": 0.0}


def _battery_ladung_kw(power_kw: Optional[float]) -> float:
    """API +kW = Laden in die Batterie."""
    if power_kw is None or power_kw <= BATTERY_IDLE_KW:
        return 0.0
    return float(power_kw)


def _battery_entladung_kw(power_kw: Optional[float]) -> float:
    """API -kW = Entladen aus der Batterie."""
    if power_kw is None or power_kw >= -BATTERY_IDLE_KW:
        return 0.0
    return abs(float(power_kw))


def _consumption_defaults() -> Dict[str, float]:
    return {"betrieb": 0.0, "haus": 0.0, "netz": 0.0, "verkauf": 0.0}


def _format_generation(gen: Dict[str, Any]) -> Dict[str, float]:
    g = _generation_defaults()
    for key in g:
        g[key] = round(float(gen.get(key, 0.0)), 2)
    return g


def _format_consumption(con: Dict[str, Any]) -> Dict[str, float]:
    c = _consumption_defaults()
    for key in c:
        c[key] = round(float(con.get(key, 0.0)), 2)
    return c


def _load_state(path: Path) -> Dict[str, Any]:
    today = date.today().isoformat()
    if not path.is_file():
        return _empty_state(today)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return _empty_state(today)
    if state.get("date") != today:
        return _empty_state(today)
    state.setdefault("generation_kwh", _generation_defaults())
    state.setdefault("consumption_kwh", _consumption_defaults())
    state.setdefault("verbrauch_gesamt_kwh", 0.0)
    state.setdefault("chart_kwh", {})
    state.setdefault("bootstrapped", bool(state.get("last_sample")))
    return state


def _save_state(path: Path, state: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _flow_measurement_mtime(base_dir: str) -> float:
    """Neuester Zeitstempel der Enline-/Batterie-Messdateien."""
    em = Path(base_dir) / "energy_monitor"
    latest = 0.0
    try:
        from ram_cache import is_enabled, live_energy_path

        if is_enabled():
            for name in _FLOW_MTIME_FILES:
                path = live_energy_path(base_dir, name)
                if path.is_file():
                    latest = max(latest, path.stat().st_mtime)
    except Exception:
        pass
    for name in _FLOW_MTIME_FILES:
        path = em / name
        if path.is_file():
            latest = max(latest, path.stat().st_mtime)
    try:
        from dashboard_battery import _battery_data_paths

        for path in _battery_data_paths():
            if path.is_file():
                latest = max(latest, path.stat().st_mtime)
    except Exception:
        pass
    return latest


def _delta_hours_for_measurement(state: Dict[str, Any], measurement_mtime: float) -> float:
    """kWh-Intervall = Zeit zwischen zwei echten Enline-Aktualisierungen."""
    last_m = state.get("last_flow_mtime")
    if last_m is None:
        return SAMPLE_SECONDS / 3600.0
    elapsed = max(0.0, measurement_mtime - float(last_m))
    if elapsed <= 0.001:
        return 0.0
    return min(elapsed / 3600.0, _MAX_CATCHUP_SECONDS / 3600.0)


def _integrate_timeseries_kw(samples: list, key: str) -> float:
    if len(samples) < 2:
        return 0.0
    total = 0.0
    for i in range(1, len(samples)):
        dm = float(samples[i].get("m", 0)) - float(samples[i - 1].get("m", 0))
        if dm <= 0:
            continue
        dt_h = dm / 60.0
        if samples[i - 1].get(key) is None or samples[i].get(key) is None:
            continue
        try:
            v0 = float(samples[i - 1].get(key))
            v1 = float(samples[i].get(key))
        except (TypeError, ValueError):
            continue
        total += (v0 + v1) / 2.0 * dt_h
    return round(total, 4)


def _maybe_backfill_from_timeseries(
    state: Dict[str, Any], base_dir: str, flow: Dict[str, Any]
) -> None:
    """Stellt Tages-kWh aus Liniendiagramm-Daten wieder her (nach Reset/Neustart)."""
    if state.get("timeseries_backfill_date") == state.get("date"):
        return
    ts_path = Path(base_dir) / "energy_monitor" / "energy_timeseries_24h.json"
    if not ts_path.is_file():
        return
    try:
        ts = json.loads(ts_path.read_text(encoding="utf-8"))
    except Exception:
        return
    if ts.get("date") != state.get("date"):
        return
    samples = ts.get("samples") or []
    if len(samples) < 3:
        return

    erzeug_kwh = _integrate_timeseries_kw(samples, "erzeugung")
    pv_kw = _parse_kw(flow.get("pv"))
    hydro_kw = _parse_kw(flow.get("hydro"))
    if pv_kw is None and hydro_kw is None:
        pv_frac = 0.88
    else:
        denom = (pv_kw or 0.0) + (hydro_kw or 0.0)
        pv_frac = ((pv_kw or 0.0) / denom) if denom > 0.5 else 0.88

    gen = state["generation_kwh"]
    cur_erzeug = float(gen.get("pv", 0)) + float(gen.get("hydro", 0))
    if erzeug_kwh > cur_erzeug * 1.08:
        gen["pv"] = round(erzeug_kwh * pv_frac, 4)
        gen["hydro"] = round(erzeug_kwh * (1.0 - pv_frac), 4)

    ladung_kwh = 0.0
    entladung_kwh = 0.0
    for i in range(1, len(samples)):
        dm = float(samples[i].get("m", 0)) - float(samples[i - 1].get("m", 0))
        if dm <= 0:
            continue
        dt_h = dm / 60.0
        bkw = samples[i - 1].get("battery_kw")
        if bkw is None:
            continue
        try:
            p = float(bkw)
        except (TypeError, ValueError):
            continue
        ladung_kwh += _battery_ladung_kw(p) * dt_h
        entladung_kwh += _battery_entladung_kw(p) * dt_h
    ladung_kwh = round(ladung_kwh, 4)
    entladung_kwh = round(entladung_kwh, 4)
    if ladung_kwh > float(gen.get("ladung", 0)) * 1.08:
        gen["ladung"] = ladung_kwh
    if entladung_kwh > float(gen.get("entladung", 0)) * 1.08:
        gen["entladung"] = entladung_kwh

    verbrauch_kwh = _integrate_timeseries_kw(samples, "betrieb")
    if verbrauch_kwh > float(state.get("verbrauch_gesamt_kwh", 0)) * 1.08:
        state["verbrauch_gesamt_kwh"] = verbrauch_kwh

    state["timeseries_backfill_date"] = state.get("date")


def _maybe_rollover_previous_day(path: Path, base_dir: str, today: str) -> None:
    if not path.is_file():
        return
    try:
        prev = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return
    prev_date = prev.get("date")
    if not prev_date or prev_date == today:
        return
    from energy_stats_rollover import rollover_daily_totals

    rollover_daily_totals(base_dir, prev)
    try:
        from ram_cache import flush_timeseries_to_sd

        flush_timeseries_to_sd(base_dir)
    except Exception:
        pass


def accumulate_from_flow(base_dir: str) -> Dict[str, Any]:
    """Liest aktuelle kW-Werte und addiert kWh zur Tagesstatistik."""
    path = _stats_path(base_dir)
    now = datetime.now()
    today = date.today().isoformat()

    with _lock:
        _maybe_rollover_previous_day(path, base_dir, today)
        state = _load_state(path)
        if state.get("date") != today:
            state = _empty_state(today)

        measurement_mtime = _flow_measurement_mtime(base_dir)
        hours = _delta_hours_for_measurement(state, measurement_mtime)
        if hours <= 0:
            state["last_sample"] = now.isoformat(timespec="seconds")
            _save_state(path, state)
            return state

        from miner_flow_data import load_role_snapshot

        snap = load_role_snapshot(base_dir)
        if not snap.get("ok"):
            state["last_sample"] = now.isoformat(timespec="seconds")
            state["library_error"] = snap.get("error") or "Rollenbibliothek fehlt."
            _save_state(path, state)
            return state
        flow = snap.get("flow") or {}
        battery_kw = snap.get("speicher_kw")
        flow["battery_power_kw"] = battery_kw
        _maybe_backfill_from_timeseries(state, base_dir, flow)

        if hours > 0:
            from dashboard_config import enabled_pie_slices, load_config as load_dash_config
            from dashboard_sources import integration_kw_for_pie

            gen = state["generation_kwh"]
            con = state["consumption_kwh"]
            chart_kwh: Dict[str, float] = state.setdefault("chart_kwh", {})
            dash_cfg = load_dash_config()

            for sl in enabled_pie_slices(dash_cfg, "generation"):
                kw = integration_kw_for_pie(sl.get("source", ""), flow, battery_kw)
                if kw is None:
                    continue
                sid = sl["id"]
                chart_kwh[sid] = round(float(chart_kwh.get(sid, 0.0)) + kw * hours, 4)
                legacy = _LEGACY_GEN_MAP.get(sid)
                if legacy:
                    gen[legacy] = round(float(gen.get(legacy, 0.0)) + kw * hours, 4)

            for sl in enabled_pie_slices(dash_cfg, "consumption"):
                kw = integration_kw_for_pie(sl.get("source", ""), flow, battery_kw)
                if kw is None:
                    continue
                sid = sl["id"]
                chart_kwh[sid] = round(float(chart_kwh.get(sid, 0.0)) + kw * hours, 4)
                legacy = _LEGACY_CON_MAP.get(sid)
                if legacy:
                    con[legacy] = round(float(con.get(legacy, 0.0)) + kw * hours, 4)

            from miner_flow_data import role_sum_if_present

            erz_kw = role_sum_if_present(flow, "erzeugung")
            if erz_kw is not None:
                gen["pv"] = round(float(gen.get("pv", 0.0)) + max(0.0, float(erz_kw)) * hours, 4)
            if battery_kw is not None:
                gen["ladung"] = round(
                    float(gen.get("ladung", 0.0)) + _battery_ladung_kw(battery_kw) * hours, 4
                )
                gen["entladung"] = round(
                    float(gen.get("entladung", 0.0)) + _battery_entladung_kw(battery_kw) * hours, 4
                )

            verbrauch_kw = role_sum_if_present(flow, "verbraucher")
            if verbrauch_kw is not None:
                verbrauch_kw = max(0.0, float(verbrauch_kw))
            if verbrauch_kw is not None:
                state["verbrauch_gesamt_kwh"] = round(
                    float(state.get("verbrauch_gesamt_kwh", 0.0)) + verbrauch_kw * hours,
                    4,
                )

        state["date"] = today
        state["bootstrapped"] = True
        state["last_flow_mtime"] = measurement_mtime
        state["last_sample"] = now.isoformat(timespec="seconds")
        state.pop("repaired_hydro", None)
        _save_state(path, state)
        try:
            from ram_cache import maybe_flush_timeseries

            maybe_flush_timeseries(base_dir)
        except Exception:
            pass
        return state


def read_stats_24h(base_dir: str) -> Dict[str, Any]:
    """Nur lesen – Akkumulation läuft im Hintergrund-Thread / auto_control."""
    path = _stats_path(base_dir)
    today = date.today().isoformat()
    with _lock:
        state = _load_state(path)
        if state.get("date") != today:
            state = _empty_state(today)
    return state


def _sync_chart_kwh_from_legacy(state: Dict[str, Any], dash_cfg: Dict[str, Any]) -> None:
    """Übernimmt Legacy-kWh in chart_kwh wenn Slice neu zugeordnet wurde."""
    from dashboard_config import enabled_pie_slices

    chart_kwh: Dict[str, float] = state.setdefault("chart_kwh", {})
    gen = state.get("generation_kwh") or {}
    con = state.get("consumption_kwh") or {}
    for sl in enabled_pie_slices(dash_cfg, "generation"):
        sid = sl["id"]
        legacy = _LEGACY_GEN_MAP.get(sid)
        if legacy and float(chart_kwh.get(sid, 0.0)) <= 0 and float(gen.get(legacy, 0.0)) > 0:
            chart_kwh[sid] = float(gen[legacy])
    for sl in enabled_pie_slices(dash_cfg, "consumption"):
        sid = sl["id"]
        legacy = _LEGACY_CON_MAP.get(sid)
        if legacy and float(chart_kwh.get(sid, 0.0)) <= 0 and float(con.get(legacy, 0.0)) > 0:
            chart_kwh[sid] = float(con[legacy])


def _live_slice_kwh_estimate(base_dir: str, source: str) -> float:
    """Schätzt Tages-kWh aus aktuellem kW × vergangene Stunden (Anzeige bis Akkumulation nachzieht)."""
    try:
        from dashboard_sources import integration_kw_for_pie
        from miner_flow_data import build_flow_response

        battery_kw = _flow_battery_power_kw()
        flow = build_flow_response(base_dir, battery_soc_loader=None, battery_power_kw=battery_kw)
        try:
            from miner_flow_data import apply_direct_role_alignment

            apply_direct_role_alignment(flow)
            if flow.get("battery_power_kw") is not None:
                battery_kw = float(flow["battery_power_kw"])
        except Exception:
            pass
        kw = integration_kw_for_pie(source, flow, battery_kw)
        if kw is None or kw <= 0:
            return 0.0
        now = datetime.now()
        hours = (now.hour * 60 + now.minute + now.second / 60.0) / 60.0
        return round(kw * hours, 2)
    except Exception:
        return 0.0


def _integrate_signed_samples(samples: list, key: str, mode: str) -> float:
    total = 0.0
    prev = None
    for sample in samples:
        if not isinstance(sample, dict) or sample.get(key) is None:
            continue
        try:
            minute = float(sample.get("m") or 0)
            raw = float(sample.get(key))
        except (TypeError, ValueError):
            continue
        if mode == "positive":
            value = max(0.0, raw)
        elif mode == "negative":
            value = max(0.0, -raw)
        else:
            value = max(0.0, raw)
        if prev is not None and minute > prev[0]:
            total += (prev[1] + value) / 2.0 * (minute - prev[0]) / 60.0
        prev = (minute, value)
    return round(total, 4)


def _backfill_role_chart_kwh(state: Dict[str, Any], base_dir: str, dash_cfg: Dict[str, Any]) -> None:
    """Neue Rollenscheiben übernehmen die schon gemessene Tagesenergie."""
    try:
        from energy_timeseries_24h import load_timeseries_state
        from dashboard_config import consumer_points, enabled_pie_slices
    except Exception:
        return
    ts = load_timeseries_state(base_dir)
    if ts.get("date") != state.get("date"):
        return
    samples = list(ts.get("samples") or [])
    if len(samples) < 2:
        return
    chart_kwh: Dict[str, float] = state.setdefault("chart_kwh", {})
    consumers = consumer_points(dash_cfg)
    measured = {
        "flow.verbrauch_gesamt": _integrate_signed_samples(samples, "betrieb", "positive"),
        "computed.grid_bezug": _integrate_signed_samples(samples, "netz", "positive"),
        "computed.grid_verkauf": _integrate_signed_samples(samples, "netz", "negative"),
        "computed.battery_ladung": _integrate_signed_samples(samples, "battery_kw", "positive"),
        "computed.battery_entladung": _integrate_signed_samples(samples, "battery_kw", "negative"),
        "field.pv": _integrate_signed_samples(samples, "erzeugung", "positive"),
        "computed.erzeugung": _integrate_signed_samples(samples, "erzeugung", "positive"),
    }
    if len(consumers) == 1:
        measured[consumers[0]["source"]] = measured["flow.verbrauch_gesamt"]
    for chart in ("generation", "consumption"):
        for sl in enabled_pie_slices(dash_cfg, chart):
            source = str(sl.get("source") or "")
            value = measured.get(source)
            if value is None or value <= 0:
                continue
            sid = sl["id"]
            stored = float(chart_kwh.get(sid, 0.0))
            if value > stored:
                chart_kwh[sid] = value
    role_total = measured.get("flow.verbrauch_gesamt") or 0.0
    if role_total > float(state.get("verbrauch_gesamt_kwh", 0.0)):
        state["verbrauch_gesamt_kwh"] = role_total


def _integrate_role_split(samples: list, key: str) -> Dict[str, float]:
    """Integriert eine Rollensumme getrennt nach Plus- und Minusbereich."""
    pos = 0.0
    neg = 0.0
    prev = None
    for sample in samples:
        if not isinstance(sample, dict) or sample.get(key) is None:
            prev = None
            continue
        try:
            minute = float(sample.get("m") or 0)
            raw = float(sample.get(key))
        except (TypeError, ValueError):
            prev = None
            continue
        if prev is not None and minute > prev[0]:
            dt_h = (minute - prev[0]) / 60.0
            avg = (prev[1] + raw) / 2.0
            if avg >= 0:
                pos += avg * dt_h
            else:
                neg += abs(avg) * dt_h
        prev = (minute, raw)
    return {"plus": round(pos, 4), "minus": round(neg, 4)}


def _pie_from_items(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    labels = [str(it.get("label") or "") for it in items]
    values = [round(float(it.get("value") or 0.0), 2) for it in items]
    colors = [str(it.get("color") or "#888888") for it in items]
    return {
        "labels": labels,
        "values": values,
        "colors": colors,
        "items": items,
        "total": round(sum(values), 2),
    }


def _samples_for_day(base_dir: str, day: Optional[str] = None) -> List[Dict[str, Any]]:
    from energy_timeseries_24h import _load_archived_day, load_timeseries_state

    today = date.today().isoformat()
    wanted = str(day or today)
    if wanted == today:
        ts = load_timeseries_state(base_dir)
        if str(ts.get("date") or "") == today:
            return list(ts.get("samples") or [])
    archived = _load_archived_day(base_dir, wanted) or {}
    return list(archived.get("samples") or [])


def role_pies_from_timeseries(
    base_dir: str,
    dash_cfg: Optional[Dict[str, Any]] = None,
    day: Optional[str] = None,
) -> Dict[str, Any]:
    """Vier Kreisdiagramme nur aus der Rollenzeitreihe."""
    samples = _samples_for_day(base_dir, day)
    erz = _integrate_role_split(samples, "erzeugung")
    netz = _integrate_role_split(samples, "netz")
    bat = _integrate_role_split(samples, "battery_kw")
    verb = _integrate_role_split(samples, "betrieb")
    missing = 0
    present = set()
    last_m = 0
    for sample in samples:
        if not isinstance(sample, dict) or sample.get("betrieb") is None:
            continue
        try:
            minute = int(float(sample.get("m")))
        except (TypeError, ValueError):
            continue
        present.add(minute)
        last_m = max(last_m, minute)
    if present:
        missing = sum(1 for minute in range(0, last_m + 1) if minute not in present)
    consumer_items = []
    try:
        from dashboard_config import consumer_points

        points = consumer_points(dash_cfg or {})
    except Exception:
        points = []
    if len(points) == 1:
        consumer_items.append({
            "id": "role_verbraucher",
            "label": points[0].get("label") or "Verbraucher",
            "value": verb["plus"],
            "color": "#ffea00",
        })
    elif points:
        # Mehrere Verbraucher: die Tagessumme bleibt die Rollensumme betrieb.
        consumer_items.append({
            "id": "role_verbraucher",
            "label": "Verbraucher",
            "value": verb["plus"],
            "color": "#ffea00",
        })
    else:
        consumer_items.append({
            "id": "role_verbraucher",
            "label": "Verbraucher",
            "value": verb["plus"],
            "color": "#ffea00",
        })
    return {
        "pie_produktion": _pie_from_items([{
            "id": "role_produktion",
            "label": "Produktion",
            "value": erz["plus"],
            "color": "#ffc107",
        }]),
        "pie_netz": _pie_from_items([
            {"id": "role_netz_bezug", "label": "Bezug", "value": netz["plus"], "color": "#8b9cb3"},
            {"id": "role_netz_einsp", "label": "Einspeisung", "value": netz["minus"], "color": "#26c6da"},
        ]),
        "pie_batterie": _pie_from_items([
            {"id": "role_bat_ladung", "label": "Ladung", "value": bat["plus"], "color": "#66bb6a"},
            {"id": "role_bat_entladung", "label": "Entladung", "value": bat["minus"], "color": "#ff7043"},
        ]),
        "pie_verbraucher": _pie_from_items(consumer_items),
        "series_incomplete": missing > 2,
        "missing_minutes": missing,
        "totals": {
            "produktion_kwh": erz["plus"],
            "netz_bezug_kwh": netz["plus"],
            "netz_einspeisung_kwh": netz["minus"],
            "batterie_ladung_kwh": bat["plus"],
            "batterie_entladung_kwh": bat["minus"],
            "verbraucher_kwh": verb["plus"],
        },
    }


def get_stats_24h(base_dir: str) -> Dict[str, Any]:
    from dashboard_config import enabled_pie_slices, load_config as load_dash_config
    from dashboard_sources import build_pie_response
    from energy_stats_totals import format_totals

    state = read_stats_24h(base_dir)
    gen = _format_generation(state["generation_kwh"])
    dash_cfg = load_dash_config()
    _sync_chart_kwh_from_legacy(state, dash_cfg)
    _backfill_role_chart_kwh(state, base_dir, dash_cfg)
    chart_kwh = dict(state.get("chart_kwh") or {})
    # Keine Schätzung aus aktuellem kW × Stunden. Fehlende Scheiben bleiben 0.
    pie_gen = build_pie_response(chart_kwh, dash_cfg.get("pie_generation") or [])
    pie_con = build_pie_response(chart_kwh, dash_cfg.get("pie_consumption") or [])
    role_pies = role_pies_from_timeseries(base_dir, dash_cfg)
    pie_prod = role_pies["pie_produktion"]
    pie_netz = role_pies["pie_netz"]
    pie_bat = role_pies["pie_batterie"]
    pie_verb = role_pies["pie_verbraucher"]
    totals = format_totals(gen, float(role_pies["totals"]["verbraucher_kwh"] or 0))
    totals.update(role_pies["totals"])
    totals["erzeugung_gesamt_kwh"] = role_pies["totals"]["produktion_kwh"]
    totals["verbrauch_gesamt_kwh"] = role_pies["totals"]["verbraucher_kwh"]
    totals["netz_kwh"] = round(
        float(role_pies["totals"]["netz_bezug_kwh"] or 0)
        + float(role_pies["totals"]["netz_einspeisung_kwh"] or 0),
        2,
    )
    totals["batterie_kwh"] = round(
        float(role_pies["totals"]["batterie_ladung_kwh"] or 0)
        + float(role_pies["totals"]["batterie_entladung_kwh"] or 0),
        2,
    )
    return {
        "date": state.get("date"),
        "unit": "kWh",
        "generation": gen,
        "consumption": _format_consumption(state["consumption_kwh"]),
        "pie_generation": pie_gen,
        "pie_consumption": pie_con,
        "pie_produktion": pie_prod,
        "pie_netz": pie_netz,
        "pie_batterie": pie_bat,
        "pie_verbraucher": pie_verb,
        "series_incomplete": role_pies.get("series_incomplete"),
        "missing_minutes": role_pies.get("missing_minutes"),
        "totals": totals,
    }
