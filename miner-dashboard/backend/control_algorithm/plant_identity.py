# -*- coding: utf-8 -*-
"""Schätzt Standort, Speicher und PV. Schreibt nur in den State, nie in die Config."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from control_algorithm.config import BACKEND_DIR

LOCATION_MATCH_DEG = 0.05
STORAGE_AGREE_FRAC = 0.08
STORAGE_MIN_SWING = 30.0
STORAGE_MIN_SWINGS = 2
PV_STABLE_FRAC = 0.10
PV_MIN_INTERVALS = 3
PV_SURE_CONFIDENCE = 0.75
SUGGEST_MIN_SOC = 20.0
SUGGEST_MIN_SOC_FLOOR = 10.0
SUGGEST_MAX_SOC = 95.0
SUGGEST_MAX_SOC_CAP = 98.0
CHARGE_C_RATE = 0.5
SUGGEST_DECLINATION = 35.0

HA_ZONE_PATH = Path("/home/piminer/homeassistant/config/.storage/core.config")
CAPACITY_ENTITY_IDS = (
    "Beispiel_capacity",
    "number.192_168_1_176_battery_capacity",
)

_LAYOUTS = {
    "east_west": {"label": "Ost/West", "layout": "east_west", "azimuth": None, "peak": 0.55},
    "south": {"label": "Süd", "layout": "single", "azimuth": 180, "peak": 0.80},
    "east": {"label": "Ost", "layout": "single", "azimuth": 90, "peak": 0.70},
    "west": {"label": "West", "layout": "single", "azimuth": 270, "peak": 0.70},
    "south_east": {"label": "Südost", "layout": "single", "azimuth": 135, "peak": 0.75},
    "south_west": {"label": "Südwest", "layout": "single", "azimuth": 225, "peak": 0.75},
    "north": {"label": "Nord", "layout": "single", "azimuth": 0, "peak": 0.40},
}


def _field(
    value: Any,
    confidence: float,
    reason: str,
    *,
    samples: int = 0,
    sure: bool = False,
    accept: bool = True,
    label: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if value is None:
        return {
            "value": None,
            "label": None,
            "confidence": 0.0,
            "confidence_pct": 0,
            "reason": reason,
            "samples": samples,
            "sure": False,
            "accept": False,
            "extra": extra or {},
        }
    conf = max(0.0, min(1.0, float(confidence)))
    shown = label if label is not None else value
    return {
        "value": value,
        "label": shown,
        "confidence": round(conf, 3),
        "confidence_pct": int(round(conf * 100)),
        "reason": reason,
        "samples": int(samples),
        "sure": bool(sure),
        "accept": bool(accept),
        "extra": extra or {},
    }


def _parse_float(raw: Any) -> Optional[float]:
    if raw is None or raw == "" or raw in ("unavailable", "unknown", "n/a"):
        return None
    try:
        return float(str(raw).replace(",", ".").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def degrees_apart(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return max(abs(float(lat1) - float(lat2)), abs(float(lon1) - float(lon2)))


def read_ha_home_zone(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    src = path or HA_ZONE_PATH
    try:
        data = json.loads(Path(src).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    block = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
    if not isinstance(block, dict):
        return None
    lat = _parse_float(block.get("latitude"))
    lon = _parse_float(block.get("longitude"))
    if lat is None or lon is None:
        return None
    return {
        "lat": lat,
        "lon": lon,
        "timezone": str(block.get("time_zone") or block.get("timezone") or ""),
    }


def _find_entity(snapshot: Dict[str, Any], entity_id: str) -> Optional[Dict[str, Any]]:
    if not snapshot or not entity_id:
        return None
    for device in (snapshot.get("devices") or {}).values():
        if not isinstance(device, dict):
            continue
        entities = device.get("entities") or {}
        if entity_id in entities and isinstance(entities[entity_id], dict):
            return entities[entity_id]
    unassigned = snapshot.get("unassigned_entities") or {}
    ent = unassigned.get(entity_id)
    return ent if isinstance(ent, dict) else None


def parse_capacity_kwh(entity: Optional[Dict[str, Any]]) -> Optional[float]:
    if not entity:
        return None
    val = _parse_float(entity.get("state"))
    if val is None:
        return None
    attrs = entity.get("attributes") or {}
    unit = str(
        entity.get("unit_of_measurement") or attrs.get("unit_of_measurement") or ""
    ).lower().replace(" ", "")
    if unit in ("wh", "wattstunde", "wattstunden"):
        val /= 1000.0
    elif unit not in ("", "kwh", "kwhh", "kilowattstunde", "kilowattstunden"):
        return None
    if val < 0.5 or val > 5000:
        return None
    return round(val, 2)


def capacity_from_snapshot(snapshot: Optional[Dict[str, Any]]) -> Optional[float]:
    if not snapshot:
        return None
    for entity_id in CAPACITY_ENTITY_IDS:
        kwh = parse_capacity_kwh(_find_entity(snapshot, entity_id))
        if kwh is not None:
            return kwh
    return None


def _sorted_samples(samples: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows = [s for s in samples if isinstance(s, dict)]
    return sorted(rows, key=lambda s: int(s.get("m") or 0))


def day_is_flat(samples: Sequence[Dict[str, Any]]) -> bool:
    rows = _sorted_samples(samples)
    if not rows:
        return True
    socs = [v for v in (_parse_float(s.get("soc")) for s in rows) if v is not None]
    pv = 0.0
    prev_m = None
    for row in rows:
        kw = _parse_float(row.get("erzeugung"))
        if kw is None:
            kw = _parse_float(row.get("pv")) or 0.0
        m = int(row.get("m") or 0)
        dt = 1.0 if prev_m is None else max(1, min(15, m - prev_m if m >= prev_m else 1))
        prev_m = m
        pv += max(0.0, kw) * dt / 60.0
    soc_span = (max(socs) - min(socs)) if socs else 0.0
    return pv < 0.5 and soc_span < 5.0


def storage_estimates_from_samples(samples: Sequence[Dict[str, Any]]) -> List[float]:
    """Kapazität aus Energieintegral über SoC-Hübe von mindestens 30 Punkten."""
    rows = _sorted_samples(samples)
    estimates: List[float] = []
    start_soc = None
    prev_m = None
    energy = 0.0
    for row in rows:
        soc = _parse_float(row.get("soc"))
        power = _parse_float(row.get("battery_kw"))
        m = int(row.get("m") or 0)
        if soc is None or power is None:
            start_soc = None
            energy = 0.0
            prev_m = m
            continue
        if start_soc is None or prev_m is None:
            start_soc = soc
            energy = 0.0
            prev_m = m
            continue
        dt_min = m - prev_m
        if dt_min <= 0 or dt_min > 15:
            start_soc = soc
            energy = 0.0
            prev_m = m
            continue
        energy += power * (dt_min / 60.0)
        swing = soc - start_soc
        if abs(swing) >= STORAGE_MIN_SWING:
            cap = abs(energy) / (abs(swing) / 100.0)
            if 1.0 <= cap <= 5000:
                estimates.append(round(cap, 2))
            start_soc = soc
            energy = 0.0
        prev_m = m
    return estimates


def _median(values: Sequence[float]) -> float:
    ordered = sorted(float(v) for v in values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _agrees(values: Sequence[float], frac: float = STORAGE_AGREE_FRAC) -> bool:
    if len(values) < 2:
        return False
    lo, hi = min(values), max(values)
    if lo <= 0:
        return False
    return (hi - lo) / lo <= frac


def estimate_storage_kwh(
    samples_by_day: Sequence[Dict[str, Any]],
    register_kwh: Optional[float],
) -> Dict[str, Any]:
    swings: List[float] = []
    usable_days = 0
    for day in samples_by_day:
        samples = day.get("samples") or []
        if day_is_flat(samples):
            continue
        usable_days += 1
        swings.extend(storage_estimates_from_samples(samples))
    if not swings and register_kwh is None:
        return _field(None, 0, "Kurve flach, noch kein Kapazitätsregister.", samples=0, accept=False)
    integral = None
    if len(swings) >= STORAGE_MIN_SWINGS and _agrees(swings):
        integral = round(_median(swings), 2)
    elif len(swings) == 1:
        integral = swings[0]
    if register_kwh is not None and integral is not None and _agrees([register_kwh, integral]):
        value = round(_median([register_kwh, integral]), 2)
        return _field(
            value,
            0.95,
            "Kapazitätsregister und SoC-Hübe liegen innerhalb von 8 %.",
            samples=len(swings) + 1,
            sure=True,
            label=f"{value:.1f} kWh",
        )
    if register_kwh is not None:
        return _field(
            register_kwh,
            0.85,
            "Deye-Kapazitätsregister liefert eine Zahl. SoC-Hub zur Gegenprobe fehlt noch.",
            samples=1,
            sure=True,
            label=f"{register_kwh:.1f} kWh",
        )
    if integral is not None and len(swings) >= STORAGE_MIN_SWINGS:
        return _field(
            integral,
            0.8,
            f"{len(swings)} SoC-Hübe von mindestens {STORAGE_MIN_SWING:.0f} Punkten stimmen überein.",
            samples=len(swings),
            sure=True,
            label=f"{integral:.1f} kWh",
        )
    if integral is not None:
        return _field(
            integral,
            0.4,
            "Erst ein SoC-Hub. Zweiter Hub fehlt für eine sichere Schätzung.",
            samples=len(swings),
            sure=False,
            label=f"{integral:.1f} kWh",
        )
    return _field(
        None,
        0,
        "Kein ausreichender SoC-Hub und kein Kapazitätsregister.",
        samples=usable_days,
        accept=False,
    )


def observed_power_peaks(samples_by_day: Sequence[Dict[str, Any]]) -> Tuple[float, float]:
    charge = 0.0
    discharge = 0.0
    for day in samples_by_day:
        if day_is_flat(day.get("samples") or []):
            continue
        for row in day.get("samples") or []:
            power = _parse_float(row.get("battery_kw"))
            if power is None:
                continue
            if power > charge:
                charge = power
            if -power > discharge:
                discharge = -power
    return round(charge, 3), round(discharge, 3)


def suggest_charge_power_kw(
    storage_kwh: Optional[float],
    peaks: Tuple[float, float],
    install_limits: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    limits = install_limits or {}
    caps: List[float] = []
    if storage_kwh and storage_kwh > 0:
        caps.append(CHARGE_C_RATE * float(storage_kwh))
    for key in ("install_max_sell_w", "install_max_import_w"):
        watts = _parse_float(limits.get(key))
        if watts and watts > 0:
            caps.append(watts / 1000.0)
    if not caps:
        return _field(None, 0, "Keine Leistungsgrenze bekannt.", accept=False)
    cap = min(caps)
    observed = max(peaks)
    if observed <= 0.2:
        return _field(
            round(cap, 2),
            0.45,
            f"Obergrenze {cap:.1f} kW (0,5 C bzw. Elektriker-Limit). Noch kein belastbarer Ladepeak.",
            sure=False,
            accept=False,
            label=f"{cap:.1f} kW",
        )
    suggested = round(min(observed, cap), 2)
    return _field(
        suggested,
        0.7,
        f"Beobachteter Peak {observed:.1f} kW, gedeckelt auf {cap:.1f} kW. Wird nicht als Speichergröße gespeichert.",
        samples=1,
        sure=False,
        accept=False,
        label=f"{suggested:.1f} kW",
    )


def _bucket_kwh(samples: Sequence[Dict[str, Any]]) -> Tuple[float, float, float, float]:
    morning = midday = afternoon = 0.0
    peak = 0.0
    prev_m = None
    for row in _sorted_samples(samples):
        kw = _parse_float(row.get("erzeugung"))
        if kw is None:
            kw = _parse_float(row.get("pv")) or 0.0
        kw = max(0.0, kw)
        m = int(row.get("m") or 0)
        dt = 1.0 if prev_m is None else float(max(1, min(15, m - prev_m if m >= prev_m else 1)))
        prev_m = m
        kwh = kw * dt / 60.0
        if kw > peak:
            peak = kw
        if 6 * 60 <= m < 11 * 60:
            morning += kwh
        elif 11 * 60 <= m < 13 * 60:
            midday += kwh
        elif 13 * 60 <= m < 18 * 60:
            afternoon += kwh
    return morning, midday, afternoon, peak


def classify_day_shape(morning: float, midday: float, afternoon: float) -> Optional[str]:
    total = morning + midday + afternoon
    if total <= 0:
        return None
    rm, rn, ra = morning / total, midday / total, afternoon / total
    scores = {
        "east": rm,
        "west": ra,
        "south": rn + 0.15 * (1.0 - abs(rm - ra)),
        "south_east": 0.6 * rm + 0.4 * rn,
        "south_west": 0.6 * ra + 0.4 * rn,
        "east_west": min(rm, ra) * 1.6,
        "north": 0.1,
    }
    if rm > 0.25 and ra > 0.25 and rn < 0.45:
        scores["east_west"] += 0.25
    best = max(scores, key=scores.get)
    if best == "north":
        scores["north"] = -1.0
        best = max(scores, key=scores.get)
    return best


def estimate_pv_from_days(samples_by_day: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    for day in samples_by_day:
        samples = day.get("samples") or []
        if day_is_flat(samples):
            continue
        morning, midday, afternoon, peak = _bucket_kwh(samples)
        kind = classify_day_shape(morning, midday, afternoon)
        if not kind or peak <= 0.2:
            continue
        meta = _LAYOUTS[kind]
        kwp = round(peak / float(meta["peak"]), 2)
        if kwp < 0.3 or kwp > 5000:
            continue
        found.append(
            {
                "date": str(day.get("date") or len(found)),
                "kind": kind,
                "kwp": kwp,
                "layout": meta["layout"],
                "azimuth": meta["azimuth"],
                "label": meta["label"],
            }
        )
    return found


def pv_is_sure(history: Sequence[Dict[str, Any]]) -> Tuple[float, bool]:
    if len(history) < PV_MIN_INTERVALS:
        return min(0.45, 0.15 * len(history)), False
    last = list(history)[-PV_MIN_INTERVALS:]
    kinds = {row.get("kind") for row in last}
    kwps = [float(row.get("kwp") or 0) for row in last]
    if len(kinds) != 1 or min(kwps) <= 0:
        return 0.45, False
    mid = _median(kwps)
    spread = (max(kwps) - min(kwps)) / mid
    if spread <= PV_STABLE_FRAC:
        return 0.9, True
    return 0.55, False


def suggest_soc_fields() -> Dict[str, Dict[str, Any]]:
    max_soc = min(SUGGEST_MAX_SOC_CAP, SUGGEST_MAX_SOC)
    min_soc = max(SUGGEST_MIN_SOC_FLOOR, min(SUGGEST_MIN_SOC, max_soc - 10.0))
    release = max_soc - 5.0
    if release <= min_soc:
        release = min_soc + 1.0
    return {
        "min_soc_percent": _field(
            min_soc,
            0.7,
            "Darunter schaltet die Steuerung aus.",
            sure=False,
            label="20 bis 35 %",
        ),
        "max_soc_percent": _field(
            max_soc,
            0.75,
            "Alltagsladung, nicht bis 100 %.",
            sure=False,
            label="90 bis 95 %",
        ),
        "max_soc_release_percent": _field(
            release,
            0.7,
            "Etwa 5 Punkte unter dem Maximum.",
            sure=False,
            label="85 bis 90 %",
        ),
    }


def suggest_declination(config: Dict[str, Any]) -> Dict[str, Any]:
    current = _parse_float(config.get("pv_declination"))
    reason = (
        "PVGIS für Kärnten: Optimum etwa 39°, praxisnah 35°. "
        "Eine schon gesetzte Neigung bleibt bis Übernehmen."
    )
    return _field(
        SUGGEST_DECLINATION,
        0.6 if current is None else 0.45,
        reason,
        sure=False,
        label=f"{SUGGEST_DECLINATION:.0f}°",
    )


def suggest_location(
    config: Dict[str, Any],
    ha_zone: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    lat = _parse_float(config.get("lat"))
    lon = _parse_float(config.get("lon"))
    city = (config.get("city") or "").strip()
    display = (config.get("city_display") or city).strip()
    tz = str(config.get("timezone") or "")
    zone_tz = str((ha_zone or {}).get("timezone") or "")
    tz_ok = (not zone_tz) or zone_tz == "Europe/Vienna"
    tz_ok = tz_ok and (not tz or tz == "Europe/Vienna")
    if lat is not None and lon is not None and ha_zone and tz_ok:
        gap = degrees_apart(lat, lon, ha_zone["lat"], ha_zone["lon"])
        label = display or city or "Standort"
        if gap <= LOCATION_MATCH_DEG:
            return _field(
                city or label,
                0.95,
                "Geocode und Home-Zone liegen unter 0,05° auseinander.",
                samples=2,
                sure=True,
                label=label,
                extra={"lat": lat, "lon": lon, "display": display},
            )
        return _field(
            city or label,
            0.4,
            f"Home-Zone weicht um {gap:.3f}° ab. Stadtname bleibt, bis du übernimmst.",
            samples=2,
            sure=False,
            label=label,
            extra={"lat": ha_zone["lat"], "lon": ha_zone["lon"], "display": display},
        )
    if lat is not None and lon is not None and (city or display):
        return _field(
            city or display,
            0.7,
            "Koordinaten aus dem Stadt-Geocode. Home-Zone zur Gegenprobe fehlt.",
            samples=1,
            sure=False,
            label=display or city,
            extra={"lat": lat, "lon": lon, "display": display},
        )
    if ha_zone:
        label = f"{ha_zone['lat']:.4f}, {ha_zone['lon']:.4f}"
        return _field(
            label,
            0.35,
            "Nur die Home-Zone, noch kein Stadtname.",
            samples=1,
            sure=False,
            label=label,
            extra={"lat": ha_zone["lat"], "lon": ha_zone["lon"]},
        )
    return _field(None, 0, "Weder Geocode noch Home-Zone.", accept=False)


def _load_days(base_dir: Path) -> List[Dict[str, Any]]:
    days: List[Dict[str, Any]] = []
    folder = base_dir / "energy_monitor" / "energy_timeseries_days"
    files: List[Path] = []
    if folder.is_dir():
        files.extend(sorted(folder.glob("*.json"))[-14:])
    today = base_dir / "energy_monitor" / "energy_timeseries_24h.json"
    if today.is_file():
        files.append(today)
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        samples = data.get("samples") if isinstance(data, dict) else None
        if not isinstance(samples, list):
            continue
        days.append({"date": str(data.get("date") or path.stem), "samples": samples})
    return days


def _load_install_limits(base_dir: Path) -> Dict[str, Any]:
    path = base_dir / "bms_test_settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "install_max_sell_w": data.get("install_max_sell_w"),
        "install_max_import_w": data.get("install_max_import_w"),
    }


def _pv_fields(
    config: Dict[str, Any],
    history: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    if not history:
        empty = _field(None, 0, "Keine brauchbare PV-Kurve (flach oder fehlend).", accept=False)
        return {
            "pv_kwp": empty,
            "pv_layout": empty,
            "pv_kwp_east": empty,
            "pv_kwp_west": empty,
            "pv_azimuth_south": empty,
        }
    confidence, sure = pv_is_sure(history)
    last = history[-1]
    kind = str(last["kind"])
    meta = _LAYOUTS[kind]
    if kind == "north":
        confidence = min(confidence, 0.35)
        sure = False
    kwp = round(_median([float(row["kwp"]) for row in history[-PV_MIN_INTERVALS:]]), 2) if sure else float(last["kwp"])
    matches = (
        str(config.get("pv_layout") or "") == meta["layout"]
        and abs(float(config.get("pv_kwp") or 0) - kwp) / max(kwp, 0.1) <= PV_STABLE_FRAC
    )
    reason = (
        f"Tagesform {meta['label']}"
        + (" passt zur eingetragenen Anlage." if matches else ".")
        + (" Drei Intervalle innerhalb von 10 %." if sure else " Noch nicht drei stabile Intervalle.")
    )
    if kind == "north":
        reason = "Nord nur als Rest, nicht als Primärausrichtung. " + reason
    north = kind == "north"
    if meta["layout"] == "east_west":
        half = round(kwp / 2.0, 2)
        east = _field(half, confidence, reason, samples=len(history), sure=sure, label=f"{half:.1f} kWp")
        west = _field(half, confidence, reason, samples=len(history), sure=sure, label=f"{half:.1f} kWp")
        azimuth = _field(None, 0, "Ost/West nutzt 90° und 270°.", accept=False)
    else:
        east = _field(None, 0, "Einzelfläche, kein Ost-String.", accept=False)
        west = _field(None, 0, "Einzelfläche, kein West-String.", accept=False)
        az = meta["azimuth"]
        azimuth = _field(
            az,
            confidence,
            reason,
            samples=len(history),
            sure=sure and not north,
            accept=not north,
            label=f"{az:.0f}° ({meta['label']})",
        )
    layout_field = _field(
        meta["layout"],
        confidence,
        reason,
        samples=len(history),
        sure=sure and not north,
        accept=not north,
        label=meta["label"],
    )
    kwp_field = _field(
        kwp,
        confidence,
        reason,
        samples=len(history),
        sure=sure and not north,
        accept=not north,
        label=f"{kwp:.1f} kWp",
    )
    return {
        "pv_kwp": kwp_field,
        "pv_layout": layout_field,
        "pv_kwp_east": east,
        "pv_kwp_west": west,
        "pv_azimuth_south": azimuth,
    }


def update_plant_identity(
    config: Dict[str, Any],
    state: Dict[str, Any],
    live: Optional[Dict[str, Any]] = None,
    *,
    days: Optional[Sequence[Dict[str, Any]]] = None,
    ha_zone: Optional[Dict[str, Any]] = None,
    snapshot: Optional[Dict[str, Any]] = None,
    install_limits: Optional[Dict[str, Any]] = None,
    read_files: bool = True,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Aktualisiert state['plant_identity']. Ruft save_config nicht auf."""
    root = Path(base_dir) if base_dir else BACKEND_DIR
    if days is None and read_files:
        days = _load_days(root)
    days = list(days or [])
    if ha_zone is None and read_files:
        ha_zone = read_ha_home_zone()
    if snapshot is None and read_files:
        try:
            from energy_monitor.ha_live_reader import load_snapshot

            snapshot = load_snapshot()
        except Exception:
            snapshot = None
    if install_limits is None and read_files:
        install_limits = _load_install_limits(root)

    register = capacity_from_snapshot(snapshot)
    storage = estimate_storage_kwh(days, register)
    storage_value = _parse_float(storage.get("value"))
    if storage_value is None:
        storage_value = _parse_float(config.get("storage_kwh"))
    peaks = observed_power_peaks(days)
    fresh = estimate_pv_from_days(days)
    previous = list((state.get("plant_identity") or {}).get("pv_history") or [])
    by_date = {str(row.get("date")): row for row in previous if row.get("date")}
    for row in fresh:
        by_date[str(row["date"])] = row
    history = list(by_date.values())[-14:]

    fields = {
        "city": suggest_location(config, ha_zone),
        "storage_kwh": storage,
        "charge_power_kw": suggest_charge_power_kw(storage_value, peaks, install_limits),
        "pv_declination": suggest_declination(config),
    }
    fields.update(_pv_fields(config, history))
    fields.update(suggest_soc_fields())
    state["plant_identity"] = {
        "fields": fields,
        "pv_history": history,
        "safety": {
            "charge_c_rate": CHARGE_C_RATE,
            "temp_full_c": [15, 40],
            "temp_operate_c": [-10, 50],
            "cell_voltage_lfp": [2.5, 3.65],
            "note": "Temperatur und Spannung regelt das BMS. Laden am besten zwischen 15 und 40 °C.",
        },
    }
    if live is not None:
        state["plant_identity"]["live_soc"] = live.get("soc_percent")
        state["plant_identity"]["live_pv_kw"] = live.get("pv_kw")
    return state
